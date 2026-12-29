import contextlib
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from ci import common as m, image

BASE = 'sha256:' + 'a' * 64
INPUTS = 'b' * 64
IMAGE_ID = 'sha256:' + 'c' * 64
REVISION = 'd' * 40
PRIOR = 'sha256:' + 'e' * 64
REPORT = {'php': '8.5.12', 'apache': 'Server version: Apache/2.4.68 (Debian)',
          'vips': 'vips-8.16.1', 'packages': 'libvips-tools\t8.16.1-1+deb13u2\n',
          'codecs': ['PNG', 'JPEG', 'TIFF', 'JPEG2000', 'WebP'],
          'q80_tiles': 17, 'http_php': True}
ENV = {'GITHUB_ACTIONS': 'true', 'GITHUB_REF': 'refs/heads/main',
       'GITHUB_REPOSITORY': 'jbeckman1974/lostsurveyor-wordpress',
       'GITHUB_SHA': REVISION, 'GITHUB_RUN_ID': '123',
       'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_EVENT_NAME': 'push'}
NEW = {'Id': IMAGE_ID, 'Config': {'Labels': {
    m.BASE_LABEL: BASE, m.INPUT_LABEL: INPUTS, m.REV_LABEL: REVISION}}}
OLD = {'Id': PRIOR, 'Config': {'Labels': {
    m.BASE_LABEL: PRIOR, m.INPUT_LABEL: INPUTS, m.REV_LABEL: REVISION}}}
LATEST = m.IMAGE + ':latest'
RECOVERY = m.IMAGE + ':build-123-1'


