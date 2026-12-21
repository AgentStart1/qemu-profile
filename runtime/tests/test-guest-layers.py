"""Exercise real QCOW2 backing files and transitions on tiny disposable disks."""
from contextlib import redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import guest_layers as layers
import guest_lease as lease
import guest_registry as registry
import guest_clone
from guest_hardware import check_layout
from guest_reuse import installation_record
from process_identity import write_record

spec = importlib.util.spec_from_file_location('vm', SCRIPTS / 'guest-vm.py')
vm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vm)


class DiskAdmissionTests(unittest.TestCase):
    def test_missing_receipt_does_not_admit_an_overlay_as_a_legacy_disk(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            disk = home / layers.DISK
            disk.write_bytes(b'QFI\xfb' + b'\0' * 11 + b'\x01')
            with self.assertRaisesRegex(ValueError, 'Unregistered'):
                layers.check_disk({}, home)
            disk.write_bytes(b'QFI\xfb' + b'\0' * 12)
            self.assertIsNone(layers.check_disk({}, home))

    def test_clones_require_independent_writable_hardware(self):
        drive = ['-drive', 'if=ide,file={disk},format=qcow2']
        check_layout({'hardware_args': drive + ['-drive', 'file={state}/vars.fd,if=pflash']})
        for other in (['-drive', 'file=shared.fd,if=pflash'], ['-hda', 'extra'], ['-snapshot']):
            with self.subTest(other=other), self.assertRaises(ValueError):
                check_layout({'hardware_args': drive + other})
        for option in ('snapshot=on', 'readonly=on', 'read-only=on', 'auto-read-only=on', 'format=raw', 'file=other.qcow2'):
            with self.subTest(option=option), self.assertRaises(ValueError):
                check_layout({'hardware_args': ['--drive', drive[1] + ',' + option]})

    def test_managed_backend_must_be_attached_and_cannot_be_redirected(self):
        drive = ['-drive', 'id=work,if=none,file={disk},format=qcow2']
        attached = [*drive, '-device', 'ide-hd,drive=work']
        check_layout({'hardware_args': attached})
        for args in (drive, [*drive, '-device', 'ide-hd,drive=another'],
                     [*attached, '-drive', 'file=other.qcow2,snapshot=on,if=ide'],
                     [*attached, '-set', 'drive.work.file=other.qcow2'],
                     [*attached, '--set', 'drive.work.snapshot=on']):
            with self.subTest(args=args), self.assertRaises(ValueError):
                check_layout({'hardware_args': args})

    def test_install_and_interrupted_install_use_the_same_disk_rules_before_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            config = vm.load(SCRIPTS.parent / 'profiles' / 'ubuntu.json')
            home = root / 'new'
            config.update(state_dir=str(home), hardware_args=['-drive', 'file=other.qcow2,format=qcow2'])
            with self.assertRaisesRegex(ValueError, 'drive|disk'):
                vm.launch(config, home, True)
            self.assertFalse(home.exists())
            home.mkdir()
            (home / layers.BOOTSTRAP).touch()
            with self.assertRaisesRegex(ValueError, 'drive|disk'):
                vm.arguments(config, home, True, launch='a' * 32)

    def test_supplied_macos_bootloader_and_system_disk_are_distinct(self):
        config = vm.load(SCRIPTS.parent / 'profiles' / 'macos-kvm.json')
        check_layout(config)


@unittest.skipUnless(shutil.which('qemu-img'), 'Install qemu-img to exercise real backing files')
class LayerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.addCleanup(self.unlock)
        env = patch.dict(os.environ, QEMU_GUESTS_REGISTRY_DIR=str(self.root / 'registry'), QEMU_GUEST_SCOPE='')
        env.start()
        self.addCleanup(env.stop)
        self.home = self.root / 'source'
        self.home.mkdir()
        key = self.root / 'key'
        key.touch()
        (self.root / 'key.pub').write_text('ssh-ed25519 AAAA test')
        self.profile = self.root / 'profile.json'
        self.profile.write_text(json.dumps(dict(name='source', os='ubuntu', state_dir=str(self.home),
                                                base_image='unused', media_sha256='a' * 64, disk_size='8M',
                                                access_key=str(key), ssh_port=38415)))
        self.config = vm.load(self.profile)
        for module in (layers, guest_clone):
            endpoint = patch.object(module, 'check_endpoints')
            endpoint.start()
            self.addCleanup(endpoint.stop)
        registry.register(self.config, self.home)
        self.disk = self.home / layers.DISK

    def unlock(self):
        for base in self.root.rglob('base.qcow2'):
            base.chmod(0o600)

    def command(self, *args):
        return subprocess.run(args, check=True, capture_output=True, timeout=30).stdout


class FirstBootTests(LayerTests):
    def setUp(self):
        super().setUp()
        self.command('qemu-img', 'create', '-q', '-f', 'qcow2', self.disk, '8M')
        write_record(self.home / 'installation.json', installation_record(self.config))
        write_record(self.home / 'installed.json', {'os': 'ubuntu'})
        self.marker = self.home / layers.BOOTSTRAP
        write_record(self.marker, {'disk': layers.fingerprint(self.disk)[:2]})

    def cold_boot(self, config=None):
        with lease.guard(self.home / lease.SESSION):
            layers.finish_install(config or self.config, self.home)
            return layers.check_disk(config or self.config, self.home)

    def test_legacy_disk_stays_unchanged_without_an_install_marker(self):
        self.marker.unlink()
        before = layers.fingerprint(self.disk)
        self.assertIsNone(self.cold_boot())
        self.assertEqual(layers.fingerprint(self.disk), before)
        self.assertFalse((self.home / 'bases').exists())

    def test_first_cold_boot_after_acceptance_seals_the_original_only_once(self):
        original = layers.fingerprint(self.disk)
        (self.home / 'installed.json').unlink()
        self.assertIsNone(self.cold_boot())
        self.assertTrue(self.marker.is_file())
        write_record(self.home / 'installed.json', {'os': 'ubuntu'})
        record = self.cold_boot()
        self.assertEqual(record['mode'], 'private')
        self.assertEqual(record['fingerprint'], original)
        self.assertEqual(record['sha256'], layers.digest(Path(record['base'])))
        self.assertFalse(self.marker.exists())
        base = Path(record['base'])
        self.assertEqual(base.parent.parent, self.home / 'bases')
        self.assertFalse(base.stat().st_mode & 0o222)
        self.assertFalse(base.samefile(self.disk))
        self.assertEqual(self.cold_boot(), record)

    def test_new_disk_cannot_replace_the_accepted_installation(self):
        self.disk.rename(self.home / 'original.qcow2')
        self.command('qemu-img', 'create', '-q', '-f', 'qcow2', self.disk, '8M')
        with self.assertRaisesRegex(ValueError, 'Installed disk changed'):
            self.cold_boot()
        self.assertFalse((self.home / 'bases').exists())

    def test_busy_guest_cannot_seal_an_installation(self):
        original = layers.fingerprint(self.disk)
        for name in (lease.SESSION, lease.TEST, lease.STOP):
            with self.subTest(name=name), lease.guard(self.home / name), self.assertRaises(FileExistsError):
                self.cold_boot()
        with patch.object(layers, 'check_endpoints', side_effect=RuntimeError('busy')), self.assertRaises(RuntimeError):
            self.cold_boot()
        self.assertFalse((self.home / 'bases').exists())
        self.assertEqual(original, layers.fingerprint(self.disk))

    def test_state_config_is_checked_before_sealing(self):
        config = dict(self.config, hardware_args=['-readconfig', '{state}/hardware.qemu',
                                                '-drive', 'file={disk},format=qcow2'])
        (self.home / 'hardware.qemu').write_text('[drive "firmware"]\n  readonly = "on"\n')
        with self.assertRaisesRegex(ValueError, 'layered guest drives'):
            self.cold_boot(config)
        self.assertFalse((self.home / 'bases').exists())

    def test_first_boot_retries_an_interrupted_overlay_in_a_fresh_directory(self):
        partial = []

        def interrupted(config, base, candidate):
            partial.append(candidate)
            candidate.write_bytes(b'partial')
            raise InterruptedError()

        with patch.object(layers, 'overlay', side_effect=interrupted), self.assertRaises(InterruptedError):
            self.cold_boot()
        partial[0].parent.mkdir(exist_ok=True)
        partial[0].write_bytes(b'retained')
        self.assertEqual(self.cold_boot()['mode'], 'private')
        self.assertEqual(partial[0].read_bytes(), b'retained')
        self.assertFalse((self.home / layers.PENDING).exists())

    def test_retry_requires_the_original_install_marker(self):
        with patch.object(layers.os, 'link', side_effect=InterruptedError()), self.assertRaises(InterruptedError):
            self.cold_boot()
        original = self.marker.read_bytes()
        self.marker.unlink()
        with self.assertRaisesRegex(RuntimeError, 'Incomplete disk initialization'):
            self.cold_boot()
        write_record(self.marker, {'disk': [0, 0]})
        with self.assertRaisesRegex(ValueError, 'journal'):
            self.cold_boot()
        self.marker.write_bytes(original)
        self.assertEqual(self.cold_boot()['mode'], 'private')

    def test_corrupt_journal_is_rejected_before_link_or_overlay_replacement(self):
        with patch.object(layers.os, 'link', side_effect=InterruptedError()), self.assertRaises(InterruptedError):
            self.cold_boot()
        journal = self.home / layers.PENDING
        valid = json.loads(journal.read_text())
        base = Path(valid['base'])
        for key, value in (('sha256', '0' * 64), ('virtual_size', 1), ('base', None), ('fingerprint', None)):
            with self.subTest(key=key):
                damaged = valid.copy()
                if value is None:
                    del damaged[key]
                else:
                    damaged[key] = value
                write_record(journal, damaged)
                with self.assertRaises(ValueError):
                    self.cold_boot()
                self.assertEqual(layers.fingerprint(self.disk), valid['fingerprint'])
                self.assertFalse(base.exists())
                self.assertFalse((self.home / layers.LAYER).exists())
                self.assertEqual(json.loads(journal.read_text()), damaged)

    @unittest.skipUnless(shutil.which('qemu-io'), 'Need qemu-io to update allocated guest sectors')
    def test_retry_rehashes_the_linked_image_even_with_matching_metadata(self):
        self.command('qemu-io', '-f', 'qcow2', '-c', 'write -P 0x41 0 4096', self.disk)
        with patch.object(layers, 'overlay', side_effect=InterruptedError()), self.assertRaises(InterruptedError):
            self.cold_boot()
        before = layers.fingerprint(self.disk)
        self.command('qemu-io', '-f', 'qcow2', '-c', 'write -P 0x42 0 4096', self.disk)
        os.utime(self.disk, ns=(self.disk.stat().st_atime_ns, before[-1]))
        self.assertEqual(layers.fingerprint(self.disk), before)
        with self.assertRaisesRegex(ValueError, 'journal'):
            self.cold_boot()
        self.assertFalse((self.home / layers.LAYER).exists())
        self.assertTrue((self.home / layers.PENDING).exists())

    def test_resume_after_swap_preserves_the_leaf_and_never_adds_a_third_layer(self):
        with patch.object(layers, 'readonly', side_effect=InterruptedError()), self.assertRaises(InterruptedError):
            self.cold_boot()
        before = layers.fingerprint(self.disk)
        record = self.cold_boot()
        self.assertEqual(before, layers.fingerprint(self.disk))
        self.assertEqual(record['leaf'], before[:2])

    def test_interruption_after_receipt_write_finishes_without_another_overlay(self):
        def interrupt(path, record):
            write_record(path, record)
            if path.name == layers.LAYER:
                raise InterruptedError()

        with patch.object(layers, 'write_record', side_effect=interrupt), self.assertRaises(InterruptedError):
            self.cold_boot()
        leaf = layers.fingerprint(self.disk)
        self.assertTrue((self.home / layers.PENDING).exists())
        self.assertEqual(self.cold_boot()['leaf'], leaf[:2])
        self.assertFalse((self.home / layers.PENDING).exists())
        self.assertFalse(self.marker.exists())

    def test_changed_backing_file_refuses_cold_boot(self):
        record = self.cold_boot()
        base = Path(record['base'])
        base.chmod(0o600)
        with self.assertRaisesRegex(ValueError, 'writable'):
            layers.check_disk(self.config, self.home)
        with base.open('ab') as stream:
            stream.write(b'changed')
        layers.readonly(base)
        with self.assertRaises(ValueError):
            layers.check_disk(self.config, self.home)


class CloneTests(LayerTests):
    def template(self, *, requirements=None, pattern=None):
        # Synthetic input with no source VM or guest data.
        directory = self.root / 'image store' / ('a' * 32)
        directory.mkdir(parents=True)
        base = directory / 'base.qcow2'
        self.command('qemu-img', 'create', '-q', '-f', 'qcow2', base, '8M')
        if pattern:
            self.command('qemu-io', '-f', 'qcow2', '-c', f'write -P {pattern} 0 4096', base)
        base.chmod(0o400)
        record = {'version': 1, 'mode': 'template', 'base': str(base), 'virtual_size': 8 * 1024**2,
                  'fingerprint': layers.fingerprint(base), 'sha256': layers.digest(base),
                  'installation': installation_record(self.config, requirements),
                  'user': self.config['ssh_user'], 'source_name': 'source',
                  'source_ports': sorted(registry.ports(self.config))}
        if requirements is not None:
            record['requirements'] = requirements
        write_record(directory / 'template.json', record)
        return directory

    def clone(self, source, index=1, **kwargs):
        config = dict(self.config, name='clone' + str(index), state_dir=str(self.root / str(index)),
                      ssh_port=38415 + index)
        config.update(kwargs)
        record = guest_clone.clone(config, source, None, vm.private_home)
        self.assertEqual(record, layers.check_disk(config, Path(config['state_dir'])))
        return config

    def test_cli_clones_an_existing_template_without_an_installed_source(self):
        source = self.template()
        profile = json.loads(self.profile.read_text())
        profile.update(name='fresh', state_dir=str(self.root / 'fresh'), ssh_port=38416)
        self.profile.write_text(json.dumps(profile))
        output = io.StringIO()
        with redirect_stdout(output):
            vm.main(['clone', str(self.profile), '--template', str(source)])
        result = json.loads(output.getvalue())
        self.assertEqual(result['mode'], 'clone')
        self.assertEqual(Path(result['base']), source / 'base.qcow2')
        self.assertEqual(result['sha256'], layers.digest(source / 'base.qcow2'))
        self.assertTrue(registry.registered(self.root / 'fresh')['clone'])

    @unittest.skipUnless(shutil.which('qemu-io'), 'Need qemu-io for independent writes')
    def test_two_clones_share_only_the_read_only_base_and_keep_writes_private(self):
        source = self.template(pattern='0x41')
        a, b = self.clone(source), self.clone(source, 2)
        first, second = [Path(config['state_dir']) for config in (a, b)]
        left, right = [layers.check_disk(config, home) for config, home in ((a, first), (b, second))]
        self.assertEqual(left['base'], right['base'])
        self.assertNotEqual(left['guest'], right['guest'])
        self.command('qemu-io', '-f', 'qcow2', '-c', 'write -P 0x42 0 4096', first / layers.DISK)
        for disk in (second / layers.DISK, Path(left['base'])):
            self.command('qemu-io', '-r', '-f', 'qcow2', '-c', 'read -P 0x41 0 4096', disk)
        self.command('qemu-io', '-r', '-f', 'qcow2', '-c', 'read -P 0x42 0 4096', first / layers.DISK)
        self.assertNotEqual((first / 'seed/meta-data').read_bytes(), (second / 'seed/meta-data').read_bytes())
        self.assertFalse((first / 'installed.json').exists())
        self.assertFalse((first / 'known_hosts').exists())
        with patch.object(vm, 'endpoint', return_value=first / 'socket'):
            self.assertIn('seed.iso', str(vm.arguments(a, first, False)))
            write_record(first / 'installed.json', {'os': 'ubuntu'})
            self.assertNotIn('seed.iso', str(vm.arguments(a, first, False)))

    def test_swapping_sibling_overlays_with_identical_bases_is_detected(self):
        source = self.template()
        a, b = self.clone(source), self.clone(source, 2)
        first, second = [Path(config['state_dir']) for config in (a, b)]
        (first / layers.DISK).replace(second / layers.DISK)
        with self.assertRaisesRegex(ValueError, 'registered instance'):
            layers.check_disk(b, second)

    def test_ubuntu_clone_binds_actual_drive_and_seed_until_first_acceptance(self):
        source = self.template()
        config = self.clone(source)
        home = Path(config['state_dir'])
        receipt = layers.check_disk(config, home)
        self.assertIn(receipt['instance'], vm.acceptance(config, home)[-1])
        with patch.object(vm, 'endpoint', return_value=home / 'control'):
            for option in (['-drive', f'file={self.disk},format=qcow2'],
                           ['--drive', 'file={disk},format=qcow2,snapshot=on']):
                with self.subTest(option=option), self.assertRaises(ValueError):
                    vm.arguments(dict(config, hardware_args=option), home, False)
        with self.assertRaises(ValueError):
            layers.check_disk(dict(config, acceptance=['custom']), home)
        other = Path(self.clone(source, 2)['state_dir'])
        shutil.copyfile(other / 'seed.iso', home / 'seed.iso')
        with self.assertRaisesRegex(ValueError, 'identity or seed'):
            layers.check_disk(config, home)

    def test_native_desktop_clones_keep_the_receipt_and_reject_a_runtime_switch(self):
        self.config.update(graphical=True, qmp_port=38450)
        record = {'sha256': 'c' * 64, 'desktop': {'width': 1280, 'height': 800, 'packages': []},
                  'runtime': {}, 'hooks': {'host_prepare': [], 'guest_setup': []}}
        source = self.template(requirements=record)
        clone = self.clone(source, qmp_port=38451)
        home = Path(clone['state_dir'])
        vm.check_installation(clone, home)
        self.assertIn('/opt/qemu-guests/verify.py', vm.acceptance(clone, home)[-1])
        with self.assertRaisesRegex(ValueError, 'does not match'):
            self.clone(source, index=2, qmp_port=38452, appium={'sha256': 'f' * 64})
        (home / 'runtime-requirements.json').unlink()
        with self.assertRaisesRegex(ValueError, 'Incompatible'):
            vm.check_installation(clone, home)

    def test_clone_publication_never_reserves_a_partial_instance(self):
        source = self.template()

        def interrupted(path, data):
            if path.name == 'installation.json':
                raise InterruptedError()
            write_record(path, data)

        with patch.object(guest_clone, 'write_record', side_effect=interrupted), self.assertRaises(InterruptedError):
            self.clone(source)
        home = self.root / '1'
        self.assertFalse(home.exists())
        self.assertIsNone(registry.registered(home))
        with patch.object(registry, 'write_record', side_effect=InterruptedError), self.assertRaises(InterruptedError):
            self.clone(source)
        self.assertTrue((home / 'installation.json').is_file())
        clone = dict(self.config, name='clone1', state_dir=str(home), ssh_port=38416)
        self.assertEqual(layers.check_disk(clone, home)['mode'], 'clone')
        with self.assertRaisesRegex(ValueError, 'name and ports'):
            layers.check_disk(dict(clone, ssh_port=self.config['ssh_port']), home)
        self.clone(source, 2, name='clone1', ssh_port=38416)
        with self.assertRaisesRegex(ValueError, 'conflicts'):
            registry.register(clone, home, clone=True)
        self.assertIsNone(registry.registered(home))
        with self.assertRaisesRegex(ValueError, 'conflicts'):
            registry.register(dict(self.config, ssh_port=38416), self.home)

    def test_clone_validates_generated_hardware_inside_unpublished_directory(self):
        source = self.template()
        adapter = self.root / 'provision.py'
        config = dict(self.config, state_dir=str(self.root / 'new'), name='clone', ssh_port=38416,
                      hardware_args=['-readconfig', '{state}/devices.conf', '-drive', 'file={disk},format=qcow2'])
        for section in ('drive', 'device'):
            adapter.write_text(
                "import json,sys,pathlib\n"
                f"pathlib.Path('devices.conf').write_text('[{section}]\\n')\n"
                "record=json.loads(pathlib.Path(sys.argv[3]).read_text())\n"
                "print(json.dumps({'version':1,'os':'ubuntu','instance-id':record['instance-id']}))\n")
            home = Path(config['state_dir'])
            if section == 'drive':
                with self.assertRaisesRegex(ValueError, 'layered guest drives'):
                    guest_clone.clone(config, source, adapter, vm.private_home)
                self.assertFalse(home.exists())
                self.assertIsNone(registry.registered(home))
            else:
                guest_clone.clone(config, source, adapter, vm.private_home)
                self.assertTrue((home / 'devices.conf').is_file())
                check_layout(config)

    def test_new_install_checks_for_an_existing_clone_before_creating_disk(self):
        source = self.template()
        clone = self.clone(source)
        home = self.root / 'conflict'
        config = dict(clone, state_dir=str(home))
        with patch.object(vm, 'initialize', side_effect=AssertionError('disk creation')) as initialize, \
                self.assertRaisesRegex(ValueError, 'conflicts'):
            vm.launch(config, home, True)
        initialize.assert_not_called()

    def test_clone_rejects_a_private_receipt_and_mismatched_base_digest(self):
        source = self.template()
        manifest = source / 'template.json'
        record = json.loads(manifest.read_text())
        for change in ({'mode': 'private'}, {'sha256': '0' * 64}):
            with self.subTest(change=change):
                write_record(manifest, {**record, **change})
                with self.assertRaises(ValueError):
                    self.clone(source)
                self.assertFalse((self.root / '1').exists())

    def test_windows_clone_requires_specialization_for_this_instance(self):
        self.config['os'] = 'windows'
        source = self.template()
        home = self.root / 'new'
        config = dict(self.config, name='clone', ssh_port=38416, state_dir=str(home))
        with self.assertRaisesRegex(ValueError, 'adapter'):
            guest_clone.clone(config, source, None, vm.private_home)
        adapter = self.root / 'specialize.py'
        adapter.write_text(
            "import json,sys,pathlib\n"
            "assert sys.argv[1] == 'windows' and pathlib.Path(sys.argv[2]).name == 'disk.qcow2'\n"
            "request=json.loads(pathlib.Path(sys.argv[3]).read_text())\n"
            "assert request['local-hostname'] == 'clone' and request['user']['ssh_authorized_keys'] == ['ssh-ed25519 AAAA']\n"
            "print(json.dumps({'version':1,'os':'windows','instance-id':'wrong'}))\n")
        with self.assertRaisesRegex(ValueError, 'clone identity'):
            guest_clone.clone(config, source, adapter, vm.private_home)
        self.assertFalse(home.exists())
        self.assertIsNone(registry.registered(home))
        adapter.write_text(adapter.read_text().replace("'wrong'", "request['instance-id']"))
        guest_clone.clone(config, source, adapter, vm.private_home)
        self.assertFalse((home / 'seed.iso').exists())
        self.assertEqual(layers.check_disk(config, home)['instance'],
                         json.loads((home / 'instance.json').read_text())['instance-id'])

    def test_clone_requires_matching_template_and_unused_name_path_and_ports(self):
        source = self.template()
        for changes in (dict(ssh_user='different'), dict(media_sha256='b' * 64), dict(graphical=True), dict(disk_size='16M'),
                        dict(ssh_port=self.config['ssh_port']), dict(state_dir=str(self.home)), dict(name='source')):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.clone(source, **changes)
        self.clone(source)
        with self.assertRaises(ValueError):
            self.clone(source, 2, ssh_port=38416)


if __name__ == '__main__':
    unittest.main()
