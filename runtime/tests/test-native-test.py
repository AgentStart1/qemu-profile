"""Private native staging, exit status, reports and lease cleanup, without a VM."""
from contextlib import redirect_stderr
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
spec = importlib.util.spec_from_file_location('native_test', SCRIPTS / 'run-native-test.py')
native = importlib.util.module_from_spec(spec)
spec.loader.exec_module(native)


class NativeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.lock = self.home / 'test-environment.lock'
        self.artifact = self.home / 'program'
        self.artifact.write_bytes(b'prebuilt')
        self.output = self.home / 'logs'
        self.files = {'stdout.log': b'out', 'stderr.log': b'err', 'junit.xml': b'<testsuite/>'}
        self.status = 0
        self.commands = []
        self.root = None
        self.transport = Mock(target='tester@127.0.0.1')
        self.transport.ssh.return_value = ['ssh']
        self.transport.scp.return_value = ['scp']
        self.transport.run.side_effect = self.respond
        self.options = ['profile', '--output-dir', str(self.output), '--report', 'junit.xml',
                        '--executable', str(self.artifact), '--timeout', '32', '--', './program', 'a; exit 0']
        self.ready = Mock(return_value={'token': 'verified'})
        admission = patch.object(native.guest_reuse, 'ready_record', self.ready)
        admission.start()
        self.addCleanup(admission.stop)
        self.overrides = patch.multiple(native,
            load=Mock(return_value={'state_dir': str(self.home), 'os': 'ubuntu'}),
            GuestTransport=Mock(return_value=self.transport))
        self.overrides.start()
        self.addCleanup(self.overrides.stop)

    def respond(self, command, **kwargs):
        self.assertTrue(self.lock.is_dir(), 'SSH operation outside lease')
        if command[0] == 'scp':
            path = Path(command[-1])
            name = command[-2].rsplit('/', 1)[-1]
            self.commands.append('download ' + name)
            path.write_bytes(self.files[name])
            return b''
        line = command[-1]
        self.commands.append(line)
        if line.startswith('mkdir -m 700 -- '):
            self.root = line.split()[4]
            record = json.loads((self.lock / 'owner.json').read_text())
            self.assertEqual(record['work']['kind'], 'mutation')
            self.assertEqual(self.root, '/tmp/qemu-test.' + record['token'])
            self.assertRegex(self.root, r'^/tmp/qemu-test\.[0-9a-f]{32}$')
            self.assertEqual(json.loads((self.output / 'recovery.json').read_text())['directory'], self.root)
            return self.root.encode()
        if line.startswith('sha256sum '):
            return hashlib.sha256(b'prebuilt').hexdigest().encode()
        if line.startswith('cd '):
            self.assertEqual(json.loads((self.lock / 'owner.json').read_text())['work']['kind'], 'native')
            self.assertIn('mkdir -m 700 -- .finished', line)
            return str(self.status).encode()
        if line.startswith('if test -f '):
            name = line.split()[3].split('/')[-1]
            return hashlib.sha256(self.files[name]).hexdigest().encode() if name in self.files else b''
        return b''

    def test_failure_returns_original_status_after_collecting_all_reports(self):
        self.status = 17
        self.assertEqual(native.main(self.options), 17)
        for name, body in self.files.items():
            self.assertEqual((self.output / name).read_bytes(), body)
        self.assertEqual((self.output / 'exit-code.txt').read_text().strip(), '17')
        command = next(line for line in self.commands if line.startswith('cd '))
        self.assertIn('RuntimeMaxSec=32', command)
        self.assertIn("'a; exit 0'", command)
        self.assertIn('chmod u+x -- ' + self.root + '/program', self.commands)
        self.assertEqual(self.commands[-1], 'rm -rf -- ' + self.root)
        self.transport.close.assert_called_once()
        self.assertFalse(self.lock.exists())
        self.assertFalse((self.output / 'recovery.json').exists())

    def test_success_without_requested_report_is_a_failure(self):
        del self.files['junit.xml']
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(native.main(self.options), 1)
        self.assertIn('junit.xml', errors.getvalue())
        self.assertTrue((self.output / 'stderr.log').is_file())
        self.assertFalse(self.lock.exists())

    def test_bad_input_checksum_never_executes_the_program(self):
        self.artifact.write_bytes(b'different')
        with self.assertRaisesRegex(RuntimeError, 'checksum'):
            native.main(self.options)
        self.assertFalse(any(cmd.startswith('cd ') for cmd in self.commands))
        self.assertEqual(self.commands[-1], 'rm -rf -- ' + self.root)
        self.assertFalse(self.lock.exists())

    def check_unconfirmed_directory(self, response):
        def ambiguous(command, **kwargs):
            result = self.respond(command, **kwargs)
            if command[-1].startswith('mkdir -m 700 -- '):
                if isinstance(response, Exception):
                    raise response
                return response
            return result
        self.transport.run.side_effect = ambiguous
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(native.main(self.options), 1)
        self.assertIn('lease retained', errors.getvalue())
        self.assertEqual(json.loads((self.lock / 'owner.json').read_text())['phase'], 'cleanup-uncertain')
        self.assertEqual(json.loads((self.output / 'recovery.json').read_text())['directory'], self.root)
        self.assertFalse(any('rm -rf' in cmd for cmd in self.commands))
        self.transport.upload.assert_not_called()

    def test_invalid_dir_never_justifies_remote_cleanup(self):
        self.check_unconfirmed_directory(b'/tmp')

    def test_lost_mkdir_reply_retains_the_exact_recovery_target(self):
        self.check_unconfirmed_directory(subprocess.TimeoutExpired('mkdir', 30))

    def test_failed_session_recheck_before_mkdir_has_no_remote_write_to_recover(self):
        session = self.ready.return_value
        self.ready.side_effect = [session, session, RuntimeError('paused')]
        with self.assertRaisesRegex(RuntimeError, 'paused'):
            native.main(self.options)
        self.assertFalse(any(cmd.startswith('mkdir') for cmd in self.commands))
        self.assertFalse(self.lock.exists())
        self.assertFalse((self.output / 'recovery.json').exists())

    def test_cleanup_uncertainty_retains_lease_and_original_reports(self):
        def retained(command, **kwargs):
            if command[-1].startswith('systemctl --user list-units'):
                return b'still active'
            return self.respond(command, **kwargs)
        self.transport.run.side_effect = retained
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(native.main(self.options), 1)
        self.assertIn('lease retained', errors.getvalue())
        self.assertEqual(json.loads((self.lock / 'owner.json').read_text())['phase'], 'cleanup-uncertain')
        self.assertTrue((self.output / 'junit.xml').exists())
        self.assertFalse(any('rm -rf' in cmd for cmd in self.commands))
        self.transport.close.assert_called_once()

    def test_interrupted_report_collection_preserves_guest_evidence(self):
        def interrupted(command, **kwargs):
            if command[0] == 'scp' and command[-2].endswith('/junit.xml'):
                raise RuntimeError('interrupted')
            return self.respond(command, **kwargs)
        self.transport.run.side_effect = interrupted
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(native.main(self.options), 1)
        self.assertIn('lease retained', errors.getvalue())
        self.assertEqual(json.loads((self.output / 'recovery.json').read_text())['directory'], self.root)
        self.assertTrue((self.output / 'stderr.log').exists())
        self.assertFalse(any('rm -rf' in cmd for cmd in self.commands))

    def test_collection_never_redefines_a_missing_or_changed_verified_file_as_delivered(self):
        self.files['first.xml'] = b'first'
        self.options[3:3] = ['--report', 'first.xml']

        def moved(command, **kwargs):
            if command[0] == 'scp' and command[-2].endswith('/junit.xml'):
                (self.output / 'first.xml').unlink()
            return self.respond(command, **kwargs)

        self.transport.run.side_effect = moved
        with redirect_stderr(io.StringIO()):
            self.assertEqual(native.main(self.options), 1)
        self.assertEqual(json.loads((self.lock / 'owner.json').read_text())['work']['kind'], 'native')
        self.assertFalse(any('rm -rf' in cmd for cmd in self.commands))

    def test_exit_code_must_still_match_before_cleanup(self):
        self.status = 17

        def changed(command, **kwargs):
            if command[-1].startswith('systemctl --user list-units'):
                (self.output / 'exit-code.txt').write_bytes(b'0\n')
            return self.respond(command, **kwargs)

        self.transport.run.side_effect = changed
        with redirect_stderr(io.StringIO()) as errors:
            self.assertNotEqual(native.main(self.options), 0)
        self.assertIn('lease retained', errors.getvalue())
        self.assertTrue(self.lock.exists())
        self.assertFalse(any('rm -rf' in cmd for cmd in self.commands))

    def test_reserved_duplicate_or_nonlocal_names_are_refused(self):
        for report in ['PROGRAM', '../junit.xml', 'stdout.log', 'exit-code.txt', 'windows\\path',
                       'stdout.log.', 'recovery.json.', 'NUL', 'cOm2.xml', 'lpt9.tar.gz', 'aux', 'PRN', 'con']:
            with self.subTest(report=report), self.assertRaises(ValueError):
                native.validate_files([self.artifact], [report])


    def test_command_is_not_started_when_runtime_check_fails(self):
        with patch.object(native, 'ensure_packages', side_effect=RuntimeError('missing library')), \
                self.assertRaisesRegex(RuntimeError, 'missing library'):
            native.main(self.options)
        self.transport.upload.assert_not_called()
        self.transport.close.assert_called_once()
        self.assertFalse(self.lock.exists())

    def test_fresh_output_directory_protects_first_failure_evidence(self):
        self.output.mkdir()
        (self.output / 'stderr.log').write_bytes(b'first failure')
        with self.assertRaises(FileExistsError):
            native.main(self.options)
        self.assertEqual((self.output / 'stderr.log').read_bytes(), b'first failure')
        self.transport.run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