class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = {'status': 'verified', 'candidate_id': IMAGE_ID,
                     'base_digest': BASE, 'inputs_sha': INPUTS,
                     'revision': REVISION, 'verification': REPORT,
                     'fingerprint': m.signature(BASE, INPUTS, REPORT)}
        self.record = self.root / 'release-report.json'
        self.record.write_text(json.dumps(self.data))
        self.calls = []
        self.responses = [(PRIOR, OLD), (IMAGE_ID, NEW), (PRIOR, OLD), (IMAGE_ID, NEW)]

    def docker(self, *args, **kwargs):
        self.calls.append(args)
        return 'digest: ' + IMAGE_ID

    def pull(self, ref):
        self.calls.append(('pull', ref))
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def publish(self, **kwargs):
        with patch.object(m, 'ROOT', self.root), patch.dict(os.environ, ENV, clear=True), \
             patch.object(m, 'inputs_sha', return_value=INPUTS), \
             patch.object(m, 'docker', kwargs.get('docker', self.docker)), \
             patch.object(m, 'pull', self.pull), \
             patch.object(m, 'inspect', return_value=kwargs.get('candidate', NEW)), \
             patch.object(m, 'read_report', return_value=kwargs.get('report', REPORT)), \
             contextlib.redirect_stdout(io.StringIO()):
            if kwargs.get('check'):
                m.reconcile(self.data, m.IMAGE, image.save)
            else:
                image.publish()

    def test_real_compatibility_and_geometry_requirements(self):
        self.assertEqual(m.validate(REPORT), REPORT)
        for key, value in [('php', '8.3.9'), ('vips', 'vips-9.0.0'),
                           ('q80_tiles', True), ('q80_tiles', 16),
                           ('http_php', False), ('codecs', ['WebP']),
                           ('packages', ''), ('packages', []), ('packages', 'other\t1\n'),
                           ('apache', 3), ('extra', True)]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                m.validate({**REPORT, key: value})

    def test_publication_requires_verified_exact_image(self):
        with self.assertRaises(ValueError):
            self.publish(candidate={**NEW, 'Id': PRIOR})
        self.assertEqual(self.calls, [])

    def test_changed_report_cannot_publish(self):
        with self.assertRaises(ValueError):
            self.publish(report={**REPORT, 'packages': 'changed\n'})
        self.assertEqual(self.calls, [])

    def test_pull_requests_cannot_publish_or_contact_docker(self):
        for override in [{'GITHUB_EVENT_NAME': 'pull_request'},
                         {'GITHUB_REF': 'refs/heads/other'},
                         {'GITHUB_REPOSITORY': 'fork/other'}, {'GITHUB_ACTIONS': 'false'}]:
            with patch.dict(os.environ, {**ENV, **override}, clear=True), \
                 patch.object(m, 'docker') as docker:
                with self.assertRaises((RuntimeError, ValueError)):
                    image.publish()
                docker.assert_not_called()

    def test_recovery_tag_published_and_pulled_before_latest(self):
        self.publish()
        self.assertEqual(self.calls, [
            ('pull', LATEST), ('tag', IMAGE_ID, RECOVERY), ('push', RECOVERY),
            ('pull', RECOVERY), ('pull', LATEST),
            ('tag', IMAGE_ID, LATEST), ('push', LATEST), ('pull', LATEST)])
        result = json.loads(self.record.read_text())
        self.assertEqual(result['status'], 'published')
        self.assertEqual(result['registry_digest'], result['recovery_digest'])

    def test_failed_recovery_push_never_moves_latest(self):
        def fail(*args, **kwargs):
            if args == ('push', RECOVERY):
                raise RuntimeError('push failed')
            return self.docker(*args, **kwargs)
        with self.assertRaises(RuntimeError):
            self.publish(docker=fail)
        self.assertNotIn(('tag', IMAGE_ID, LATEST), self.calls)

    def test_recovery_readback_and_baseline_race_fail_closed(self):
        for index, response in [(1, (PRIOR, NEW)), (1, (IMAGE_ID, OLD)),
                                (1, RuntimeError('offline')), (2, (BASE, OLD))]:
            self.responses = [(PRIOR, OLD), (IMAGE_ID, NEW), (PRIOR, OLD)]
            self.responses[index] = response
            with self.assertRaises((RuntimeError, ValueError)):
                self.publish()
            self.assertNotIn(('tag', IMAGE_ID, LATEST), self.calls)

    def test_ambiguous_push_response_never_moves_latest(self):
        def ambiguous(*args, **kwargs):
            return self.docker(*args) + '\ndigest: ' + PRIOR
        with self.assertRaises(RuntimeError):
            self.publish(docker=ambiguous)
        self.assertNotIn(('push', LATEST), self.calls)

    def test_unreconciled_baseline_does_not_publish(self):
        for message in ('unauthorized', 'manifest unknown', 'not found', 'offline'):
            self.calls.clear()
            self.responses = [RuntimeError(message)]
            with self.assertRaises(RuntimeError):
                self.publish()
            self.assertEqual(self.calls, [('pull', LATEST)])

    def test_identical_components_leave_latest_untouched(self):
        self.responses = [(IMAGE_ID, NEW)]
        self.publish()
        self.assertEqual(self.calls, [('pull', LATEST)])
        self.assertEqual(json.loads(self.record.read_text())['status'], 'unchanged')

    def test_check_cannot_write_changed_image(self):
        self.publish(check=True)
        self.assertEqual(self.calls, [('pull', LATEST)])
        self.assertEqual(json.loads(self.record.read_text())['status'], 'would-publish')

    def test_full_debian_revision_affects_fingerprint(self):
        patched = {**REPORT, 'packages': REPORT['packages'].replace('deb13u2', 'deb13u3')}
        self.assertNotEqual(m.signature(BASE, INPUTS, REPORT), m.signature(BASE, INPUTS, patched))

    def test_build_context_and_rolling_base(self):
        self.assertIn('FROM wordpress:php8.5-apache\n', (m.ROOT / 'Dockerfile').read_text())
        self.assertEqual((m.ROOT / '.dockerignore').read_text().splitlines(),
                         ['**', '!Dockerfile', '!verify.sh'])
        self.assertEqual((m.ROOT / 'builder/Dockerfile.dockerignore').read_text().splitlines(),
                         ['**', '!Dockerfile', '!verify.sh', '!.dockerignore',
                          '!ci/common.py', '!ci/local.py'])
        workflows = m.ROOT / '.github/workflows'
        self.assertFalse((workflows / 'image.yml').exists())
        checks = (workflows / 'checks.yml').read_text()
        self.assertIn('pull_request:', checks)
        self.assertNotIn('packages: write', checks)
        self.assertNotIn('login-action', checks)
        release = (workflows / 'builder.yml').read_text()
        self.assertIn("github.ref == 'refs/heads/main'", release)
        self.assertIn(m.IMAGE + '-builder', release)
        self.assertNotIn('pull_request', release)
        for workflow in (checks, release):
            self.assertIn('persist-credentials: false', workflow)
            self.assertNotIn('self-hosted', workflow)
            self.assertNotIn('PORTAINER', workflow)
            self.assertNotIn('ci/image.py publish', workflow)
            self.assertNotIn('schedule:', workflow)

    def test_apache_shutdown_is_isolated_and_bounded(self):
        script = (m.ROOT / 'verify.sh').read_text()
        self.assertIn('setsid apache2-foreground >', script)
        self.assertIn('timeout -k 1 5 apache2ctl -k stop', script)
        self.assertIn('Apache did not stop', script)

    def test_github_entrypoint_refuses_local_docker_work(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(m, 'docker') as docker:
            with self.assertRaises(RuntimeError):
                image.main()
            docker.assert_not_called()

    def test_pull_checks_digest_and_platform(self):
        info = {'Id': BASE, 'Architecture': 'amd64', 'Os': 'linux',
                'RepoDigests': ['wordpress@' + BASE]}
        for delta in ({'Architecture': 'arm64'}, {'RepoDigests': ['wordpress@' + PRIOR]},
                      {'RepoDigests': ['wordpress@' + BASE, 'wordpress@' + PRIOR]}):
            with patch.object(m, 'docker', side_effect=[
                    'Digest: ' + BASE, json.dumps([{**info, **delta}])]), \
                    self.assertRaises(ValueError):
                m.pull(m.OFFICIAL)

    def test_clean_build_rejects_rolling_tag_race(self):
        with patch.object(m, 'pull', return_value=(BASE, {'Id': BASE})), \
             patch.object(m, 'docker', return_value='FROM ' + m.OFFICIAL + '@' + PRIOR) as docker:
            with self.assertRaisesRegex(ValueError, 'Actual build base'):
                m.build(REVISION)
            for option in ('--pull', '--no-cache', '--platform=linux/amd64'):
                self.assertIn(option, docker.call_args.args)

    def test_report_never_executes_image_and_cleans_up_bad_archive(self):
        for name in ['verification.json', '../verification.json']:
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode='w:') as tar:
                item = tarfile.TarInfo(name)
                raw = json.dumps(REPORT).encode()
                item.size = len(raw)
                tar.addfile(item, io.BytesIO(raw))
            with patch.object(m, 'docker', side_effect=['a'*64, buf.getvalue(), '']) as docker:
                if name.startswith('..'):
                    with self.assertRaises(ValueError):
                        m.read_report(IMAGE_ID)
                else:
                    self.assertEqual(m.read_report(IMAGE_ID), REPORT)
                self.assertEqual([c.args[0] for c in docker.call_args_list], ['create', 'cp', 'rm'])


if __name__ == '__main__':
    unittest.main()
