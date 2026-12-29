#!/usr/bin/env python3
"""Destructive only to its disposable registry and test volume. Use a fresh engine."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[1]
RECIPE = ('Dockerfile', '.dockerignore', 'verify.sh', 'ci/common.py', 'ci/local.py',
          'builder/Dockerfile', 'builder/Dockerfile.dockerignore')


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def docker(*args, stdin=None, failure=False):
    result = subprocess.run(['docker', *args], input=stdin, text=True, cwd=ROOT,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=2600)
    if (result.returncode == 0) == failure:
        raise RuntimeError(f'Unexpected docker {args[0]} exit {result.returncode}\n'
                           + result.stdout[-1600:])
    return result.stdout.strip()


def snapshot(port):
    base = f'http://127.0.0.1:{port}/v2/trial/wordpress/'
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(base + 'tags/list', timeout=5) as response:
        tags = json.load(response)['tags']
    result = {}
    for tag in tags:
        req = urllib.request.Request(base + 'manifests/' + tag, method='HEAD', headers={
            'Accept': 'application/vnd.oci.image.index.v1+json, '
                      'application/vnd.oci.image.manifest.v1+json, '
                      'application/vnd.docker.distribution.manifest.v2+json'})
        with opener.open(req, timeout=5) as response:
            digest = response.headers['Docker-Content-Digest']
            require(re.fullmatch(r'sha256:[a-f0-9]{64}', digest), 'Invalid registry digest')
            result[tag] = digest
    return result


def rehearse(revision, tmp, cleanup):
    socket = os.environ.get('DOCKER_HOST', '')
    require(socket.startswith('unix:///') and not os.getenv('DOCKER_CONTEXT'),
            'Set DOCKER_HOST explicitly to a disposable rootless Unix socket')
    os.environ['DOCKER_CONFIG'] = str(tmp / 'client')
    info = json.loads(docker('info', '--format', '{{json .SecurityOptions}}'))
    require('name=rootless' in info, 'Refusing a non-rootless engine')
    name = 'builder-test-' + uuid.uuid4().hex[:12]
    volume = docker('volume', 'create', name)
    cleanup.callback(docker, 'volume', 'rm', volume)
    registry = docker('run', '--detach', '--publish', '127.0.0.1::5000', 'registry:3')
    registry = registry.splitlines()[-1]
    require(re.fullmatch(r'[a-f0-9]{64}', registry), 'Unexpected registry ID')
    cleanup.callback(docker, 'rm', '--force', '--volumes', registry)

    def port():
        return docker('port', registry, '5000/tcp').split(':')[-1]

    number = port()
    target = '127.0.0.1:' + number
    package = target + '/trial/builder:' + revision
    runtime = target + '/trial/wordpress:latest'
    build = ('build', '--pull', '--platform=linux/amd64', '--build-arg=SOURCE_REVISION=' + revision)
    docker(*build, '-f', 'builder/Dockerfile', '-t', package, '.')
    docker('push', package)
    digest = re.search(r'^Digest: (sha256:[0-9a-f]{64})$', docker('pull', package), re.M)[1]
    pin = target + '/trial/builder@' + digest
    print('Builder', revision, digest, flush=True)
    bind = socket[len('unix://'):] + ':/run/build-engine.sock'
    state = volume + ':/state'
    gid = docker('run', '--rm', '--network=none', '-v', bind,
                 '--entrypoint=stat', pin, '-c', '%g', '/run/build-engine.sock')
    docker('run', '--rm', '--network=none', '-v', state, '--user=0:0',
           '--entrypoint=chown', pin, '65532:' + gid, '/state')
    options = ('run', '--rm', '--pull=never', '--read-only', '--user=65532:' + gid,
               '--cap-drop=ALL', '--security-opt=no-new-privileges',
               '--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777', '-v', state)

    def run(expected, ref=pin, mode='trial'):
        args = (mode, '--trial-port', number) if mode == 'trial' else (mode,)
        docker(*options, '-v', bind, ref, *args, failure=(expected == 'failed'))
        result = json.loads(docker(*options, '--network=none', '--entrypoint=cat',
                                   pin, '/state/last-run.json'))
        require(result['status'] == expected and result['revision'] == revision
                and result['mode'] == mode and 'finished' in result, 'Unexpected run record')
        print(expected, result.get('phase', ''), result.get('fingerprint', ''), flush=True)
        return result

    # Seed an older recipe in the empty disposable registry. No implicit bootstrap
    # and no dependency on the production registry, even for the first run.
    first = run('verified', mode='verify')
    print('Base', first['base_digest'], 'packages',
          len(first['verification']['packages'].splitlines()), flush=True)
    docker('build', '--pull=false', '-t', runtime, '-', stdin=(
        'FROM lostsurveyor-ci:verified\nLABEL net.lostsurveyor.image.inputs="' + '0'*64 + '"\n'))
    docker('push', runtime)
    before = snapshot(number)
    published = run('published')
    after = snapshot(number)
    recovery = published['recovery_tag'].rsplit(':', 1)[1]
    require(before['latest'] == published['previous_digest'] != after['latest']
            and after == {recovery: published['recovery_digest'], 'latest': published['registry_digest']}
            and after['latest'] == after[recovery], 'Recovery/latest digest mismatch')
    print('Registry', json.dumps(after, sort_keys=True), flush=True)
    repeat = run('unchanged')
    require(repeat['fingerprint'] == published['fingerprint'] and snapshot(number) == after,
            'Repeat moved a registry tag')

    # Fault injection stays in a separate local image. No bypass in the builder.
    broken = tmp / 'broken'
    for path in RECIPE:
        (broken / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / path, broken / path)
    script = broken / 'verify.sh'
    check = 'if($count!==$expected)exit(6);'
    require(check in script.read_text(), 'Tile check not found')
    script.write_text(script.read_text().replace(check, 'if($count!==18)exit(6);'))
    bad = name + ':bad-tiles'
    docker(*build, '-f', str(broken / 'builder/Dockerfile'), '-t', bad, str(broken))
    failure = run('failed', bad)
    require(failure['phase'] == 'building' and 'exit code: 6' in failure['error']
            and snapshot(number) == after, 'Failed tile test did not fail closed')
    print('Deliberate tile failure left all tags unchanged', flush=True)

    docker('stop', registry)
    outage = run('failed')
    require(outage['phase'] == 'verified' and outage['error'] == 'Docker pull failed',
            'Outage was not detected at registry comparison')
    docker('start', registry)
    time.sleep(1)
    require(snapshot(port()) == after, 'Registry outage moved a tag')
    print('Registry outage left all tags unchanged', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('revision', help='40-character Git revision of the clean input tree')
    args = parser.parse_args()
    require(re.fullmatch('[a-f0-9]{40}', args.revision), 'Invalid revision')
    with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
        rehearse(args.revision, Path(directory), stack)
