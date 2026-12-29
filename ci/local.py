#!/usr/bin/env python3
"""One scheduled run from a packaged recipe on a dedicated rootless engine."""
import argparse
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import signal
import sys
import uuid

if __package__:
    from . import common
else:
    import common

STATE = Path('/state')
AUTH = Path('/run/registry/config.json')
SOCKET = 'unix:///run/build-engine.sock'
TIMEOUT = 2400


def timestamp():
    return datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')


def store(path, data):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, indent=2) + '\n')
    tmp.replace(path)


def target(mode, port):
    if mode == 'trial':
        if port is None or not 1024 <= port <= 65535:
            raise ValueError('Trial requires a loopback registry port (1024-65535)')
        return f'127.0.0.1:{port}/trial/wordpress'
    if port is not None:
        raise ValueError('Only trial accepts a registry port')
    if mode == 'publish':
        if not AUTH.is_file():
            raise ValueError('Explicit publication requires a mounted Docker config')
    elif mode not in ('check', 'verify'):
        raise ValueError('Unknown mode')
    return common.IMAGE


def run(mode, port):
    started = timestamp()
    run_id = started + '-' + uuid.uuid4().hex
    record = STATE / ('run-' + run_id + '.json')
    pending = STATE / 'pending.json'
    data = {'run': run_id, 'mode': mode, 'started': started, 'status': 'starting'}

    def save(current):
        store(record, current)
        store(STATE / 'last-run.json', current)
        if current['status'] in ('pushing-recovery', 'recovery-verified', 'promoting'):
            store(pending, current)

    def abort(signum, frame):
        raise TimeoutError('Overall time limit reached' if signum == signal.SIGALRM
                           else 'Run interrupted')

    save(data)
    signal.signal(signal.SIGALRM, abort)
    signal.signal(signal.SIGTERM, abort)
    signal.alarm(TIMEOUT)
    try:
        revision = (common.ROOT / 'revision').read_text().strip()
        data['revision'] = revision
        repo = target(mode, port)
        writing = mode in ('publish', 'trial')
        if writing and pending.exists():
            raise RuntimeError('Unresolved prior push: reconcile pending.json before retry')
        # No inherited host context, CLI credentials or remote engine overrides.
        os.environ['DOCKER_HOST'] = SOCKET
        os.environ['DOCKER_CONFIG'] = '/tmp/docker'
        for key in ('DOCKER_CONTEXT', 'DOCKER_TLS_VERIFY', 'BUILDX_BUILDER', 'BUILDKIT_HOST'):
            os.environ.pop(key, None)
        security = json.loads(common.docker('info', '--format', '{{json .SecurityOptions}}',
                                            timeout=30))
        if 'name=rootless' not in security:
            raise RuntimeError('Dedicated rootless Docker engine required')
        print(started, mode, revision, flush=True)
        data['status'] = 'building'
        save(data)
        data.update(common.build(revision))
        save(data)
        if mode != 'verify':
            if mode == 'publish':
                os.environ['DOCKER_CONFIG'] = str(AUTH.parent)
            common.reconcile(data, repo, save, 'build-' + run_id if writing else None)
            if data['status'] == 'published':
                pending.unlink()
        return 0
    except Exception as error:
        data.update(phase=data['status'], status='failed', error=str(error)[:5500])
        print('FAILED', data['phase'], data['error'], file=sys.stderr, flush=True)
        return 1
    finally:
        signal.alarm(0)
        data['finished'] = timestamp()
        save(data)
        for old in sorted(STATE.glob('run-*.json'), reverse=True)[90:]:
            old.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', nargs='?', default='check',
                        choices=('check', 'verify', 'trial', 'publish'))
    parser.add_argument('--trial-port', type=int)
    args = parser.parse_args()
    os.umask(0o077)
    with (STATE / 'run.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('FAILED: another builder owns the run lock', file=sys.stderr)
            return 75
        return run(args.mode, args.trial_port)


if __name__ == '__main__':
    sys.exit(main())
