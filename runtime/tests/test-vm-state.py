"""State transitions and recovery failures without touching an existing VM."""
import json
import os
from pathlib import Path
import shutil
import sys
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import vm_lifecycle
module = vm_lifecycle.state_module


class StateTests(unittest.TestCase):
    def state(self, root, name='fixture'):
        (root / 'vms').mkdir(exist_ok=True)
        return module.State(SimpleNamespace(name=name, owner=os.getpid(), native_owner=True,
            vm_dir=str(root / 'vms'), run_dir=str(root / 'run'),
            active_lock=str(root / 'run/active-vm.lock'), state_guard=str(root / 'run/vm-state.guard')))

    def test_operation_token_and_interrupted_state(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self.state(Path(directory))
            state.begin('owner')
            state.end('wrong')
            self.assertTrue(state.operation.exists())
            with self.assertRaises(module.StateError):
                state.begin('competitor')
            state.end('owner')
            self.assertFalse(state.operation.exists())
            state.guard_dir.mkdir()
            (state.guard_dir / 'owner.pid').write_text('99999999')
            with patch.object(module, 'running', return_value=False), self.assertRaises(module.StateError):
                state.acquire()
            self.assertTrue(state.guard_dir.exists())

    def test_network_state_blocks_takeover_and_unknown_probe_preserves_state(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self.state(Path(directory))
            state.acquire()
            helper = state.vms / 'fixture.gvproxy.pid'
            helper.write_text('{}')
            with self.assertRaises(module.StateError):
                self.state(Path(directory), 'other').acquire()
            with self.assertRaises(module.StateError):
                state.clear()
            helper.unlink()
            state.pid_path.write_text('123')
            state.identity_path.write_text(json.dumps({'pid': 123, 'shell_pid': 123, 'identity': ['fixture', 1]}))
            with patch.object(module, 'identity', side_effect=OSError('inspection failed')), self.assertRaises(OSError):
                state.clear()
            self.assertTrue(state.pid_path.exists())
            self.assertTrue(state.identity_path.exists())
            self.assertTrue(state.active.exists())

    def test_registration_failure_keeps_reservation(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self.state(Path(directory))
            state.acquire()
            with patch.object(module.qemu, 'probe', return_value=None), self.assertRaises(module.StateError):
                state.register(123)
            self.assertTrue(state.active.exists())
            self.assertFalse(state.pid_path.exists())
            self.assertFalse(state.guard_dir.exists())

    def test_native_launch_recovery_never_uses_shell_pid_translation(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self.state(Path(directory))
            state.acquire()
            state.prepare_launch()
            module.write_record(state.active / 'launch.pid', {'kind': 'native', 'pid': 123})
            record = {'pid': 123, 'shell_pid': 123, 'identity': ['fixture-qemu', 1]}
            snapshot = state.snapshot_path.read_bytes()
            for present in (True, False):
                if not present:
                    state.snapshot_path.unlink()
                with patch.object(module.qemu, 'probe', return_value=record) as probe:
                    self.assertEqual(state.process_record(), record)
                    probe.assert_called_once_with(123, 'fixture', native_pid=True)
            state.snapshot_path.write_bytes(snapshot)
            with patch.object(module.qemu, 'probe', return_value=record) as probe:
                state.register(123, native=True)
                probe.assert_called_once_with(123, 'fixture', native_pid=True)
            with patch.object(module, 'identity', return_value=None):
                state.clear()
            self.assertFalse(state.active.exists())

    def test_failed_native_creation_rolls_back_unknown_launch(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self.state(Path(directory))
            lifecycle = self.lifecycle(state)
            lifecycle.home = state.vms / state.name
            lifecycle.home.mkdir()
            (lifecycle.home / 'disk.qcow2').touch()
            (lifecycle.home / 'ready').touch()
            lifecycle.step.return_value = json.dumps(['missing-fixture-qemu'])
            with patch.object(vm_lifecycle.subprocess, 'Popen', side_effect=OSError('creation failed')):
                with self.assertRaises(OSError):
                    lifecycle.start()
            self.assertEqual(state.snapshot().phase, module.Phase.NETWORK_READY)
            self.assertIsInstance(state.snapshot().process, module.NoProcess)
            lifecycle.stop_owned()
            self.assertFalse(state.active.exists())

    def test_unknown_active_metadata_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self.state(Path(directory))
            state.active.mkdir(parents=True)
            (state.active / 'unknown').write_text('retain')
            with self.assertRaises(module.StateError):
                state.acquire()
            self.assertEqual((state.active / 'unknown').read_text(), 'retain')

    def lifecycle(self, state):
        lifecycle = vm_lifecycle.Lifecycle.__new__(vm_lifecycle.Lifecycle)
        lifecycle.state = state
        lifecycle.child = None
        lifecycle.pending_controller = None
        lifecycle.owned = None
        lifecycle.args = SimpleNamespace(force='true', stop_timeout='0')
        lifecycle.step = Mock()
        lifecycle.network = Mock()
        return lifecycle

    def test_partial_pid_publication_failed_cleanup_then_recovery(self):
        record = {'pid': 456, 'shell_pid': 123, 'identity': ['fixture-qemu', 1]}
        for boundary in ('identity', 'vm-pid', 'global-pid'):
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as directory:
                state = self.state(Path(directory))
                state.acquire()
                state.prepare_launch()
                (state.active / 'launch.pid').write_text('123')
                failed_path = state.pid_path if boundary == 'vm-pid' else state.active / 'qemu.pid'
                atomic = module.atomic_text
                def publish(path, value):
                    if path == failed_path:
                        raise OSError('synthetic PID publication failure')
                    atomic(path, value)
                with patch.object(module.qemu, 'probe', return_value=record):
                    if boundary == 'identity':
                        writer = module.write_record
                        def publish_record(path, value):
                            if path == state.identity_path:
                                raise OSError('synthetic identity publication failure')
                            writer(path, value)
                        with patch.object(module, 'write_record', side_effect=publish_record):
                            with self.assertRaises(OSError):
                                state.register(123)
                    else:
                        with patch.object(module, 'atomic_text', side_effect=publish), self.assertRaises(OSError):
                            state.register(123)
                lifecycle = self.lifecycle(state)
                # Failed cleanup must preserve every published byte and networking.
                before = {p: p.read_bytes() for p in Path(directory).rglob('*') if p.is_file() and p != state.snapshot_path}
                with patch.object(module.qemu, 'probe', return_value=record), \
                     patch.object(module, 'identity', return_value=record['identity']), \
                     patch.object(vm_lifecycle, 'terminate', side_effect=OSError('synthetic termination failure')):
                    with self.assertRaises(OSError):
                        lifecycle.stop_owned()
                    with self.assertRaises(module.StateError):
                        self.state(Path(directory), 'other').acquire()
                    with self.assertRaises(module.StateError):
                        state.clear()
                    with self.assertRaises(module.StateError):
                        state.release()
                self.assertEqual(before, {p: p.read_bytes() for p in Path(directory).rglob('*') if p.is_file() and p != state.snapshot_path})
                self.assertEqual(state.snapshot().phase, module.Phase.STOPPING)
                self.assertEqual(state.snapshot().process.record(), record)
                lifecycle.step.assert_not_called()
                lifecycle.network.assert_not_called()
                # A later stop can recover through launch.pid/native identity,
                # even when neither published PID pointer exists.
                alive = True
                def terminate(owned):
                    nonlocal alive
                    self.assertEqual(owned, record)
                    alive = False
                with patch.object(module.qemu, 'probe', side_effect=lambda *_: record if alive else None), \
                     patch.object(module, 'identity', side_effect=lambda *_: record['identity'] if alive else None), \
                     patch.object(module, 'running', return_value=False), \
                     patch.object(state, 'launcher_running', return_value=False), \
                     patch.dict(os.environ, FORCE='true'), \
                     patch.object(vm_lifecycle, 'terminate', side_effect=terminate) as termination:
                    lifecycle.stop()
                termination.assert_called_once_with(record)
                lifecycle.network.assert_called_once_with('stop')
                self.assertFalse(state.active.exists())
                self.assertFalse(state.pid_path.exists())
                self.assertFalse(state.identity_path.exists())

    def test_unknown_pending_process_blocks_stop_and_cross_vm_takeover(self):
        for unknown in ('probe-error', 'unrelated-live', 'missing-publication'):
            with self.subTest(unknown=unknown), tempfile.TemporaryDirectory() as directory:
                state = self.state(Path(directory))
                state.acquire()
                state.prepare_launch()
                if unknown != 'missing-publication':
                    (state.active / 'launch.pid').write_text('123')
                lifecycle = self.lifecycle(state)
                before = {p: p.read_bytes() for p in Path(directory).rglob('*') if p.is_file()}
                with patch.object(module.qemu, 'probe', side_effect=OSError('inspection failed') if unknown == 'probe-error' else None, return_value=None), \
                     patch.object(module, 'running', return_value=True), \
                     patch.object(state, 'launcher_running', return_value=False), \
                     patch.object(vm_lifecycle, 'terminate') as termination:
                    for operation in (lifecycle.stop, state.clear, state.release, self.state(Path(directory), 'other').acquire):
                        with self.assertRaises((OSError, module.StateError)):
                            operation()
                self.assertEqual(before, {p: p.read_bytes() for p in Path(directory).rglob('*') if p.is_file()})
                lifecycle.step.assert_not_called()
                termination.assert_not_called()

    def test_poweroff_waits_for_the_observed_child_without_reopening_its_image(self):
        with tempfile.TemporaryDirectory() as directory, \
                subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.buffer.read(1)'],
                                 stdin=subprocess.PIPE) as child:
            lifecycle = self.lifecycle(self.state(Path(directory)))
            lifecycle.args = SimpleNamespace(force='false', stop_timeout='5')
            record = {'pid': child.pid, 'identity': module.identity(child.pid)}
            lifecycle.record = Mock(side_effect=[record])
            lifecycle.begin_stop = Mock()

            def poweroff(*args, **kwargs):
                child.stdin.write(b'x')
                child.stdin.flush()

            lifecycle.step.side_effect = poweroff
            with patch.object(lifecycle, 'stop_owned') as cleanup:
                lifecycle.stop()
            lifecycle.step.assert_called_once_with('poweroff', optional=True)
            self.assertEqual(child.poll(), 0)
            cleanup.assert_called_once()

    def test_partial_identity_pid_reuse_never_signals_unrelated_process(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self.state(Path(directory))
            state.acquire()
            state.identity_path.write_text(json.dumps({'pid': 456, 'shell_pid': 123, 'identity': ['old-qemu', 1]}))
            (state.active / 'launch.pid').write_text('123')
            lifecycle = self.lifecycle(state)
            with patch.object(module, 'identity', return_value=['unrelated', 2]), \
                 patch.object(state, 'launcher_running', return_value=False), \
                 patch.object(vm_lifecycle, 'terminate') as termination:
                lifecycle.stop()
            termination.assert_not_called()
            self.assertFalse(state.active.exists())

    def test_identity_alone_protects_live_process_without_pid_pointers(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self.state(Path(directory))
            state.acquire()
            record = {'pid': 456, 'shell_pid': 123, 'identity': ['fixture-qemu', 1]}
            state.identity_path.write_text(json.dumps(record))
            with patch.object(module, 'identity', return_value=record['identity']):
                self.assertEqual(state.process_record(), record)
                for operation in (state.clear, state.release, self.state(Path(directory), 'other').acquire):
                    with self.assertRaises(module.StateError):
                        operation()
            self.assertTrue(state.identity_path.exists())
            self.assertTrue(state.active.exists())


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.fixture = tempfile.TemporaryDirectory()
        self.addCleanup(self.fixture.cleanup)
        root = Path(self.fixture.name)
        self.profile = root / 'fixture.profile'
        self.profile.write_text('VM_NAME=fixture\nSSH_PORT=2222\n')
        env = dict(os.environ, QEMU_ALPINE_BASE_DIR=str(root / 'state'),
                   QEMU_ALPINE_SKIP_MSYS2_PATH='1', QEMU_STATE_PYTHON=sys.executable)
        for key in ('BOOT_TIMEOUT', 'FORCE', 'TIMEOUT', 'VM_NAME'):
            env.pop(key, None)
        self.environment = patch.dict(os.environ, env, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.assertTrue(os.environ.get('QEMU_BASH_BINARY') or shutil.which('bash'), 'Bash is required')

    def test_profile_values_control_lifecycle_independently_of_environment(self):
        self.profile.write_text(self.profile.read_text() + 'BOOT_TIMEOUT=7\nFORCE=true\nTIMEOUT=0\n')
        os.environ.update(BOOT_TIMEOUT='99', FORCE='false', TIMEOUT='60')
        lifecycle = vm_lifecycle.Lifecycle(self.profile)
        with patch.object(lifecycle, 'wait_probe') as probe, patch.object(lifecycle, 'step'):
            lifecycle.wait_ready()
        self.assertEqual(probe.call_args_list[0].args, ('ssh-ready', 7))
        with patch.object(lifecycle, 'record', return_value={'owned': True}), \
             patch.object(lifecycle, 'stop_owned') as stop, patch.object(lifecycle, 'step') as step:
            lifecycle.stop()
        stop.assert_called_once()
        step.assert_not_called()
        # The profile also overrides an inherited force flag in the other direction.
        self.profile.write_text(self.profile.read_text().replace('FORCE=true', 'FORCE=false'))
        os.environ['FORCE'] = 'true'
        lifecycle = vm_lifecycle.Lifecycle(self.profile)
        with patch.object(lifecycle, 'record', return_value={'owned': True}), \
             patch.object(lifecycle, 'stop_owned') as stop, patch.object(lifecycle, 'step') as step, \
             patch.object(vm_lifecycle, 'process_target') as target, \
             patch.object(vm_lifecycle.time, 'sleep') as sleep:
            lifecycle.stop()
        step.assert_called_once_with('poweroff', optional=True)
        target.return_value.__enter__.return_value.wait.assert_called_once_with(0)
        sleep.assert_not_called()
        stop.assert_called_once()

    def run_config(self, commands, **environment):
        bash = os.environ.get('QEMU_BASH_BINARY') or shutil.which('bash')
        return subprocess.run([bash, '-c', 'source "$1"; shift; ' + commands,
                               'profile-fixture', (SCRIPTS / 'lib/config.sh').as_posix(), self.profile.as_posix(), sys.executable],
                              env={**os.environ, **environment}, capture_output=True, text=True)

    def test_file_values_are_not_exported_to_children(self):
        self.profile.write_text('VM_NAME=file-vm\nSSH_PORT=2299\nBOOT_TIMEOUT=7\n')
        result = self.run_config(
            'load_profile "$1" && [ "$VM_NAME" = file-vm ] && [ "$BOOT_TIMEOUT" = 7 ] && '
            "\"$2\" -c 'import os; assert not any(k in os.environ for k in (\"VM_NAME\", \"SSH_PORT\", \"BOOT_TIMEOUT\"))'",
            VM_NAME='inherited-vm', SSH_PORT='1111', BOOT_TIMEOUT='99')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_required_and_optional_values_do_not_inherit(self):
        self.profile.write_text('SSH_PORT=2299\n')
        result = self.run_config('load_profile "$1" && ! require_profile_value VM_NAME && '
                                 '[ -z "${FORCE+x}" ] && [ -z "${PRELOAD_IMAGES+x}" ]',
                                 VM_NAME='inherited-vm', FORCE='true', PRELOAD_IMAGES='unwanted/image')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_reload_clears_previous_profile_and_preserves_host_environment(self):
        second = self.profile.with_name('second.profile')
        second.write_text('VM_NAME=second\nSSH_PORT=2300\n')
        self.profile.write_text('VM_NAME=first\nSSH_PORT=2299\nPRELOAD_IMAGES=example/image\n')
        result = self.run_config('original_path="$PATH"; original_home="$HOME"; '
                                 'load_profile "$1" && load_profile "${1%/*}/second.profile" && '
                                 '[ "$VM_NAME" = second ] && [ -z "${PRELOAD_IMAGES+x}" ] && '
                                 '[ "$PATH" = "$original_path" ] && [ "$HOME" = "$original_home" ]')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_profile_cannot_replace_host_environment(self):
        self.profile.write_text('PATH=unexpected\n')
        result = self.run_config('original="$PATH"; ! load_profile "$1" && [ "$PATH" = "$original" ]')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_environment_is_ignored_and_defaults_are_used(self):
        for values, expected in (({}, ('300', 'false', '30')),
                                 ({'BOOT_TIMEOUT': '11', 'FORCE': 'true', 'TIMEOUT': '2'}, ('300', 'false', '30'))):
            with self.subTest(values=values), patch.dict(os.environ, values):
                lifecycle = vm_lifecycle.Lifecycle(self.profile)
                self.assertEqual((lifecycle.args.boot_timeout, lifecycle.args.force, lifecycle.args.stop_timeout), expected)


if __name__ == '__main__':
    unittest.main()
