import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import signal
import tempfile
import unittest
from unittest.mock import patch

from ci import common, local


class LocalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / 'state'
        self.state.mkdir()
        (self.root / 'revision').write_text('d' * 40 + '\n')
        self.auth = self.root / 'registry' / 'config.json'
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        for entry in (patch.object(common, 'ROOT', self.root), patch.object(local, 'STATE', self.state),
                      patch.object(local, 'AUTH', self.auth), patch.dict(os.environ, {}, clear=True),
                      patch('os.umask'), patch('signal.signal'), patch('signal.alarm'),
                      contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO())):
            self.stack.enter_context(entry)
        self.docker = self.stack.enter_context(patch.object(common, 'docker', return_value='["name=rootless"]'))
        self.build = self.stack.enter_context(patch.object(common, 'build', return_value={'status': 'verified'}))
        self.reconcile = self.stack.enter_context(patch.object(common, 'reconcile'))

    def record(self, name='last-run.json'):
        return json.loads((self.state / name).read_text())

    def invoke(self, *args):
        with patch('sys.argv', ['local.py', *args]):
            return local.main()

    def test_default_cannot_push_or_inherit_a_host_or_login(self):
        os.environ.update(DOCKER_HOST='tcp://example.test', DOCKER_CONTEXT='other',
                          DOCKER_CONFIG='/foreign', BUILDKIT_HOST='other')
        self.assertEqual(self.invoke(), 0)
        self.assertEqual(os.environ['DOCKER_HOST'], 'unix:///run/build-engine.sock')
        self.assertEqual(os.environ['DOCKER_CONFIG'], '/tmp/docker')
        self.assertNotIn('DOCKER_CONTEXT', os.environ)
        self.assertNotIn('BUILDKIT_HOST', os.environ)
        self.assertEqual(self.reconcile.call_args.args[1], common.IMAGE)
        self.assertIsNone(self.reconcile.call_args.args[3])

    def test_trial_is_loopback_only_and_never_uses_registry_secrets(self):
        for args in [('trial',), ('trial', '--trial-port', '80'),
                     ('trial', '--trial-port', '65536'), ('publish', '--trial-port', '5000'),
                     ('check', '--trial-port', '5000')]:
            self.assertEqual(self.invoke(*args), 1)
        self.docker.assert_not_called()
        self.assertEqual(self.invoke('trial', '--trial-port', '5000'), 0)
        args = self.reconcile.call_args.args
        self.assertEqual(args[1], '127.0.0.1:5000/trial/wordpress')
        self.assertEqual(args[3], 'build-' + self.record()['run'])
        self.assertEqual(os.environ['DOCKER_CONFIG'], '/tmp/docker')

    def test_publish_needs_explicit_command_and_external_config(self):
        self.assertEqual(self.invoke('publish'), 1)
        self.docker.assert_not_called()
        self.auth.parent.mkdir()
        self.auth.touch()
        self.assertEqual(self.invoke('publish'), 0)
        self.assertEqual(os.environ['DOCKER_CONFIG'], str(self.auth.parent))
        self.assertEqual(self.reconcile.call_args.args[1], common.IMAGE)
        self.assertTrue(self.reconcile.call_args.args[3].startswith('build-'))

    def test_rootful_socket_cannot_build(self):
        self.docker.return_value = '["name=seccomp"]'
        self.assertEqual(self.invoke('verify'), 1)
        self.build.assert_not_called()
        self.assertEqual(self.record()['status'], 'failed')

    def test_overlapping_invocation_fails_without_overwriting_active_report(self):
        with (self.state / 'run.lock').open('a') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            self.assertEqual(self.invoke('verify'), 75)
        self.docker.assert_not_called()
        self.assertFalse((self.state / 'last-run.json').exists())

    def test_alarm_interrupt_records_failure_and_releases_lock(self):
        def timeout(revision):
            handler = signal.signal.call_args_list[0].args[1]
            handler(signal.SIGALRM, None)
        self.build.side_effect = timeout
        self.assertEqual(self.invoke('check'), 1)
        signal.alarm.assert_any_call(2400)
        self.assertEqual(self.record()['phase'], 'building')
        self.assertIn('time limit', self.record()['error'])
        self.reconcile.assert_not_called()
        self.build.side_effect = None
        self.assertEqual(self.invoke('verify'), 0)
        self.assertEqual(self.record()['status'], 'verified')

    def test_uncertain_push_blocks_next_writer_and_preserves_evidence(self):
        def interrupt(data, repo, save, recovery):
            data.update(status='promoting', recovery_tag=recovery)
            save(data)
            raise RuntimeError('lost response')
        self.reconcile.side_effect = interrupt
        args = ('trial', '--trial-port', '5000')
        self.assertEqual(self.invoke(*args), 1)
        original = self.record('pending.json')
        self.assertEqual(original['status'], 'promoting')
        self.assertEqual(self.record()['status'], 'failed')
        self.assertEqual(self.invoke(*args), 1)
        self.assertEqual(self.record('pending.json'), original)
        self.reconcile.assert_called_once()

    def test_success_removes_pending_and_keeps_bounded_history(self):
        def publish(data, repo, save, recovery):
            data['status'] = 'pushing-recovery'
            save(data)
            data['status'] = 'published'
            save(data)
        self.reconcile.side_effect = publish
        for n in range(95):
            (self.state / f'run-000{n}.json').touch()
        self.assertEqual(self.invoke('trial', '--trial-port', '5000'), 0)
        self.assertFalse((self.state / 'pending.json').exists())
        self.assertEqual(len(list(self.state.glob('run-*.json'))), 90)
        self.assertEqual(self.record()['status'], 'published')
