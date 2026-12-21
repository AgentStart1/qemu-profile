"""Work-guest media, forwarding, concurrency and cancellation contracts."""
import importlib.util
from contextlib import closing
import io
import json
import hashlib
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET
import zipfile

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import guest_config
import guest_qmp
import guest_seed
spec = importlib.util.spec_from_file_location('guest_vm', SCRIPTS / 'guest-vm.py')
vm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vm)


class GuestTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.registry = patch.dict(os.environ, {'QEMU_GUESTS_REGISTRY_DIR': str(self.root / 'registry')})
        self.registry.start()
        self.addCleanup(self.registry.stop)
        if not self._testMethodName.startswith('test_independent_native_'):
            # Mock launches never bind a real socket. Keep even long paths
            # inside the fixture instead of using the operator's fallback.
            for module in (guest_qmp, vm):
                local = patch.object(module, 'endpoint', lambda home, launch: home / '.qmp' / launch / 's')
                local.start()
                self.addCleanup(local.stop)
        for name, content in [('access', b'private fixture'), ('access.pub', b'ssh-ed25519 AAAA fixture'),
                              ('runtime.zip', b'runtime fixture'), ('base', b'image fixture')]:
            (self.root / name).write_bytes(content)
        self.profile = self.root / 'guest.json'
        with zipfile.ZipFile(self.root / 'runtime.zip', 'w') as archive:
            archive.writestr('runtime.json', json.dumps({'platform': 'linux', 'arch': 'x64'}))
        self.data = {'name': 'work', 'os': 'ubuntu', 'state_dir': 'state', 'base_image': 'base',
                     'media_sha256': hashlib.sha256(b'image fixture').hexdigest(),
                     'access_key': 'access', 'ssh_port': 2230,
                     'appium': {'host_port': 24730, 'runtime_archive': 'runtime.zip', 'sha256': hashlib.sha256((self.root / 'runtime.zip').read_bytes()).hexdigest()}}

    def config(self, **changes):
        self.profile.write_text(json.dumps({**self.data, **changes}))
        return guest_config.load(self.profile)

    def test_all_installers_allow_an_explicit_native_profile(self):
        self.data.pop('appium')
        for name in ('ubuntu.json', 'ubuntu-virgl-whpx.json', 'windows.json', 'macos-adapter.json'):
            with self.subTest(profile=name):
                settings = json.loads((SCRIPTS.parent / 'profiles' / name).read_text())
                settings.pop('appium', None)
                self.profile.write_text(json.dumps(settings))
                native = guest_config.load(self.profile)
                self.assertNotIn('appium', native)
                self.assertIsNone(vm.installation_record(native)['appium_sha256'])
        (self.root / 'adapter').mkdir()
        (self.root / 'adapter' / 'init').write_text('fixture')
        custom = self.config(os='custom', seed_dir='adapter', install_args=['-boot', 'c'], acceptance=['probe'])
        guest_seed.prepare_seed(custom, self.root / 'custom')
        self.assertEqual([p.name for p in (self.root / 'custom').iterdir()], ['init'])
        self.assertEqual(vm.acceptance(custom, self.root), ['probe'])

    def test_native_windows_provisions_the_same_account_and_desktop_without_runtime(self):
        self.data.pop('appium')
        self.data['installer_iso'] = self.data.pop('base_image')
        native = self.config(os='windows', graphical=True, qmp_port=2250, qemu_runtime='system')
        guest_config.verify_inputs(native)
        seed = self.root / 'seed'
        guest_seed.prepare_seed(native, seed)
        with zipfile.ZipFile(seed / 'payload.zip') as z:
            self.assertFalse(any('appium' in p or p.endswith('.cjs') for p in z.namelist()))
            self.assertIn('session.ps1', z.namelist())
            self.assertIn(z.read('account-password'), (seed / 'Autounattend.xml').read_bytes())
            self.assertIn(b'$withAppium = [bool]0', z.read('bootstrap.ps1'))
            self.assertIn(b'if (0)', z.read('verify.ps1'))
            self.assertIn(b'session-ready.txt', z.read('session.ps1'))

    def test_macos_bootstrap_mode_must_match_profile_and_native_needs_no_guest_node(self):
        for enabled in (True, False):
            with self.subTest(appium=enabled):
                config = dict(self.config(), os='macos')
                if not enabled:
                    config.pop('appium')
                files = guest_seed.payload(config)
                self.assertEqual('appium-runtime.zip' in files, enabled)
                self.assertEqual('appium.plist' in files, enabled)
                self.assertEqual('native-desktop' in files, not enabled)
                firstboot = files['macos-firstboot.sh']
                self.assertNotIn(b'appium/node', firstboot)
                self.assertLess(firstboot.index(b'dscl . -authonly'), firstboot.index(b'mv -f "$temporary" /etc/kcpassword'))
                self.assertLess(firstboot.index(b'oneTimeAutoLogin -bool false'),
                                firstboot.index(b'autoLoginUser -string'))
                self.assertIn(b'autoLoginUserScreenLocked -bool false', firstboot)
                self.assertIn(b'rm -f account-password login-data', firstboot)
                remote = vm.acceptance(config, self.root)[-1]
                self.assertTrue(remote.endswith('verify-macos.sh ' + str(int(enabled))))
                self.assertEqual('native-desktop' in remote, not enabled)

    def test_guest_reports_do_not_infer_appium_from_custom_or_native_acceptance(self):
        from guest_reuse import acceptance_summary
        config = self.config()
        self.assertEqual(acceptance_summary(config), {'guestReady': True, 'appiumReady': True})
        self.assertIsNone(acceptance_summary(dict(config, acceptance=['probe']))['appiumReady'])
        config.pop('appium')
        self.assertEqual(acceptance_summary(config), {'guestReady': True, 'appiumReady': None})

    @unittest.skipUnless(os.name == 'nt', 'Windows desktop probe')
    def test_windows_acceptance_rejects_stale_or_signed_out_sessions(self):
        config = dict(self.config(), os='windows', graphical=True)
        config.pop('appium')
        verify = guest_seed.payload(config)['verify.ps1'].decode()
        script = self.root / 'session-probe.ps1'
        script.write_text(r"""
$env:COMPUTERNAME = 'guest'
$account = 'guest\developer'
$now = [datetime]::UtcNow
$sessionId = 2
function Test-Path { return $true }
function Get-CimInstance { return @{LastBootUpTime=$now;UserName=$account} }
function Get-Content { return (@{session=2;boot=[string]$now.ToFileTimeUtc()} | ConvertTo-Json) }
function Get-Process { return [pscustomobject]@{SessionId=$sessionId;UserName='guest\developer'} }
function Verify-Session {
""" + verify + r"""
}
Verify-Session
$account = $null
try { Verify-Session; exit 2 } catch { if ($_ -notmatch 'Expected console') { throw } }
$account = 'guest\developer'
$sessionId = 3
try { Verify-Session; exit 3 } catch { if ($_ -notmatch 'Expected console') { throw } }
""")
        subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(script)],
                       check=True, capture_output=True, timeout=20)

    def test_listener_scan_racing_child_exit_cannot_report_ready(self):
        for exit_code in (0, 1):
            with self.subTest(exit_code=exit_code):
                child = Mock(pid=123)
                child.poll.return_value = exit_code
                with patch.object(vm, 'owns_listeners', side_effect=PermissionError('exiting process')):
                    self.assertFalse(vm.child_owns_listeners(child, {2230}))

    def test_packaged_macos_device_configs_remain_eligible_without_resource_overrides(self):
        adapter = self.root / 'hardware.qemu'
        for profile in ('macos-adapter.json', 'macos-reims-whpx.json'):
            config = guest_config.load(SCRIPTS.parent / 'profiles' / profile)
            self.assertEqual(vm.machine.runtime(config)['accelerator'], 'whpx')
            config['hardware_args'][1] = str(adapter)
            adapter.write_text('[device]\n  driver = "example"\n')
            self.assertEqual(vm.machine.runtime(config, require_files=True)['accelerator'], 'whpx')
            adapter.write_text('[machine]\n  accel = "tcg"\n')
            with self.assertRaisesRegex(ValueError, 'accelerator'):
                vm.machine.runtime(config, require_files=True)

    def test_inconclusive_listener_timeout_cannot_authorize_acceptance(self):
        with patch.object(vm, 'owns_listeners', side_effect=subprocess.TimeoutExpired('probe', 5)):
            self.assertFalse(vm.child_owns_listeners(Mock(pid=123), {2230}))

    def test_live_child_listener_inspection_failure_is_not_hidden(self):
        child = Mock(pid=123)
        child.poll.return_value = None
        with patch.object(vm, 'owns_listeners', side_effect=PermissionError('live process')):
            with self.assertRaises(PermissionError):
                vm.child_owns_listeners(child, {2230})

    def test_appium_tunnel_is_authenticated_loopback_only(self):
        spec = importlib.util.spec_from_file_location('connect_appium', SCRIPTS / 'connect-appium.py')
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        config = self.config()
        home = Path(config['state_dir'])
        home.mkdir()
        (home / 'known_hosts').touch()
        child = Mock()
        child.poll.return_value = None
        def started(command, **kwargs):
            kwargs['stderr'].write(b'Local forwarding listening on localhost\nEntering interactive session.')
            kwargs['stderr'].flush()
            return child
        def wait(timeout=None):
            self.assertTrue((home / 'test-environment.lock').is_dir())
            child.poll.return_value = 0
            return 0
        child.wait.side_effect = wait
        with patch('guest_reuse.ready_record'), patch('subprocess.Popen', side_effect=started) as ssh:
            self.assertEqual(module.main([str(self.profile)]), 0)
        self.assertFalse((home / 'test-environment.lock').exists())
        args = ssh.call_args.args[0]
        self.assertEqual(args[args.index('-L') + 1], '127.0.0.1:24730:127.0.0.1:4723')
        self.assertIn('ExitOnForwardFailure=yes', args)
        self.assertIn('StrictHostKeyChecking=yes', args)
        self.assertIn(vm.known_hosts_option(home / 'known_hosts'), args)
        self.assertEqual(args[-1], 'developer@127.0.0.1')

    def test_acceptance_polls_cloud_init_without_orphan_waiters(self):
        command = vm.acceptance(self.config(), self.root)
        self.assertNotIn('--wait', command[-1])
        self.assertIn('status --format=json', command[-1])
        self.assertIn('StrictHostKeyChecking=accept-new', command)
        self.assertIn(vm.known_hosts_option(self.root / 'known_hosts'), command)

    def test_openssh_parses_one_pin_path_with_spaces_and_hash(self):
        import shutil
        if not shutil.which('ssh'):
            self.skipTest('OpenSSH configuration parser unavailable')
        home = self.root / 'test  #guest'
        pin = str(home / 'known_hosts')
        result = subprocess.run(['ssh', '-G', '-F', 'none', '-o', vm.known_hosts_option(pin), '127.0.0.1'],
                                capture_output=True, text=True, check=True)
        self.assertIn('userknownhostsfile ' + pin, result.stdout.splitlines())

    def test_unknown_configuration_rejected(self):
        with self.assertRaisesRegex(ValueError, 'Unknown'):
            self.config(typo=True)

    def test_profiles_cannot_replace_the_launcher_or_monitor(self):
        for field in ('hardware_args', 'qemu_args', 'install_args'):
            for option in ('-daemonize', '--qmp', '-qmp-pretty', '-mon', '-monitor'):
                with self.subTest(field=field, option=option), self.assertRaisesRegex(ValueError, 'monitor'):
                    vm.arguments(self.config(**{field: [option]}), self.root, False)
        self.assertEqual(self.config(acceptance=['probe', '--monitor'])['acceptance'], ['probe', '--monitor'])

    def test_an_existing_directory_is_never_reused_for_a_private_control_socket(self):
        directory = self.root / 'foreign'
        directory.mkdir()
        with self.assertRaises(FileExistsError):
            vm.private_home(directory, exclusive=True)
        self.assertEqual(list(directory.iterdir()), [])

    def test_overlapping_appium_ssh_port_rejected(self):
        with self.assertRaisesRegex(ValueError, 'collide'):
            self.config(appium={**self.data['appium'], 'host_port': 2230})

    def test_checksum_failure_precedes_disk_creation(self):
        config = self.config(media_sha256='0' * 64)
        home = self.root / 'state'
        home.mkdir()
        with patch.object(vm.subprocess, 'run') as run:
            with self.assertRaisesRegex(ValueError, 'checksum'):
                vm.initialize(config, home)
            run.assert_not_called()
        self.assertFalse((home / 'disk.qcow2').exists())

    def test_ubuntu_seed_iso_contains_cloud_init_and_appium(self):
        config = self.config()
        seed = self.root / 'seed'
        guest_seed.prepare_seed(config, seed)
        import pycdlib
        iso = pycdlib.PyCdlib()
        iso.open(str(self.root / 'seed.iso'))
        self.addCleanup(iso.close)
        data = io.BytesIO()
        iso.get_file_from_iso_fp(data, joliet_path='/user-data')
        cloud = json.loads(data.getvalue().decode().split('\n', 1)[1])
        self.assertFalse(cloud['ssh_pwauth'])
        self.assertEqual(cloud['runcmd'], [['bash', '/opt/qemu-guests/seed-bootstrap.sh']])
        self.assertTrue(any(f['path'].endswith('/seed-bootstrap.sh') for f in cloud['write_files']))
        self.assertFalse(any(f['path'].endswith('/appium-runtime.zip') for f in cloud['write_files']))
        self.assertTrue(all(f['permissions'] == '0600' for f in cloud['write_files']))

    def test_windows_seed_contains_unattended_setup_and_bootstrap(self):
        config = self.config()
        config['installer_iso'] = config.pop('base_image')
        config['os'] = 'windows'
        config['graphical'] = True
        config['qmp_port'] = 2241
        seed = self.root / 'seed'
        guest_seed.prepare_seed(config, seed)
        root = ET.parse(seed / 'Autounattend.xml').getroot()
        self.assertEqual(root.tag, '{urn:schemas-microsoft-com:unattend}unattend')
        with zipfile.ZipFile(seed / 'payload.zip') as archive:
            bootstrap = archive.read('bootstrap.ps1').decode()
            self.assertIn('Register-ScheduledTask', bootstrap)
            self.assertIn('Set-NetFirewallRule -Name OpenSSH-Server-In-TCP -Enabled True -Profile Any', bootstrap)
            self.assertIn('-LogonType Interactive', bootstrap)
            self.assertIn('appium-runtime.zip', archive.namelist())
            self.assertNotIn('backend-key', archive.namelist())
            self.assertNotIn('docker.exe', archive.namelist())
        command = vm.arguments(config, self.root, True)
        self.assertIn('order=c,once=d', command)
        self.assertTrue(any('index=2' in arg and 'base' in arg for arg in command))
        self.assertTrue(any('index=3' in arg and 'seed.iso' in arg for arg in command))

    def test_custom_guest_requires_explicit_unattended_adapter(self):
        with self.assertRaisesRegex(ValueError, 'no universal installer'):
            self.config(os='custom', graphical=False)

    def test_windows_server_manager_policy_is_set_before_first_logon(self):
        config = {**self.config(), 'os': 'windows'}
        seed = self.root / 'seed'
        guest_seed.prepare_seed(config, seed)

        root = ET.parse(seed / 'Autounattend.xml')
        namespace = {'u': 'urn:schemas-microsoft-com:unattend'}
        path = root.findtext(
            "./u:settings[@pass='specialize']/u:component[@name='Microsoft-Windows-Deployment']"
            "/u:RunSynchronous/u:RunSynchronousCommand/u:Path", namespaces=namespace)
        self.assertIsNotNone(path)
        self.assertLessEqual(len(path), 259)
        self.assertIn("ProductType -ea Stop)-ne'WinNT'", path)
        self.assertIn('/v DoNotOpenAtLogon /t REG_DWORD /d 1 /f', path)

    @unittest.skipUnless(os.name == 'nt', 'PowerShell syntax validation is Windows-specific')
    def test_windows_bootstrap_and_acceptance_scripts_parse(self):
        files = guest_seed.payload({**self.config(), 'os': 'windows'})
        parser = self.root / 'parse.ps1'
        parser.write_text('$tokens=$null; $errors=$null; '
                          '[System.Management.Automation.Language.Parser]::ParseFile($args[0], [ref]$tokens, [ref]$errors) | Out-Null; '
                          'if ($errors.Count) { $errors | Out-String | Write-Error; exit 1 }')
        for name in ('bootstrap.ps1', 'verify.ps1', 'session.ps1', 'appium.ps1'):
            with self.subTest(script=name):
                script = self.root / name
                script.write_bytes(files[name])
                result = subprocess.run(['powershell.exe', '-NoProfile', '-File', str(parser), str(script)],
                                        capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_resume_keeps_windows_disk_boot_priority(self):
        config = self.config()
        config['installer_iso'] = config.pop('base_image')
        config['os'] = 'windows'
        command = vm.arguments(config, self.root, True, first_boot=False)
        self.assertIn('order=c', command)
        self.assertNotIn('order=c,once=d', command)

    def test_interrupted_disk_is_preserved(self):
        config = self.config()
        home = self.root / 'state'
        home.mkdir()
        (home / 'disk.qcow2').write_bytes(b'preserve')
        with self.assertRaisesRegex(ValueError, 'already exists'):
            vm.initialize(config, home)
        self.assertEqual((home / 'disk.qcow2').read_bytes(), b'preserve')

    def test_installer_cold_boot_budget_never_retries_crashes(self):
        for exit_code, launches in [(0, 3), (1, 1)]:
            with self.subTest(exit_code=exit_code):
                config = {**self.config(), 'os': 'windows', 'install_reboots': 2}
                home = self.root / f'cold-{exit_code}'
                home.mkdir()
                (home / 'disk.qcow2').write_bytes(b'retain-disk')
                (home / 'installation.json').write_text(json.dumps({'os': 'windows', 'media_sha256': config['media_sha256']}))

                class Child:
                    pid = 12345
                    returncode = exit_code
                    def __init__(self): self.stdin = io.BytesIO()
                    def poll(self): return self.returncode
                    def wait(self, timeout): return self.returncode

                with patch.object(vm.guest_process, 'spawn', side_effect=lambda *a, **kw: Child()) as launch, \
                     patch.object(vm, 'identity', return_value='fixture-identity'):
                    with self.assertRaisesRegex(RuntimeError, 'exited'):
                        vm.launch(config, home, False)
                self.assertEqual(launch.call_count, launches)
                for call in launch.call_args_list:
                    self.assertIn('-no-reboot', call.args[0])
                    self.assertNotIn('order=c,once=d', call.args[0])
                self.assertEqual((home / 'disk.qcow2').read_bytes(), b'retain-disk')
                self.assertFalse((home / 'running.json').exists())

    def test_second_session_cannot_remove_existing_session_lock(self):
        config = self.config()
        home = self.root / 'state'
        lease = home / 'session.lock'
        lease.mkdir(parents=True)
        (lease / 'owner.json').write_text('preserve')
        with self.assertRaises(FileExistsError):
            vm.launch(config, home, False)
        self.assertEqual((lease / 'owner.json').read_text(), 'preserve')

    def test_clean_installer_exit_after_listener_snapshot_uses_the_cold_boot_budget(self):
        config = {**self.config(), 'os': 'windows', 'install_reboots': 1}
        home = self.root / 'late-exit'
        home.mkdir()
        (home / 'disk.qcow2').touch()
        (home / 'installation.json').write_text(json.dumps({'os': 'windows', 'media_sha256': config['media_sha256']}))
        first, second = (Mock(pid=pid, returncode=None) for pid in (12345, 12346))
        first.poll.side_effect = lambda: first.returncode
        second.poll.return_value = None
        native = vm.identity(os.getpid())

        def identify(pid):
            return None if pid == first.pid and first.returncode is not None else native

        def listener(pid, ports):
            if pid == first.pid:
                first.returncode = 0
            return True

        with patch.object(vm.guest_process, 'spawn', side_effect=[first, second]) as spawn, \
                patch.object(vm, 'identity', side_effect=identify), patch.object(vm.machine, 'identity', side_effect=identify), \
                patch.object(vm.machine, 'running', return_value=True), patch.object(vm, 'terminate') as force, \
                patch.object(vm, 'owns_listeners', side_effect=listener), \
                patch.object(vm, 'acceptance_passed', return_value=True) as accepted:
            vm.launch(config, home, False)
        self.assertEqual(spawn.call_count, 2)
        accepted.assert_called_once()
        force.assert_not_called()
        self.assertEqual(vm.read_record(home)['pid'], second.pid)
        self.assertEqual(vm.read_record(home)['phase'], 'ready')

    def test_failed_second_pid_publication_rolls_back_the_new_child_only(self):
        config = {**self.config(), 'os': 'windows', 'install_reboots': 1}
        home = self.root / 'publication'
        home.mkdir()
        (home / 'disk.qcow2').touch()
        (home / 'installation.json').write_text(json.dumps({'os': 'windows', 'media_sha256': config['media_sha256']}))
        first = Mock(pid=12345, returncode=0)
        first.poll.return_value = 0
        second = Mock(pid=12346, returncode=None)
        second.poll.return_value = None
        publish = vm.write_record

        def fail_second(path, record):
            if record.get('pid') == second.pid:
                raise PermissionError('cannot publish new PID')
            publish(path, record)

        with patch.object(vm.guest_process, 'spawn', side_effect=[first, second]), \
                patch.object(vm, 'identity', return_value=vm.identity(os.getpid())), \
                patch.object(vm, 'write_record', side_effect=fail_second), \
                self.assertRaisesRegex(PermissionError, 'cannot publish'):
            vm.launch(config, home, False)
        first.kill.assert_not_called()
        second.kill.assert_called_once()
        second.wait.assert_called_once()
        self.assertFalse((home / 'running.json').exists())
        self.assertFalse((home / 'session.lock').exists())

    def test_late_stop_prevents_an_installer_cold_boot(self):
        config = {**self.config(), 'os': 'windows', 'install_reboots': 1}
        home = self.root / 'pending-stop'
        home.mkdir()
        (home / 'disk.qcow2').touch()
        (home / 'installation.json').write_text(json.dumps({'os': 'windows', 'media_sha256': config['media_sha256']}))

        def exit_with_stop():
            record = vm.read_record(home)
            vm.write_record(home / 'running.json', {**record, 'phase': 'stopping'})
            return 0

        child = Mock(returncode=0, pid=12345)
        child.poll.side_effect = exit_with_stop
        with patch.object(vm.guest_process, 'spawn', return_value=child) as start, \
                patch.object(vm, 'identity', return_value=vm.identity(os.getpid())), \
                patch.object(vm.guest_lease, 'retired_process', return_value=True), \
                self.assertRaisesRegex(RuntimeError, 'stopped'):
            vm.launch(config, home, False)
        start.assert_called_once()
        self.assertFalse((home / 'running.json').exists())

    def test_paused_machine_is_not_published_ready_and_can_be_stopped(self):
        config = self.config(graphical=True, qmp_port=23411)
        home = self.root / 'paused'
        home.mkdir()
        (home / 'disk.qcow2').write_bytes(b'preserve')
        (home / 'installation.json').write_text(json.dumps({'os': config['os'], 'media_sha256': config['media_sha256']}))
        child = Mock(pid=12345, returncode=None)
        child.poll.side_effect = lambda: child.returncode

        def stop_while_paused(_):
            record = vm.read_record(home)
            self.assertEqual(vm.state({'state_dir': str(home)}), ('paused', record))
            vm.write_record(home / 'running.json', {**record, 'phase': 'stopping'})
            child.returncode = 0

        with patch.object(vm.guest_process, 'spawn', return_value=child), \
                patch.object(vm, 'identity', return_value=vm.identity(os.getpid())), \
                patch.object(vm.guest_lease, 'retired_process', side_effect=lambda _: child.returncode is not None), \
                patch.object(vm.machine, 'running', return_value=False), \
                patch.object(vm.time, 'sleep', side_effect=stop_while_paused), \
                patch.object(vm, 'acceptance', side_effect=AssertionError('Paused guest was accepted')), \
                self.assertRaisesRegex(RuntimeError, 'stopped'):
            vm.launch(config, home, False)
        self.assertFalse((home / 'installed.json').exists())
        self.assertFalse((home / 'session.lock').exists())

    @staticmethod
    def unlock_bases(home):
        for base in (home / 'bases').glob('*/base.qcow2'):
            base.chmod(0o600)

    def native_fixture(self, index, interrupt=None):
        accelerator = os.environ.get('QEMU_TEST_ACCEL')
        if not accelerator:
            self.skipTest('Native QEMU smoke test requires explicit QEMU_TEST_ACCEL opt-in')
        import shutil
        qemu = shutil.which('qemu-system-x86_64')
        image = shutil.which('qemu-img')
        if not qemu or not image:
            self.skipTest('Native QEMU smoke test requires qemu-system-x86_64 and qemu-img')
        display = {}
        if index == 0 and not interrupt:
            with socket.socket() as screen:
                screen.bind(('127.0.0.1', 0))
                display = dict(graphical=True, qmp_port=screen.getsockname()[1])
        config = self.config(name=f'work{index}', state_dir=f'state{index}', qemu=qemu, **display,
                             acceptance=[sys.executable, '-c', 'raise SystemExit(0)'],
                             qemu_args=['-accel', accelerator, '-boot', 'order=c'],
                             cpus=1, memory=512, timeout=25, ssh_port=32230 + index)
        home = Path(config['state_dir'])
        home.mkdir()
        subprocess.run([image, 'create', '-f', 'qcow2', str(home / 'disk.qcow2'), '64M'],
                       check=True, stdout=subprocess.DEVNULL)
        (home / 'installation.json').write_text(json.dumps({'os': config['os'], 'media_sha256': config['media_sha256']}))
        (home / 'installed.json').write_text(json.dumps({'os': config['os']}))
        profile = self.root / f'work{index}.json'
        if index == 0 and not interrupt:
            vm.register(config, home)
            # Exercise the first cold run through the actual launcher.
            vm.write_record(home / vm.guest_layers.BOOTSTRAP,
                            {'disk': vm.guest_layers.fingerprint(home / 'disk.qcow2')[:2]})
            self.addCleanup(self.unlock_bases, home)
        profile.write_text(json.dumps(config))
        command = [sys.executable, '-B', str(SCRIPTS / 'guest-vm.py'), 'run', str(profile)]
        if interrupt:
            # Exit with no finally block just before acceptance or immediately after committing it.
            code = """
import importlib.util, os, sys
sys.path.insert(0, sys.argv[1])
spec = importlib.util.spec_from_file_location('vm', sys.argv[1] + '/guest-vm.py')
vm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vm)
if sys.argv[3] == 'before':
    vm.acceptance_passed = lambda *_: os._exit(42)
else:
    vm.guest_session.release_launcher = lambda *_: os._exit(42)
vm.main(['run', sys.argv[2]])
"""
            command = [sys.executable, '-B', '-c', code, str(SCRIPTS), str(profile), interrupt]
        env = {**os.environ, 'HOME': str(self.root), 'USERPROFILE': str(self.root)}
        if len(os.fsencode(home / '.qmp' / ('a' * 32) / 's')) >= 108:
            self.skipTest('Choose a shorter private temporary directory for native QMP')
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
        self.addCleanup(self.cleanup_session, process, home)
        return process, home, profile, config

    def test_independent_native_interrupted_before_or_after_ready(self):
        from guest_reuse import reserve_guest
        from test_environment_owner import TestEnvironmentOwner
        for index, point in enumerate(('before', 'after')):
            with self.subTest(point=point):
                process, home, profile, config = self.native_fixture(index, point)
                output, _ = process.communicate(timeout=40)
                self.assertEqual(process.returncode, 42, output)
                record = vm.read_record(home)
                self.assertTrue(vm.alive(record))
                self.assertEqual(vm.guest_lease.owner_status(home / 'session.lock'), 'owner-exited')
                (home / 'known_hosts').touch()
                with TestEnvironmentOwner() as borrower:
                    if point == 'before':
                        self.assertEqual(vm.state(config)[0], 'recovery-required')
                        with self.assertRaisesRegex(RuntimeError, 'ready'):
                            reserve_guest(borrower, config)
                    else:
                        self.assertEqual(reserve_guest(borrower, config), record)
                vm.main(['stop', str(profile), '--force'])
                self.assertFalse(vm.alive(record))
                self.assertFalse((home / 'session.lock').exists())
                self.assertEqual(vm.state(config), ('stopped', None))

    def test_independent_native_guests_outlive_launch_and_stop_separately(self):
        from guest_qmp import control
        cli = [sys.executable, '-B', str(SCRIPTS / 'guest-vm.py')]
        sessions = [self.native_fixture(i) for i in range(2)]
        for process, home, profile, config in sessions:
            output, _ = process.communicate(timeout=40)
            self.assertEqual(process.returncode, 0, (output, (home / 'qemu.log').read_bytes()[-1200:]))
            self.assertFalse((home / 'session.lock').exists())
            record = vm.read_record(home)
            self.assertTrue(vm.alive(record))
            status = json.loads(subprocess.check_output([*cli, 'status', str(profile)], timeout=15))
            self.assertEqual((status['phase'], status['pid'], status['launcher_owner']),
                             ('ready', record['pid'], 'absent'))
            self.assertEqual(status['launch'], record['launch'])
            self.assertEqual(status['runtime']['accelerator'], os.environ['QEMU_TEST_ACCEL'])
            layered = config['name'] == 'work0'
            self.assertEqual(status['disk_layer'], 'managed' if layered else 'unrecorded')
            # Inspect what this QEMU process actually mounted, independently of
            # the launch arguments and the on-disk receipt used by status.
            with control(home, record) as qmp:
                disks = [item['inserted'] for item in qmp.execute('query-block') if 'inserted' in item]
            self.assertEqual(len(disks), 1)
            disk = disks[0]
            self.assertFalse(disk['ro'])
            self.assertEqual(disk['drv'], 'qcow2')
            self.assertEqual(Path(disk['image']['filename']), home / 'disk.qcow2')
            self.assertEqual(disk['backing_file_depth'], int(layered))
            if layered:
                receipt = json.loads((home / vm.guest_layers.LAYER).read_text(encoding='utf-8'))
                base = disk['image']['backing-image']
                self.assertEqual(Path(base['filename']), Path(receipt['base']))
                self.assertEqual(base['format'], 'qcow2')
                self.assertNotIn('backing-image', base)
            else:
                self.assertNotIn('backing-image', disk['image'])
            self.assertNotEqual(process.pid, record['pid'])
            self.assertEqual(vm.state(config), ('ready', record))
        _, home, profile, config = sessions[0]
        record = vm.read_record(home)
        before = (home / 'running.json').read_bytes()
        for command, phase in [('stop', 'paused'), ('cont', 'ready')]:
            with control(home, record) as client:
                client.execute(command)
            self.assertEqual(vm.state(config), (phase, record))
            self.assertEqual((home / 'running.json').read_bytes(), before)
        duplicate = subprocess.run([*cli, 'run', str(profile)], capture_output=True, timeout=15)
        self.assertNotEqual(duplicate.returncode, 0)
        self.assertEqual(vm.read_record(home), record)
        # A blank disk has no guest OS to handle ACPI. A pending shutdown must block admission.
        with closing(guest_qmp.Qmp(config['qmp_port'])):
            self.assertEqual(vm.state(config), ('ready', record))
            subprocess.run([*cli, 'stop', str(profile), '--if-launch', record['launch']], check=True, timeout=20)
        if vm.alive(record):
            self.assertEqual(vm.state(config)[0], 'stopping')
            subprocess.run([*cli, 'stop', str(profile), '--force'], check=True, timeout=25)
        self.assertFalse(vm.alive(record))
        if (home / 'running.json').exists():
            subprocess.run([*cli, 'stop', str(profile)], check=True, timeout=15)
        self.assertFalse((home / 'running.json').exists())
        self.assertFalse(vm.endpoint(home, record['launch']).exists())
        _, home, profile, config = sessions[1]
        self.assertEqual(vm.state(config)[0], 'ready')
        # Kill just this fixture QEMU. Status stays read-only until an authorized action.
        record = vm.read_record(home)
        vm.terminate(record)
        self.assertFalse(vm.alive(record))
        self.assertEqual(vm.state(config), ('stopped', None))
        self.assertEqual(vm.read_record(home), record)
        subprocess.run([*cli, 'stop', str(profile)], check=True, timeout=20)
        self.assertFalse((home / 'session.lock').exists())
        self.assertFalse((home / 'running.json').exists())
        self.assertTrue((home / 'disk.qcow2').is_file())

    @staticmethod
    def cleanup_session(process, home):
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        record = vm.read_record(home)
        if record and vm.alive(record):
            vm.terminate(record)
        if process.stdout:
            process.stdout.close()


if __name__ == '__main__':
    unittest.main()
