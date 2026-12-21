"""Work-guest reuse, compatibility and bounded Ubuntu dependency checks."""
import hashlib
from contextlib import ExitStack, nullcontext
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import guest_config
import guest_apt_guard
import guest_registry
import guest_reuse as reuse
from guest_packages import ensure_packages
from guest_seed import prepare_seed
from process_identity import identity
from test_environment_owner import TestEnvironmentOwner
from test_requirements import load

spec = importlib.util.spec_from_file_location('guest_vm', SCRIPTS / 'guest-vm.py')
vm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vm)


class ReuseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.home = root / 'state'
        self.home.mkdir()
        environment = patch.dict(os.environ, {'QEMU_GUESTS_REGISTRY_DIR': str(root / 'registry'),
                                               'QEMU_GUEST_SCOPE': ''})
        environment.start()
        self.addCleanup(environment.stop)
        self.profile = root / 'guest.json'
        self.media = root / 'base'
        self.media.write_bytes(b'fixture')
        (root / 'access').touch()
        (root / 'access.pub').write_text('ssh-ed25519 AAAA fixture')
        self.config = {'name': 'original', 'os': 'ubuntu', 'state_dir': str(self.home),
                       'base_image': str(self.media), 'media_sha256': hashlib.sha256(b'fixture').hexdigest(),
                       'ssh_port': 2322, 'graphical': True, 'qmp_port': 2340, 'cpus': 2, 'memory': 2048,
                       'access_key': str(root / 'access'), 'appium': {
                           'host_port': 24723, 'runtime_archive': 'old.zip', 'sha256': '1' * 64}}
        self.profile.write_text(json.dumps(self.config))
        for filename in ['known_hosts', 'disk.qcow2']:
            (self.home / filename).touch()
        self.installation = self.home / 'installation.json'
        self.installation.write_text(json.dumps({'os': 'ubuntu', 'media_sha256': self.config['media_sha256']}))
        (self.home / 'installed.json').write_text('{"os":"ubuntu"}')
        self.file = root / 'requirements.json'
        self.record = self.home / 'runtime-requirements.json'
        self.runtime = {'java': 21, 'packages': ['python3-tk'],
                        'appium': {'version': '3', 'drivers': {}, 'plugins': {}}}
        self.record.write_text(json.dumps(self.capture()))

    def capture(self, **values):
        self.file.write_text(json.dumps({'version': 1, 'desktop': {},
                                         'platforms': {'Linux': {**self.runtime, **values}}}))
        return load(self.file, 'ubuntu')

    def running(self):
        guest_registry.register(self.config, self.home)
        lease = self.home / 'session.lock'
        lease.mkdir()
        owner = {'pid': os.getpid(), 'identity': identity(os.getpid()), 'token': 'a' * 32}
        (lease / 'owner.json').write_text(json.dumps(owner))
        (self.home / 'running.json').write_text(json.dumps({**owner, 'phase': 'ready'}))

    def test_legacy_disk_can_be_renamed_without_changing_identity(self):
        original = guest_registry.register(self.config, self.home)
        renamed = {**self.config, 'name': 'next-project', 'memory': 4096}
        reuse.check_idle(self.home)
        reuse.check_installation(renamed, self.home)
        self.assertEqual(original, guest_registry.register(renamed, self.home))
        self.assertEqual([item['name'] for item in guest_registry.entries()], ['next-project'])

    def test_digest_case_does_not_invalidate_or_rewrite_an_installation(self):
        self.config['appium']['sha256'] = 'ab' * 32
        original = reuse.installation_record(self.config)
        original['media_sha256'] = original['media_sha256'].upper()
        self.installation.write_text(json.dumps(original))
        self.config['appium']['sha256'] = 'AB' * 32
        reuse.check_installation(self.config, self.home)
        self.assertEqual(json.loads(self.installation.read_text()), original)
        self.config['appium']['sha256'] = 'cd' * 32
        with self.assertRaisesRegex(ValueError, 'appium_sha256'):
            reuse.check_installation(self.config, self.home)

    def test_unpinned_ssh_port_change_fails_before_registration(self):
        guest_registry.register(self.config, self.home)
        changed = {**self.config, 'ssh_port': 3333}
        with patch('subprocess.run', return_value=Mock(returncode=1)) as lookup, \
                self.assertRaisesRegex(ValueError, 'SSH port'):
            vm.launch(changed, self.home, False)
        self.assertIn('[127.0.0.1]:3333', lookup.call_args.args[0])
        self.assertEqual(guest_registry.registered(self.home)['ssh_port'], self.config['ssh_port'])

    def test_operator_pinned_port_change_preserves_strict_key_checking(self):
        guest_registry.register(self.config, self.home)
        changed = {**guest_config.load(self.profile), 'ssh_port': 22}
        with patch('subprocess.run', return_value=Mock(returncode=0)) as lookup:
            reuse.check_registration(changed, self.home)
        self.assertIn('127.0.0.1', lookup.call_args.args[0])
        self.assertIn('StrictHostKeyChecking=yes', vm.acceptance(changed, self.home))

    def test_desktop_seed_rejects_unreviewed_direct_packages(self):
        from test_requirements import apply
        config = guest_config.load(self.profile)
        Path(config['appium']['runtime_archive']).write_bytes(b'fixture')
        config['appium']['sha256'] = config['media_sha256']
        for package in ('gfortran', 'golang-go', 'unreviewed-tool'):
            with self.subTest(package=package):
                self.capture(packages=[package])
                requested = apply(config, self.file)
                with self.assertRaisesRegex(ValueError, 'Unreviewed'):
                    guest_config.verify_inputs(requested)
                with self.assertRaisesRegex(ValueError, 'Unreviewed'):
                    prepare_seed(requested, self.home / package)

    def test_stop_racing_natural_exit_does_not_block_the_next_boot(self):
        self.running()
        write = vm.write_record
        def exit_before_publication(path, value):
            (self.home / 'running.json').unlink()
            (self.home / 'session.lock/owner.json').unlink()
            (self.home / 'session.lock').rmdir()
            write(path, value)
        with patch.object(vm, 'write_record', side_effect=exit_before_publication):
            vm.main(['stop', str(self.profile)])
        self.assertEqual(guest_registry.state(self.config)[0], 'stopped')
        reuse.check_idle(self.home)

    def test_orphan_stop_request_is_visible_as_recovery_required(self):
        (self.home / 'stop-stale.json').touch()
        self.assertEqual(guest_registry.state(self.config)[0], 'recovery-required')
        with self.assertRaisesRegex(RuntimeError, 'stop request'):
            reuse.check_idle(self.home)

    def test_foreign_scope_blocks_macos_before_writing_desktop_state(self):
        spec = importlib.util.spec_from_file_location('macos_desktop', SCRIPTS / 'macos-desktop.py')
        desktop = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(desktop)
        (self.home / 'dedicated.json').write_text('{"scope":"private"}')
        with patch.object(desktop, 'GuestTransport') as transport, self.assertRaisesRegex(RuntimeError, 'Dedicated'):
            desktop.run('prepare', {**self.config, 'os': 'macos'}, Mock(), False)
        transport.assert_not_called()
        self.assertFalse((self.home / 'macos-desktop').exists())
        self.assertFalse((self.home / 'test-environment.lock').exists())

    def test_macos_admission_checks_both_console_and_ssh_ownership(self):
        self.config['os'] = 'macos'
        self.installation.write_text(json.dumps(reuse.installation_record(self.config)))
        (self.home / 'installed.json').write_text('{"os":"macos"}')
        self.record.unlink()
        self.running()
        with TestEnvironmentOwner() as owner, patch.object(reuse, 'owns_listeners', return_value=True) as listeners:
            reuse.reserve_guest(owner, self.config)
            listeners.assert_called_once_with(os.getpid(), {self.config['ssh_port'], self.config['qmp_port']})

    def test_pending_stop_refuses_standalone_tunnel_before_ssh(self):
        self.running()
        spec = importlib.util.spec_from_file_location('tunnel', SCRIPTS / 'connect-appium.py')
        tunnel = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tunnel)
        (self.home / ('stop-' + 'a' * 32 + '.json')).touch()
        with patch.object(tunnel, 'GuestTransport') as transport, self.assertRaisesRegex(RuntimeError, 'ready'):
            tunnel.main([str(self.profile)])
        transport.assert_not_called()
        self.assertFalse((self.home / 'test-environment.lock').exists())

    def test_lost_published_tunnel_keeps_reservation_and_ssh_status(self):
        from contextlib import redirect_stderr
        self.running()
        spec = importlib.util.spec_from_file_location('tunnel', SCRIPTS / 'connect-appium.py')
        tunnel = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tunnel)
        transport = Mock()
        transport.forward.return_value.wait.return_value = 255
        with patch.object(tunnel, 'GuestTransport', return_value=transport), \
                patch.object(reuse, 'owns_listeners', return_value=True), redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(tunnel.main([str(self.profile)]), 255)
        self.assertIn('lease retained', errors.getvalue())
        transport.close.assert_called_once()
        with self.assertRaises(FileExistsError):
            with TestEnvironmentOwner(self.home):
                self.fail('A lost tunnel does not prove the remote session ended')

    def test_operator_interrupt_takes_priority_over_simultaneous_ssh_exit(self):
        self.running()
        spec = importlib.util.spec_from_file_location('tunnel', SCRIPTS / 'connect-appium.py')
        tunnel = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tunnel)
        transport = Mock()

        def interrupted_wait(timeout):
            signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
            return 255

        transport.forward.return_value.wait.side_effect = interrupted_wait
        with patch.object(tunnel, 'GuestTransport', return_value=transport), \
                patch.object(reuse, 'owns_listeners', return_value=True):
            self.assertEqual(tunnel.main([str(self.profile)]), 130)
        transport.close.assert_called_once()
        self.assertFalse((self.home / 'test-environment.lock').exists())

    def test_dedicated_marker_follows_state_not_profile(self):
        (self.home / 'dedicated.json').write_text('{"scope":"designated"}')
        with self.assertRaisesRegex(RuntimeError, 'Dedicated'):
            vm.launch({**self.config, 'name': 'renamed'}, self.home, False)
        self.assertFalse((self.home / 'session.lock').exists())
        with patch.dict(os.environ, {'QEMU_GUEST_SCOPE': 'designated'}):
            reuse.check_idle(self.home)

    def test_test_lease_prevents_boot_and_stop_even_with_force(self):
        with TestEnvironmentOwner(self.home):
            self.assertEqual(guest_registry.state(self.config)[0], 'recovery-required')
            with self.assertRaisesRegex(RuntimeError, 'lease'):
                vm.launch(self.config, self.home, False)
            self.running()
            with self.assertRaises(FileExistsError):
                vm.main(['stop', str(self.profile), '--force'])
            self.assertFalse(list(self.home.glob('stop-*')))

    def test_slow_runtime_preparation_cannot_bypass_a_new_reservation(self):
        config = guest_config.load(self.profile)
        with patch.object(vm.subprocess, 'Popen', side_effect=AssertionError('unexpected launch')):
            def dedicate(config):
                (self.home / 'dedicated.json').write_text('{"scope":"other"}')
                return config

            with self.assertRaisesRegex(RuntimeError, 'Dedicated'):
                vm.launch(config, self.home, False, dedicate)
            (self.home / 'dedicated.json').unlink()
            with ExitStack() as resources:
                def borrow(config):
                    resources.enter_context(TestEnvironmentOwner(self.home))
                    return config
                with self.assertRaisesRegex(RuntimeError, 'lease'):
                    vm.launch(config, self.home, False, borrow)
            unknown = self.home / 'running.json'
            def publish(config):
                unknown.write_text('{}')
                return config
            with self.assertRaisesRegex(RuntimeError, 'ownership'):
                vm.launch(config, self.home, False, publish)
            self.assertEqual(unknown.read_text(), '{}')
            self.assertFalse(guest_registry.entries())

    def test_final_launch_holds_the_test_guard_until_pid_publication(self):
        self.launch_child()
        write = vm.write_record
        checked = []

        def publish(path, record):
            if path.name == 'running.json':
                with self.assertRaises(FileExistsError), TestEnvironmentOwner(self.home):
                    self.fail('Borrower entered the QEMU launch window')
                checked.append(record['phase'])
            write(path, record)

        with patch.object(vm, 'write_record', side_effect=publish):
            vm.launch(guest_config.load(self.profile), self.home, False)
        self.assertEqual(checked, ['booting', 'ready'])
        self.assertFalse((self.home / 'session.lock').exists())
        vm.terminate.assert_not_called()

    def test_cancel_after_scope_change_keeps_guest_for_authorized_explicit_stop(self):
        child = self.launch_child()
        dedicated = self.home / 'dedicated.json'

        def cancel(*_):
            dedicated.write_text('{"scope":"next"}')
            raise vm.Cancelled(signal.SIGINT)

        with patch.object(vm, 'acceptance_passed', side_effect=cancel), self.assertRaises(vm.Cancelled):
            vm.launch(guest_config.load(self.profile), self.home, False)
        self.assertIsNone(child.poll())
        vm.terminate.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, 'Dedicated'):
            vm.main(['stop', str(self.profile), '--force'])
        self.force.assert_not_called()
        # An unrelated operator must not inherit authority from the old launch.
        with patch.dict(os.environ, QEMU_GUEST_SCOPE='next'):
            vm.main(['stop', str(self.profile), '--force'])
        self.force.assert_called_once()
        self.assertFalse((self.home / 'running.json').exists())

    def test_direct_stop_during_acceptance_blocks_ready_and_returns_without_waiting(self):
        child = self.launch_child()

        def stopped(*_):
            vm.main(['stop', str(self.profile)])
            return True

        with patch.object(vm, 'acceptance_passed', side_effect=stopped), self.assertRaises(RuntimeError):
            vm.launch(guest_config.load(self.profile), self.home, False)
        self.assertEqual(vm.read_record(self.home)['phase'], 'stopping')
        self.assertEqual(self.commands.count('system_powerdown'), 1)
        self.assertFalse((self.home / 'session.lock').exists())
        self.assertFalse(list(self.home.glob('stop-*.json')))
        self.assertIsNone(child.poll())
        vm.terminate.assert_not_called()

    def test_stopped_boot_keeps_the_launch_until_its_original_ports_are_clear(self):
        child = self.launch_child()
        config = guest_config.load(self.profile)
        with socket.socket() as busy:
            busy.bind(('127.0.0.1', 0))
            config['qmp_port'] = busy.getsockname()[1]

            def stop_during_probe(*_):
                vm.stop(config, self.home, False)
                child.returncode = 0
                busy.listen()
                return True

            with patch.object(vm, 'acceptance_passed', side_effect=stop_during_probe), self.assertRaises(RuntimeError):
                vm.launch(config, self.home, False)
            record = vm.read_record(self.home)
            self.assertIsNotNone(record)
            self.assertEqual(record['phase'], 'stopping')
            self.assertFalse((self.home / vm.guest_lease.SESSION).exists())
            with self.assertRaisesRegex(RuntimeError, 'cleanup is pending.*QMP port'):
                vm.stop(config, self.home, False, wait=True, expected_launch=record['launch'])
        vm.stop(config, self.home, False, wait=True, expected_launch=record['launch'])
        self.assertIsNone(vm.read_record(self.home))
        self.assertEqual(self.commands.count('system_powerdown'), 1)

    def test_cancellation_after_ready_commit_never_terminates_the_guest(self):
        self.launch_child()
        release = vm.guest_session.release_launcher

        def interrupt(home, record):
            release(home, record)
            raise vm.Cancelled(signal.SIGINT)

        with patch.object(vm.guest_session, 'release_launcher', side_effect=interrupt), self.assertRaises(vm.Cancelled):
            vm.launch(guest_config.load(self.profile), self.home, False)
        self.assertEqual(guest_registry.state(self.config)[0], 'ready')
        vm.terminate.assert_not_called()
        self.assertFalse((self.home / 'session.lock').exists())

    def test_status_and_start_fail_closed_on_unknown_ownership(self):
        for original in ('{}', 'null', 'not JSON'):
            with self.subTest(original=original):
                path = self.home / 'running.json'
                path.write_text(original)
                self.assertEqual(guest_registry.state(self.config)[0], 'unknown')
                with self.assertRaisesRegex(RuntimeError, 'ownership'):
                    vm.launch(self.config, self.home, False)
                self.assertEqual(path.read_text(), original)

    def test_pending_stop_or_unverified_ssh_listener_blocks_tests(self):
        self.running()
        with TestEnvironmentOwner(self.home), patch.object(reuse, 'owns_listeners') as listener:
            listener.return_value = False
            with self.assertRaises(RuntimeError):
                reuse.ready_record(self.config)
            listener.return_value = True
            record = reuse.ready_record(self.config)
            (self.home / ('stop-' + record['token'] + '.json')).touch()
            with self.assertRaises(RuntimeError):
                reuse.ready_record(self.config)

    def test_invalid_installation_never_relabels_or_replaces_existing_state(self):
        guest_registry.register(self.config, self.home)
        for key, value in [('os', 'windows'), ('arch', 'arm64'), ('graphics_backend', 'virgl'),
                           ('media_sha256', '0' * 64), ('unknown', 'field')]:
            record = {**reuse.installation_record(self.config), key: value}
            self.installation.write_text(json.dumps(record))
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                vm.launch({**self.config, 'name': 'new'}, self.home, False)
            self.assertEqual(guest_registry.entries()[0]['name'], 'original')
            self.assertEqual(json.loads(self.installation.read_text()), record)

    def test_legacy_package_delta_reuses_original_record_and_checks_real_packages(self):
        previous = self.record.read_bytes()
        for packages in [['libfaketime', 'python3-tk'], ['xclip'], [], ['python3-tk']]:
            requested = self.capture(packages=packages)
            self.assertEqual(reuse.required_packages(self.home, requested, 'ubuntu'), tuple(packages))
        self.assertEqual(self.record.read_bytes(), previous)

    def test_init_only_changes_require_separate_state(self):
        for change in [{'java': 22}, {'classpath': ['new']}, {'environment': ['new']},
                       {'appium': {**self.runtime['appium'], 'version': '4'}}]:
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'separate state_dir'):
                reuse.required_packages(self.home, self.capture(**change), 'ubuntu')

    def test_unchanged_guest_setup_can_add_packages_but_changed_script_cannot(self):
        script = self.file.with_name('setup.sh')
        script.write_text('echo first')
        self.runtime['hooks'] = {'guest_setup': [{'script': 'setup.sh', 'interpreter': 'bash',
                                                  'arguments': [], 'timeout_seconds': 30}]}
        recorded = self.capture()
        self.record.write_text(json.dumps(recorded))
        requested = self.capture(packages=['xclip'])
        self.assertEqual(reuse.required_packages(self.home, requested, 'ubuntu'), ('xclip',))
        script.write_text('echo second')
        with self.assertRaisesRegex(ValueError, 'guest_scripts'):
            reuse.required_packages(self.home, self.capture(), 'ubuntu')
        legacy = dict(recorded)
        del legacy['guest_scripts_v2']
        self.record.write_text(json.dumps(legacy))
        self.assertEqual(reuse.required_packages(self.home, recorded, 'ubuntu'), ('python3-tk',))
        with self.assertRaisesRegex(ValueError, 'Legacy'):
            reuse.required_packages(self.home, requested, 'ubuntu')

    def test_unknown_or_inconsistent_records_never_authorize_installation(self):
        requested = self.capture()
        for invalid in [{}, {**requested, 'extra': 1}, {**requested, 'sha256': 'bad'},
                        {**requested, 'desktop': {'packages': ['xclip']}}]:
            self.record.write_text(json.dumps(invalid))
            with self.assertRaises(ValueError):
                reuse.required_packages(self.home, requested, 'ubuntu')

    def test_ubuntu_without_appium_has_no_java_or_appium_bootstrap(self):
        del self.config['appium']
        self.profile.write_text(json.dumps(self.config))
        native = guest_config.load(self.profile)
        guest_config.verify_inputs(native)
        seed = self.home / 'seed'
        prepare_seed(native, seed)
        cloud = json.loads((seed / 'user-data').read_text().split('\n', 1)[1])
        self.assertFalse((seed / 'payload.zip').exists())
        self.assertNotIn('appium', json.dumps(cloud))
        self.assertNotIn('java', json.dumps(cloud))
        self.assertNotIn('write_files', cloud)
        self.assertTrue(cloud['runcmd'])
        headless = self.home / 'headless'
        prepare_seed({**native, 'graphical': False}, headless)
        cloud = json.loads((headless / 'user-data').read_text().split('\n', 1)[1])
        self.assertNotIn('write_files', cloud)
        self.assertNotIn('runcmd', cloud)
        self.assertIn('dpkg --print-architecture', vm.acceptance(native, self.home)[-1])
        with self.assertRaisesRegex(ValueError, 'Incompatible'):
            reuse.check_installation(native, self.home)
        for change in [{'os': 'windows'}, {'arch': 'aarch64'}]:
            self.profile.write_text(json.dumps({**self.config, **change}))
            with self.assertRaises(ValueError):
                guest_config.load(self.profile)

    def test_a_corrupt_registration_is_not_overwritten(self):
        key = guest_registry.register(self.config, self.home)
        path = guest_registry.directory() / (key + '.json')
        path.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'registry'):
            vm.launch(self.config, self.home, False)
        self.assertEqual(path.read_text(), '{}')

    def test_missing_pid_file_does_not_override_an_active_listener(self):
        with socket.socket() as busy:
            busy.bind(('127.0.0.1', 0))
            busy.listen()
            conflict = {**self.config, 'ssh_port': busy.getsockname()[1]}
            with self.assertRaisesRegex(RuntimeError, 'endpoint'):
                vm.launch(conflict, self.home, False)
        self.assertEqual(guest_registry.entries(), [])

    def test_port_diagnostics_preserve_the_bind_error_if_listener_lookup_fails(self):
        with socket.socket() as busy, patch.object(subprocess, 'run', side_effect=FileNotFoundError), \
                patch('process_identity._windows_listeners', side_effect=OSError):
            busy.bind(('127.0.0.1', 0))
            busy.listen()
            port = busy.getsockname()[1]
            with self.assertRaisesRegex(reuse.EndpointUnavailable, f'SSH port {port}, OS error .*PID unknown') as caught:
                reuse.check_endpoints({'ssh_port': port})
        self.assertIsInstance(caught.exception.__cause__, OSError)

    def launch_child(self):
        import guest_qmp
        for module in (guest_qmp, vm):
            local = patch.object(module, 'endpoint', lambda home, launch: home / '.qmp' / launch / 's')
            local.start()
            self.addCleanup(local.stop)
        child = Mock(pid=999999999, returncode=None)
        child.poll.side_effect = lambda: child.returncode
        native = identity(os.getpid())
        clock = Mock()
        clock.monotonic.side_effect = lambda: 1 + clock.sleep.call_count * 5
        self.commands = []
        self.active = True

        def query(command):
            self.commands.append(command)
            if command == 'query-status':
                return {'running': self.active}
            self.assertEqual(command, 'system_powerdown')
            return {}

        def identify(pid):
            if pid == child.pid:
                return native if child.returncode is None else None
            return identity(pid)

        def start_time(pid):
            current = identify(pid)
            return current[1] if current else None

        def kill(record):
            self.assertEqual(record['pid'], child.pid)
            child.returncode = 1

        control = MagicMock()
        control.return_value.__enter__.return_value.execute.side_effect = query
        self.force = Mock(side_effect=kill)
        self.exited = Mock(side_effect=lambda seconds: child.returncode is not None)
        import process_identity

        def target(record, *, force):
            terminate = (lambda: self.force(record)) if force else None
            return nullcontext(process_identity.ProcessTarget(self.exited, terminate))

        for target, name, value in [
                (vm, 'check_endpoints', Mock()), (vm, 'identity', identify),
                (vm, 'owns_listeners', Mock(return_value=True)), (vm, 'terminate', Mock(side_effect=kill)),
                (vm, 'private_home', Mock()), (vm, 'check_directory', Mock()),
                (vm.guest_process, 'spawn', Mock(return_value=child)),
                (vm.machine, 'identity', identify), (vm.guest_lease, 'identity', identify),
                (vm.guest_lease, 'process_start', start_time),
                (vm, 'process_target', target),
                (vm.machine, 'control', control), (process_identity, 'terminate', self.force),
                (vm, 'acceptance_passed', Mock(return_value=True)),
                (vm, 'time', clock), (vm.guest_session, 'time', clock)]:
            override = patch.object(target, name, value)
            override.start()
            self.addCleanup(override.stop)
        return child

    def test_acpi_handshake_failure_cannot_escalate_a_package_error_to_force(self):
        config = dict(guest_config.load(self.profile), packages=['xclip'])
        child = self.launch_child()
        monitor = vm.machine.control
        with patch.object(vm.machine, 'control', side_effect=[monitor(), TimeoutError('busy')]), \
                patch.object(vm, 'prepare_runtime', side_effect=RuntimeError('package failure')), \
                self.assertRaisesRegex(RuntimeError, 'package failure'):
            vm.launch(config, self.home, False)
        self.assertIsNone(child.poll())
        self.assertEqual(self.commands, ['query-status'])
        vm.terminate.assert_not_called()
        self.assertEqual(guest_registry.state(config)[0], 'recovery-required')
        self.assertFalse((self.home / 'session.lock').exists())
        vm.stop(config, self.home, True)
        self.force.assert_called_once()

    def test_retry_final_status_within_budget_never_replays_successful_work(self):
        config = dict(guest_config.load(self.profile), packages=['xclip'])
        self.launch_child()
        monitor = vm.machine.control
        with patch.object(vm.machine, 'control', side_effect=[monitor(), TimeoutError(), monitor()]), \
                patch.object(vm, 'prepare_runtime', return_value=0) as prepare, \
                patch.object(vm, 'acceptance_passed', return_value=True) as accept:
            vm.launch(config, self.home, False)
        accept.assert_called_once()
        prepare.assert_called_once()
        vm.time.sleep.assert_called_once()
        vm.terminate.assert_not_called()
        self.assertEqual(guest_registry.state(config)[0], 'ready')

    def test_legacy_order_during_startup_never_requests_force(self):
        config = guest_config.load(self.profile)
        self.launch_child()

        def publish(*_):
            record = vm.read_record(self.home)
            self.assertNotIn('token', record)  # Old clients cannot discover a live supervisor.
            vm.write_record(self.home / ('stop-' + record['session'] + '.json'), {'force': False})
            return True

        with patch.object(vm, 'acceptance_passed', side_effect=publish), self.assertRaisesRegex(RuntimeError, 'stop'):
            vm.launch(config, self.home, False)
        vm.terminate.assert_not_called()
        self.assertTrue(list(self.home.glob('stop-*.json')))
        self.assertNotEqual(guest_registry.state(config)[0], 'ready')

    def test_scope_change_during_socket_creation_prevents_launch(self):
        config = guest_config.load(self.profile)
        self.launch_child()

        def change(_, **options):
            if options.get('exclusive'):
                (self.home / 'dedicated.json').write_text('{"scope":"next"}')

        vm.private_home.side_effect = change
        with self.assertRaisesRegex(RuntimeError, 'Dedicated'):
            vm.launch(config, self.home, False)
        vm.guest_process.spawn.assert_not_called()
        vm.acceptance_passed.assert_not_called()

    def test_scope_must_remain_valid_for_each_acceptance_probe(self):
        self.launch_child()

        def change(_):
            (self.home / 'dedicated.json').write_text('{"scope":"next"}')

        vm.time.sleep.side_effect = change
        with patch.object(vm, 'acceptance_passed', return_value=False) as check, \
                self.assertRaisesRegex(RuntimeError, 'Dedicated'):
            vm.launch(guest_config.load(self.profile), self.home, False)
        check.assert_called_once()
        vm.terminate.assert_not_called()

    def test_force_uses_one_peer_check_and_never_reports_unconfirmed_exit_as_acpi(self):
        config = guest_config.load(self.profile)
        self.launch_child()
        vm.launch(config, self.home, False)
        self.force.side_effect = None  # Simulate a delayed exit after the final signal.
        vm.machine.control.reset_mock()
        before = vm.read_record(self.home)
        with self.assertRaisesRegex(RuntimeError, 'exit not confirmed'):
            vm.stop(config, self.home, force=True)
        vm.machine.control.assert_called_once_with(self.home, before, peer_only=True)
        self.force.assert_called_once()
        self.assertEqual(vm.read_record(self.home)['phase'], 'stopping')
        self.assertNotIn('system_powerdown', self.commands)

    def test_wait_reclaims_in_the_original_namespace_and_never_escalates(self):
        config = guest_config.load(self.profile)
        child = self.launch_child()
        vm.launch(config, self.home, False)

        def confirm_exit(seconds):
            self.assertEqual(self.commands[-1], 'system_powerdown')
            self.assertFalse((self.home / vm.guest_lease.TEST).exists())
            with vm.guest_lease.guard(self.home / vm.guest_lease.STOP):
                child.returncode = 0
                return True

        self.exited.side_effect = confirm_exit
        vm.main(['stop', str(self.profile), '--wait'])
        self.exited.assert_called_once_with(60)
        self.assertEqual(self.commands.count('system_powerdown'), 1)
        self.force.assert_not_called()
        self.assertFalse((self.home / 'running.json').exists())
        with patch.object(vm.guest_lease, 'location', return_value='new-namespace'):
            self.assertEqual(guest_registry.state(config), ('stopped', None))

    def test_force_wait_releases_both_guards_after_dispatch(self):
        config = guest_config.load(self.profile)
        self.launch_child()
        vm.launch(config, self.home, False)

        def confirmed(seconds):
            self.force.assert_called_once()
            with vm.guest_lease.guard(self.home / vm.guest_lease.TEST), \
                    vm.guest_lease.guard(self.home / vm.guest_lease.STOP):
                self.assertEqual(vm.read_record(self.home)['phase'], 'stopping')
                return True

        self.exited.side_effect = confirmed
        vm.stop(config, self.home, True, wait=True)
        self.exited.assert_called_once_with(60)
        self.assertIsNone(vm.read_record(self.home))

    def test_force_grace_period_shares_the_budget_and_stops_if_scope_changes(self):
        config = guest_config.load(self.profile)
        self.launch_child()
        vm.launch(config, self.home, False)
        record = vm.read_record(self.home)
        vm.write_record(self.home / 'running.json', {**record, 'phase': 'stopping'})
        for dedicated in (False, True):
            with self.subTest(dedicated=dedicated):
                target = Mock()
                target.wait.side_effect = [False, True]
                vm.time.monotonic.side_effect = [5, 16, 16]
                if dedicated:
                    (self.home / 'dedicated.json').write_text('{"scope":"next"}')
                    with self.assertRaisesRegex(RuntimeError, 'Dedicated'):
                        vm.wait_after_force(target, self.home, record, 65)
                    target.kill.assert_not_called()
                else:
                    self.assertTrue(vm.wait_after_force(target, self.home, record, 65))
                    target.kill.assert_called_once_with()
                    self.assertEqual([call.args[0] for call in target.wait.call_args_list], [10, 49])

    def test_old_profile_with_an_extra_monitor_can_still_stop_its_original_guest(self):
        self.running()
        self.profile.write_text(json.dumps(dict(self.config, qemu_args=['-qmp', 'stdio'])))
        vm.main(['stop', str(self.profile)])
        request = next(self.home.glob('stop-*.json'))
        self.assertFalse(json.loads(request.read_text())['force'])
        with self.assertRaisesRegex(ValueError, 'monitor'):
            vm.main(['run', str(self.profile)])

    def test_busy_qmp_preserves_exit_evidence_and_retry_only_reclaims_the_same_launch(self):
        config = guest_config.load(self.profile)
        child = self.launch_child()
        with socket.socket() as busy:
            busy.bind(('127.0.0.1', 0))
            port = busy.getsockname()[1]
            config['qmp_port'] = port
            vm.launch(config, self.home, False)
            original = vm.read_record(self.home)

            def takeover(seconds):
                child.returncode = 0
                busy.listen()
                return True

            self.exited.side_effect = takeover
            with self.assertRaisesRegex(RuntimeError, f'cleanup is pending.*QMP port {port}, OS error') as caught:
                vm.stop(config, self.home, False, wait=True, expected_launch=original['launch'])
            if os.name == 'nt':
                self.assertIn(f'listener PID {os.getpid()}', str(caught.exception))
            vm.time.sleep.assert_not_called()
            self.assertEqual(vm.read_record(self.home), {**original, 'phase': 'stopping'})
            self.assertTrue(busy.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN))

        vm.stop(config, self.home, False, wait=True, expected_launch=original['launch'])
        self.assertFalse((self.home / 'running.json').exists())
        self.assertEqual(self.commands.count('system_powerdown'), 1)
        self.force.assert_not_called()

    def test_rebinding_waits_without_holding_locks_or_repeating_shutdown(self):
        config = guest_config.load(self.profile)
        child = self.launch_child()
        with socket.socket() as draining, patch.object(reuse, 'listener_pids', return_value=set()):
            draining.bind(('127.0.0.1', 0))
            config['qmp_port'] = draining.getsockname()[1]
            vm.launch(config, self.home, False)
            launch = vm.read_record(self.home)['launch']

            def release_port(seconds):
                with vm.guest_lease.guard(self.home / vm.guest_lease.SESSION), \
                        vm.guest_lease.guard(self.home / vm.guest_lease.TEST):
                    self.assertEqual(vm.read_record(self.home)['phase'], 'stopping')
                    draining.close()

            def exit_first(seconds):
                child.returncode = 0
                return True

            self.exited.side_effect = exit_first
            vm.time.sleep.side_effect = release_port
            vm.stop(config, self.home, False, wait=True, expected_launch=launch)
            vm.time.sleep.assert_called_once()
        self.assertEqual(self.commands.count('system_powerdown'), 1)
        self.assertFalse((self.home / 'running.json').exists())

    def test_drain_timeout_uses_only_the_remaining_exit_budget(self):
        config = guest_config.load(self.profile)
        child = self.launch_child()
        now = [0.0]
        with socket.socket() as draining, patch.object(reuse, 'listener_pids', return_value=set()):
            draining.bind(('127.0.0.1', 0))
            config['qmp_port'] = draining.getsockname()[1]
            vm.launch(config, self.home, False)
            initial = vm.read_record(self.home)

            def delayed_exit(seconds):
                now[0] = seconds - .05
                child.returncode = 0
                return True

            self.exited.side_effect = delayed_exit
            vm.time.monotonic.side_effect = lambda: now[0]
            def late_release(seconds):
                now[0] += seconds + .025
                draining.close()

            vm.time.sleep.side_effect = late_release
            with self.assertRaisesRegex(RuntimeError, 'cleanup is pending.*QMP port'):
                vm.stop(config, self.home, False, wait=True, expected_launch=initial['launch'])
            vm.time.sleep.assert_called_once()
            self.assertAlmostEqual(vm.time.sleep.call_args.args[0], .05)
            self.assertEqual(vm.read_record(self.home), {**initial, 'phase': 'stopping'})
            self.force.assert_not_called()

    def test_completion_after_relaunch_does_not_recover_the_replacement(self):
        config = guest_config.load(self.profile)
        self.launch_child()
        vm.launch(config, self.home, False)
        original = vm.read_record(self.home)
        replacement = {**original, 'launch': 'd' * 32}

        def relaunch(seconds):
            vm.write_record(self.home / 'running.json', replacement)
            return True

        self.exited.side_effect = relaunch
        with patch.object(vm.guest_session, 'recover') as recover:
            vm.stop(config, self.home, False, wait=True, expected_launch=original['launch'])
            recover.assert_not_called()
        self.assertEqual(vm.read_record(self.home), replacement)
        self.assertEqual(self.commands.count('system_powerdown'), 1)

    def test_original_stop_does_not_recover_a_replacement_lease_before_dispatch(self):
        config = guest_config.load(self.profile)
        self.launch_child()
        vm.launch(config, self.home, False)
        original = vm.read_record(self.home)
        replacement = {**original, 'launch': 'c' * 32}
        lease = self.home / vm.guest_lease.TEST
        observe = vm.process_target

        def relaunch(record, *, force):
            vm.write_record(self.home / 'running.json', replacement)
            owner = vm.guest_lease.create(lease, 'a' * 32)
            born = owner['identity'][1]
            owner['identity'][1] = type(born)(int(born) + 1)
            vm.write_record(lease / 'owner.json', owner)
            return observe(record, force=force)

        with patch.object(vm, 'process_target', relaunch), self.assertRaisesRegex(RuntimeError, 'ownership changed'):
            vm.stop(config, self.home, False, wait=True, expected_launch=original['launch'])
        self.assertEqual(vm.read_record(self.home), replacement)
        self.assertEqual(vm.guest_lease.owner_status(lease), 'owner-exited')
        self.assertNotIn('system_powerdown', self.commands)
        self.force.assert_not_called()

    def test_graceful_wait_timeout_never_escalates_or_removes_the_live_guest(self):
        config = guest_config.load(self.profile)
        self.launch_child()
        vm.launch(config, self.home, False)
        with self.assertRaisesRegex(RuntimeError, 'exit not confirmed'):
            vm.main(['stop', str(self.profile), '--wait'])
        self.exited.assert_called_once_with(60)
        self.force.assert_not_called()
        self.assertEqual(self.commands.count('system_powerdown'), 1)
        self.assertEqual(vm.read_record(self.home)['phase'], 'stopping')
        self.assertFalse((self.home / 'test-environment.lock').exists())

    def test_recovery_ocr_cannot_type_or_mark_an_installer_after_stop(self):
        import macos_install
        config = dict(self.config, os='macos')
        child = self.launch_child()
        record = vm.machine.launched(config, self.home, 'a' * 32, 'b' * 32, child.pid, vm.identity(child.pid))
        vm.write_record(self.home / 'running.json', record)
        driver = macos_install.RecoveryInstaller(config, self.home, record)
        driver.phase = 'waiting-terminal'

        def interrupt(_):
            vm.stop(config, self.home, False)
            return 'bash-3.2#'

        with patch.object(macos_install, 'identity', vm.identity), \
                patch.object(macos_install, 'owns_listeners', return_value=True), patch.object(macos_install, 'Qmp'), \
                patch.object(driver, 'screen_text', side_effect=interrupt), patch.object(macos_install, 'press_keys') as keys, \
                self.assertRaisesRegex(RuntimeError, 'ownership changed'):
            driver.tick()
        keys.assert_not_called()
        self.assertFalse(driver.marker.exists())
        self.assertEqual(vm.read_record(self.home)['phase'], 'stopping')

    def test_installer_holds_the_guard_through_the_last_key(self):
        import macos_install
        config = dict(self.config, os='macos')
        child = self.launch_child()
        record = vm.machine.launched(config, self.home, 'a' * 32, 'b' * 32, child.pid, vm.identity(child.pid))
        vm.write_record(self.home / 'running.json', record)
        driver = macos_install.RecoveryInstaller(config, self.home, record)
        driver.phase = 'waiting-terminal'
        entered = []

        def press(_, keys):
            entered.append(keys)
            if len(entered) == 1 or keys == ['ret']:
                with self.assertRaises(FileExistsError):
                    vm.stop(config, self.home, True)

        with patch.object(macos_install, 'identity', vm.identity), \
                patch.object(macos_install, 'owns_listeners', return_value=True), patch.object(macos_install, 'Qmp'), \
                patch.object(driver, 'screen_text', return_value='bash-3.2#'), \
                patch.object(macos_install, 'press_keys', side_effect=press):
            driver.tick()
        self.assertEqual(entered[-1], ['ret'])
        self.force.assert_not_called()
        self.assertEqual(vm.read_record(self.home), record)

    def test_status_observes_pause_and_resume_without_replaying_startup_under_a_borrower(self):
        config = dict(guest_config.load(self.profile), packages=['xclip'])
        self.launch_child()
        with patch.object(vm, 'prepare_runtime', return_value=0) as prepare:
            vm.launch(config, self.home, False)
            before = (self.home / 'running.json').read_bytes()
            with TestEnvironmentOwner(self.home) as owner, patch.object(reuse, 'owns_listeners', return_value=True):
                reuse.reserve_guest(owner, config)
                for self.active, phase in [(True, 'ready'), (False, 'paused'), (True, 'ready')]:
                    self.assertEqual(guest_registry.state(config)[0], phase)
                    self.assertEqual((self.home / 'running.json').read_bytes(), before)
                with self.assertRaises(FileExistsError):
                    vm.stop(config, self.home, True)
            prepare.assert_called_once()
        self.force.assert_not_called()

    def test_transient_monitor_failure_never_publishes_or_borrows_stale_ready(self):
        self.launch_child()
        config = guest_config.load(self.profile)
        vm.launch(config, self.home, False)
        with patch.object(vm.machine, 'control', side_effect=TimeoutError('busy')):
            self.assertEqual(guest_registry.state(config)[0], 'unknown')
            with TestEnvironmentOwner(self.home) as owner, self.assertRaisesRegex(RuntimeError, 'ready'):
                reuse.reserve_guest(owner, config)
        self.assertEqual(guest_registry.state(config)[0], 'ready')

    def test_boot_reservation_contention_waits_without_an_apt_attempt(self):
        self.launch_child()
        config = dict(guest_config.load(self.profile), packages=['xclip'])
        borrower = ExitStack()
        self.addCleanup(borrower.close)

        def accept(*args, **kwargs):
            if vm.acceptance_passed.call_count == 1:
                borrower.enter_context(TestEnvironmentOwner(self.home))
            return True

        def tick(_):
            self.assertEqual(vm.read_record(self.home)['phase'], 'booting')
            install.assert_not_called()
            borrower.close()

        vm.acceptance_passed.side_effect = accept
        vm.time.sleep.side_effect = tick
        with patch.object(vm, 'ensure_packages') as install:
            vm.launch(config, self.home, False)
        install.assert_called_once()
        self.assertEqual(vm.read_record(self.home)['phase'], 'ready')

    def test_cancel_during_boot_does_not_wait_for_or_terminate_an_active_borrower(self):
        self.launch_child()
        borrower = ExitStack()
        self.addCleanup(borrower.close)

        def cancel(*_):
            borrower.enter_context(TestEnvironmentOwner(self.home))
            raise vm.Cancelled(signal.SIGINT)

        config = guest_config.load(self.profile)
        with patch.object(vm, 'acceptance_passed', side_effect=cancel), self.assertRaises(vm.Cancelled):
            vm.launch(config, self.home, False)
        vm.terminate.assert_not_called()
        self.assertTrue((self.home / 'test-environment.lock').exists())
        self.assertNotEqual(guest_registry.state(config)[0], 'ready')
        with self.assertRaises(FileExistsError):
            vm.stop(config, self.home, True)
        borrower.close()
        vm.stop(config, self.home, True)
        self.force.assert_called_once()

    def test_late_stop_cannot_target_a_replacement_instance(self):
        config = guest_config.load(self.profile)
        child = self.launch_child()
        vm.launch(config, self.home, False)
        old = vm.read_record(self.home)['launch']
        child.returncode = 0
        self.launch_child().pid = 999999998
        with patch.object(vm.guest_session, 'check_endpoints'):
            vm.launch(config, self.home, False)
        current = vm.read_record(self.home)
        self.assertNotEqual(current['launch'], old)
        for force in (False, True):
            with self.assertRaisesRegex(RuntimeError, 'no longer current'):
                vm.stop(config, self.home, force, expected_launch=old)
        self.assertNotIn('system_powerdown', self.commands)
        self.force.assert_not_called()
        self.assertEqual(vm.read_record(self.home), current)
        vm.stop(config, self.home, False, expected_launch=current['launch'])
        self.assertEqual(self.commands.count('system_powerdown'), 1)

    def test_running_resources_are_evaluated_independently_of_disk_compatibility(self):
        self.launch_child()
        config = dict(guest_config.load(self.profile), qemu_args=['-accel', 'tcg'])
        vm.launch(config, self.home, False)
        with patch.object(reuse, 'owns_listeners', return_value=True):
            for changes in (dict(qemu_args=['-accel', 'kvm']), dict(qemu_args=['-machine', 'q35,accel=kvm']),
                            dict(memory=4096), dict(cpus=4), dict(qemu_runtime='whpx-reset')):
                with self.subTest(changes=changes), self.assertRaisesRegex(RuntimeError, 'Running guest'), \
                        TestEnvironmentOwner() as owner:
                    reuse.reserve_guest(owner, dict(config, **changes))
            with TestEnvironmentOwner() as owner:
                ready = reuse.reserve_guest(owner, dict(config, cpus=1, memory=1024))
                self.assertEqual(ready['runtime']['accelerator'], 'tcg')
            with self.assertRaisesRegex(ValueError, 'without fallback'):
                vm.machine.runtime(dict(config, qemu_args=['-accel', 'kvm', '-accel', 'tcg']))

    def test_unknown_legacy_runtime_does_not_prove_explicit_system_selection(self):
        self.running()
        implicit = guest_config.load(self.profile)
        explicit = dict(implicit, qemu_runtime='system')
        with patch.object(reuse, 'owns_listeners', return_value=True):
            self.assertEqual(reuse.ready_record(implicit)['phase'], 'ready')
            with self.assertRaisesRegex(RuntimeError, 'qemu_runtime'):
                reuse.ready_record(explicit)
            with self.assertRaisesRegex(RuntimeError, 'qemu_runtime'):
                vm.machine.require_runtime(explicit, {'version': 2}, self.config)

    def test_startup_apt_can_be_proved_after_launcher_death_but_never_adopted(self):
        import guest_recovery
        config = dict(guest_config.load(self.profile), packages=['xclip'])
        self.launch_child()
        transport = Mock(target='guest')
        transport.ssh.return_value = ['ssh']
        inventory = b'xclip\tamd64\tinstall ok installed\n'
        verified = []

        def answer(*args, **kwargs):
            if transport.run.call_count == 5:
                record = vm.read_record(self.home)
                work = vm.guest_lease.read(self.home / vm.guest_lease.TEST)
                self.assertEqual(work['work'], dict(kind='apt', packages=['xclip'],
                                                     user=config['ssh_user'], session=record['session']))
                with patch.object(reuse, 'owns_listeners', return_value=True), \
                        patch.object(guest_recovery, '_probe', return_value=inventory) as probe:
                    self.assertFalse(reuse.completion_check(config)(work))  # launcher still active
                    probe.assert_not_called()
                    with patch.object(vm.machine, 'launcher', return_value=None):
                        with self.assertRaises(RuntimeError):
                            reuse.ready_record(config)
                        verified.append(reuse.completion_check(config)(work))
                        self.assertEqual(vm.read_record(self.home)['phase'], 'booting')
                        probe.return_value = b''
                        self.assertFalse(reuse.completion_check(config)(work))
            return [b'amd64', b'', b'Inst xclip (1)', b'', b'', inventory][transport.run.call_count - 1]

        transport.run.side_effect = answer
        with patch.object(vm, 'GuestTransport', return_value=transport):
            vm.launch(config, self.home, False)
        self.assertEqual(verified, [True])

    def test_startup_retains_uncertain_apt_without_retry_or_powerdown(self):
        config = dict(guest_config.load(self.profile), packages=['xclip'], timeout=15)
        self.launch_child()
        transport = Mock(target='guest')
        transport.ssh.return_value = ['ssh']
        transport.run.side_effect = [b'amd64', b'', b'Inst xclip (1)', subprocess.TimeoutExpired('apt', 300)]
        with patch.object(vm, 'GuestTransport', return_value=transport), self.assertRaises(subprocess.TimeoutExpired):
            vm.launch(config, self.home, False)
        self.assertEqual(transport.run.call_count, 4)
        transport.close.assert_called_once()
        self.assertNotIn('system_powerdown', self.commands)
        vm.terminate.assert_not_called()
        self.assertEqual(guest_registry.state(self.config)[0], 'runtime-uncertain')
        self.assertTrue((self.home / 'test-environment.lock').is_dir())
        self.assertFalse((self.home / 'session.lock').exists())

    def test_recovery_status_write_failure_does_not_authorize_shutdown(self):
        config = dict(guest_config.load(self.profile), packages=['xclip'])
        self.launch_child()
        write = vm.write_record

        def publish(path, record):
            if record.get('phase') == 'runtime-uncertain':
                raise PermissionError('unwritable')
            write(path, record)

        def interrupt(transport, packages, owner):
            with owner.guest_mutation():
                owner.cancellation.request(signal.SIGINT)
                owner.cancellation.request(signal.SIGTERM)
                owner.checkpoint()

        diagnostics = Mock()
        diagnostics.write.side_effect = BrokenPipeError()
        with patch.object(vm, 'write_record', side_effect=publish), patch.object(sys, 'stderr', diagnostics), \
                patch.object(vm, 'ensure_packages', side_effect=interrupt), self.assertRaises(vm.Cancelled) as caught:
            vm.launch(config, self.home, False)
        self.assertEqual(caught.exception.status, 128 + signal.SIGINT)
        self.assertTrue((self.home / 'test-environment.lock').exists())
        self.assertNotIn('system_powerdown', self.commands)
        vm.terminate.assert_not_called()

    def test_repeated_signals_during_recovery_preserve_original_cancellation(self):
        config = dict(guest_config.load(self.profile), packages=['xclip'])
        self.launch_child()
        write = vm.write_record

        def interrupt(transport, packages, owner):
            with owner.guest_mutation():
                signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
                owner.checkpoint()

        def publish(path, record):
            if record.get('phase') == 'runtime-uncertain':
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            write(path, record)

        def cancel(number, frame):
            raise vm.Cancelled(number)

        self.addCleanup(signal.signal, signal.SIGTERM, signal.signal(signal.SIGTERM, cancel))
        with patch.object(vm, 'ensure_packages', side_effect=interrupt), patch.object(vm, 'write_record', side_effect=publish), \
                self.assertRaises(vm.Cancelled) as caught:
            vm.launch(config, self.home, False)
        self.assertEqual(caught.exception.status, 130)
        vm.terminate.assert_not_called()
        self.assertFalse((self.home / 'session.lock').exists())
        self.assertTrue((self.home / 'test-environment.lock').exists())

    def test_retained_runtime_only_stops_after_recovery_and_explicit_request(self):
        config = dict(guest_config.load(self.profile), packages=['xclip'])
        self.launch_child()
        lock = self.home / 'test-environment.lock'

        def lost_reply(transport, packages, owner):
            with owner.guest_mutation():
                raise RuntimeError('lost reply')

        with patch.object(vm, 'ensure_packages', side_effect=lost_reply), self.assertRaisesRegex(RuntimeError, 'lost reply'):
            vm.launch(config, self.home, False)
        self.assertEqual(json.loads((lock / 'owner.json').read_text())['phase'], 'cleanup-uncertain')
        with self.assertRaises(FileExistsError):
            vm.stop(config, self.home, True)
        self.force.assert_not_called()
        # Simulate verified out-of-band recovery in the fixture.
        (lock / 'owner.json').unlink()
        lock.rmdir()
        vm.stop(config, self.home, False)
        self.assertEqual(self.commands.count('system_powerdown'), 1)
        vm.terminate.assert_not_called()
        reuse.check_idle(self.home)

    def test_failed_package_check_requests_shutdown_once_without_marking_ready(self):
        config = dict(guest_config.load(self.profile), packages=['xclip'])
        receipt = self.home / 'installed.json'
        original = receipt.read_bytes()
        self.launch_child()
        with patch.object(vm, 'prepare_runtime', side_effect=RuntimeError('first failure')) as prepare, \
                patch.object(vm, 'write_record', wraps=vm.write_record) as write, \
                self.assertRaisesRegex(RuntimeError, 'first failure'):
            vm.launch(config, self.home, False)
        prepare.assert_called_once()
        self.assertEqual(self.commands.count('system_powerdown'), 1)
        vm.terminate.assert_not_called()
        self.assertNotIn('ready', [call.args[1].get('phase') for call in write.call_args_list])
        self.assertEqual(receipt.read_bytes(), original)
        self.assertFalse((self.home / 'session.lock').exists())

    def test_appium_checks_additions_under_the_test_lease_before_forwarding(self):
        import test_environment as environment
        requested = self.capture(packages=['xclip'])
        original = self.record.read_bytes()
        transport = Mock()

        def verify(actual_transport, packages, owner):
            self.assertIs(actual_transport, transport)
            self.assertEqual(owner.path, self.home / 'test-environment.lock')
            self.assertTrue((self.home / 'test-environment.lock').is_dir())
            self.assertEqual(packages, tuple(requested['desktop']['packages']))
            raise RuntimeError('stop before forwarding')
        options = {'workspace': self.home, 'appium': {'guest': self.profile},
                   'environment': {}, 'requirements': self.file}
        with patch.object(reuse, 'ready_record'), \
                patch.object(environment, 'LinuxTransport', return_value=transport), \
                patch.object(environment, 'ensure_packages', side_effect=verify), \
                self.assertRaisesRegex(RuntimeError, 'stop before forwarding'):
            environment.run(options, ['unused'])
        transport.forward.assert_not_called()
        transport.close.assert_called_once()
        self.assertEqual(self.record.read_bytes(), original)
        self.assertFalse((self.home / 'test-environment.lock').exists())


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.transport = Mock(target='test@127.0.0.1')
        self.transport.ssh.return_value = ['ssh']
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.lock = self.home / 'test-environment.lock'

    def install(self, packages):
        with TestEnvironmentOwner(self.home) as owner:
            ensure_packages(self.transport, packages, owner)

    def commands(self):
        return [shlex.split(call.args[0][-1]) for call in self.transport.run.call_args_list]

    def test_install_missing_only_then_recheck_and_skip_installed(self):
        existing = b'python3-tk\tamd64\tinstall ok installed\n'
        complete = existing + b'libfaketime\tamd64\tinstall ok installed\n'
        self.transport.run.side_effect = [b'amd64', existing, b'Inst libfaketime (1.0 Ubuntu [amd64])',
                                          b'', b'', complete, b'amd64', complete]
        for _ in range(2):
            self.install(['libfaketime', 'python3-tk', 'libfaketime'])
        writes = [args for args in self.commands() if args[0] == 'sudo']
        self.assertEqual(len(writes), 1)
        self.assertRegex(writes[0][writes[0].index('-c') + 1],
                         r'^"\$@" && /usr/bin/mkdir -m 700 -- /run/qemu-guests-apt\.[0-9a-f]{32}$')
        self.assertEqual(writes[0][-2:], ['install', 'libfaketime'])
        self.assertIn('--no-remove', writes[0])
        self.assertIn('--no-upgrade', writes[0])
        self.assertIn('--no-install-recommends', writes[0])
        self.assertIn('--simulate', self.commands()[2])
        self.assertIn('DPkg::Tools::options::/usr/bin/python3::Version=3', writes[0])
        self.assertTrue(any(a.startswith('DPkg::Pre-Install-Pkgs::=') and 'libfaketime=1.0' in a
                            for a in writes[0]))
        self.assertIn(['dpkg', '--audit'], self.commands())
        self.assertFalse(self.lock.exists())

    def test_no_source_fallback_or_unreviewed_installation(self):
        for package in ['setup.sh', 'build-essential', 'gcc', 'foo-', 'foo+', '--option', 'tk;echo', '.*']:
            self.transport.reset_mock()
            self.transport.run.side_effect = [b'amd64', b'']
            with self.subTest(package=package), self.assertRaises(ValueError):
                self.install([package])
            self.assertFalse(any('apt-get' in args for args in self.commands()))

    def test_read_only_preflight_timeout_does_not_retain_a_lease(self):
        self.transport.run.side_effect = [b'amd64', b'', subprocess.TimeoutExpired('plan', 90)]
        with self.assertRaises(subprocess.TimeoutExpired):
            self.install(['xclip'])
        self.assertFalse(self.lock.exists())

    def test_lost_install_acknowledgement_retains_lease_until_recovery(self):
        self.transport.run.side_effect = [b'amd64', b'', b'Inst xclip (1)', subprocess.TimeoutExpired('apt', 300)]
        with self.assertRaises(subprocess.TimeoutExpired):
            self.install(['xclip'])
        self.assertEqual(json.loads((self.lock / 'owner.json').read_text())['phase'], 'cleanup-uncertain')
        with self.assertRaises(FileExistsError):
            self.install(['xclip'])
        self.assertEqual(sum('sudo' in args for args in self.commands()), 1)

    def test_cancellation_during_install_is_preserved_with_the_lease(self):
        cancelled = vm.Cancelled(2)
        self.transport.run.side_effect = [b'amd64', b'', b'Inst xclip (1)', cancelled]
        with self.assertRaises(vm.Cancelled) as raised:
            self.install(['xclip'])
        self.assertIs(raised.exception, cancelled)
        self.assertEqual(json.loads((self.lock / 'owner.json').read_text())['phase'], 'cleanup-uncertain')

    def test_unfinished_dpkg_configuration_prevents_release(self):
        self.transport.run.side_effect = [b'amd64', b'', b'Inst xclip (1)', b'', b'partially installed']
        with self.assertRaisesRegex(RuntimeError, 'verification failed'):
            self.install(['xclip'])
        self.assertTrue(self.lock.is_dir())

    def test_apt_hook_accepts_reviewed_unpack_and_configuration(self):
        transaction = ('VERSION 3\noption=value\n\n'
                       'xclip - - none < 1.0 amd64 none /path/xclip.deb\n'
                       'font - - none < 2:1.0 all foreign /path/font.deb\n'
                       'xclip - - none < 1.0 amd64 none **CONFIGURE**\n')
        self.assertTrue(guest_apt_guard.matches(io.StringIO(transaction), {'xclip': '1.0', 'font': '2:1.0'}))

    def test_apt_hook_rejects_unreviewed_changes_before_unpack(self):
        unpack = 'xclip - - none < 1.0 amd64 none /path/xclip.deb\n'
        for action in [unpack.replace('1.0', '2.0'), unpack.replace('amd64', 'i386'),
                       unpack.replace('- - none', '0.5 amd64 none'), unpack + unpack,
                       unpack + 'other - - none < 1.0 amd64 none /path/other.deb\n',
                       unpack + 'other - - none < 1.0 amd64 none **CONFIGURE**\n',
                       unpack.replace('/path/xclip.deb', '**REMOVE**'), '', 'invalid']:
            with self.subTest(action=action):
                self.assertFalse(guest_apt_guard.matches(io.StringIO('VERSION 3\n\n' + action), {'xclip': '1.0'}))

    def test_plan_rejects_upgrades_removals_and_transitive_build_tools(self):
        for extra in [b'Inst old [1] (2)', b'Remv package [1]', b'Inst g++ (1)', b'Inst gcc-14 (1)',
                      b'Inst python3-dev (1)', b'Inst linux-headers-dev (1)', b'Inst gfortran-14 (1)',
                      b'Inst golang-go (1)']:
            self.transport.reset_mock()
            self.transport.run.side_effect = [b'amd64', b'', b'Inst xclip (1)\n' + extra]
            with self.subTest(extra=extra), self.assertRaises(RuntimeError):
                self.install(['xclip'])
            self.assertFalse(any('sudo' in args for args in self.commands()))

    def test_no_retry_or_success_when_post_install_verification_fails(self):
        self.transport.run.side_effect = [b'amd64', b'', b'Inst xclip (1)', b'', b'', b'']
        with self.assertRaisesRegex(RuntimeError, 'verification failed'):
            self.install(['xclip'])
        self.assertEqual(sum('sudo' in args for args in self.commands()), 1)

    def test_foreign_library_does_not_satisfy_amd64_requirement(self):
        self.transport.run.side_effect = [b'amd64', b'libfaketime\ti386\tinstall ok installed\n', b'']
        with self.assertRaisesRegex(RuntimeError, 'plan'):
            self.install(['libfaketime'])
        self.assertIn('--simulate', self.commands()[-1])

    def test_arch_independent_and_held_packages_are_already_installed(self):
        self.transport.run.side_effect = [
            b'amd64', b'fonts-noto-core\tall\tinstall ok installed\nxclip\tamd64\thold ok installed\n']
        self.install(['fonts-noto-core', 'xclip'])
        self.assertEqual(len(self.commands()), 2)

    def test_foreign_architecture_cannot_install_anything(self):
        self.transport.run.return_value = b'arm64'
        with self.assertRaisesRegex(RuntimeError, 'amd64'):
            self.install(['xclip'])
        self.assertEqual(self.commands(), [['dpkg', '--print-architecture']])


if __name__ == '__main__':
    unittest.main()
