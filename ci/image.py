#!/usr/bin/env python3
"""GitHub-only runtime verification and guarded legacy release entry point."""
import argparse
import json
import os
import re

if __package__:
    from . import common
else:
    import common


def require_actions():
    if (os.getenv('GITHUB_ACTIONS') != 'true' or
            os.getenv('GITHUB_REPOSITORY') != 'jbeckman1974/lostsurveyor-wordpress'):
        raise RuntimeError('Run this only in the repository GitHub Actions workflow')


def save(data):
    (common.ROOT / 'release-report.json').write_text(json.dumps(data, indent=2) + '\n')


def publish():
    # No current workflow invokes this compatibility entry point.
    require_actions()
    if (os.getenv('GITHUB_REF') != 'refs/heads/main' or
            os.getenv('GITHUB_EVENT_NAME') not in ('push', 'schedule', 'workflow_dispatch')):
        raise ValueError('Publishing is restricted to trusted main-branch events')
    run = os.environ['GITHUB_RUN_ID'] + '-' + os.environ['GITHUB_RUN_ATTEMPT']
    if not re.fullmatch(r'\d+-\d+', run):
        raise ValueError('Invalid workflow run identity')
    data = json.loads((common.ROOT / 'release-report.json').read_text())
    if data['revision'] != os.environ['GITHUB_SHA'] or not common.REVISION.fullmatch(data['revision']):
        raise ValueError('Verified revision changed')
    common.reconcile(data, common.IMAGE, save, 'build-' + run)


def main():
    require_actions()
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=['build', 'publish'])
    if parser.parse_args().mode == 'build':
        save(common.build(os.environ['GITHUB_SHA']))
    else:
        publish()


if __name__ == '__main__':
    main()
