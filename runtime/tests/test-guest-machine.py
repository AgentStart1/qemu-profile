"""On-demand management contracts. No user profile, real VM or external service."""
from contextlib import contextmanager
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import guest_lease as lease
import guest_machine as machine
import guest_process
import guest_qmp
import guest_registry
import guest_session
import process_identity
from process_identity import identity, write_record


class WindowsExitTests(unittest.TestCase):
    """Model ExitProcess publishing status before the process object is signalled."""
    def setUp(self):
        self.kernel = Mock()
        self.kernel.OpenProcess.return_value = 41
        self.kernel.WaitForSingleObject.return_value = 258  # WAIT_TIMEOUT

        def exit_code(handle, result):
            result._obj.value = 0
            return True

        def name(handle, flags, output, size):
            output.value = 'guest.exe'
            return True

        def times(handle, creation, *unused):
            creation._obj.dwLowDateTime = 55
            return True

        self.kernel.GetExitCodeProcess.side_effect = exit_code
        self.kernel.QueryFullProcessImageNameW.side_effect = name
        self.kernel.GetProcessTimes.side_effect = times
        windows = Mock(path=os.path)
        windows.name = 'nt'
        for override in (patch.object(process_identity, 'os', windows),
                         patch('ctypes.WinDLL', return_value=self.kernel, create=True),
                         patch('ctypes.get_last_error', return_value=6, create=True)):
            override.start()
            self.addCleanup(override.stop)

    def test_exit_code_is_not_proof_of_exit(self):
        self.assertEqual(identity(13), ['guest.exe', 55])
        access = self.kernel.OpenProcess.call_args.args[0]
        self.assertTrue(access & 0x100000)  # SYNCHRONIZE
        self.assertFalse(access & 1)  # PROCESS_TERMINATE
        self.kernel.WaitForSingleObject.return_value = 0
        self.assertIsNone(identity(13))
        self.assertEqual(self.kernel.CloseHandle.call_count, 2)

    def test_wait_failure_is_not_proof_of_exit(self):
        self.kernel.WaitForSingleObject.return_value = 0xffffffff
        with self.assertRaises(OSError):
            identity(13)
        self.kernel.CloseHandle.assert_called_once_with(41)

    def test_negative_profile_timeout_is_a_nonblocking_probe(self):
        with process_identity.process_target({'pid': 13, 'identity': ['guest.exe', 55]}) as target:
            self.kernel.WaitForSingleObject.reset_mock()
            self.assertFalse(target.wait(-1))
            self.kernel.WaitForSingleObject.assert_called_once_with(41, 0)

    def test_retirement_does_not_require_an_image_path_during_teardown(self):
        self.kernel.QueryFullProcessImageNameW.side_effect = None
        self.kernel.QueryFullProcessImageNameW.return_value = False
        self.assertEqual(process_identity.process_start(13), 55)
        self.kernel.QueryFullProcessImageNameW.assert_not_called()
        with self.assertRaises(OSError):
            identity(13)
        self.kernel.WaitForSingleObject.return_value = 0
        self.assertIsNone(process_identity.process_start(13))

    def test_exit_during_start_time_lookup_requires_a_second_handle_check(self):
        self.kernel.GetProcessTimes.side_effect = None
        self.kernel.GetProcessTimes.return_value = False
        self.kernel.WaitForSingleObject.side_effect = [258, 258, 258, 0]
        with self.assertRaises(OSError):
            process_identity.process_start(13)
        self.assertIsNone(process_identity.process_start(13))

    def test_waiter_keeps_the_verified_handle_until_exit(self):
        record = {'pid': 13, 'identity': ['guest.exe', 55]}
        with process_identity.process_target(record) as target:
            self.kernel.OpenProcess.return_value = 42
            self.assertFalse(target.wait(0))
            self.kernel.WaitForSingleObject.return_value = 0
            self.assertTrue(target.wait(1))
            self.kernel.CloseHandle.assert_not_called()
        self.kernel.OpenProcess.assert_called_once()
        self.assertTrue(all(call.args[0] == 41 for call in self.kernel.WaitForSingleObject.call_args_list))
        self.kernel.CloseHandle.assert_called_once_with(41)

    def test_reused_pid_cannot_be_observed_or_terminated_as_the_original(self):
        record = {'pid': 13, 'identity': ['guest.exe', 54]}
        with self.assertRaisesRegex(RuntimeError, 'identity changed'):
            with process_identity.process_target(record):
                self.fail('replacement admitted')
        with self.assertRaisesRegex(RuntimeError, 'identity changed'):
            process_identity.terminate(record)
        self.kernel.TerminateProcess.assert_not_called()
        self.assertEqual(self.kernel.CloseHandle.call_count, 2)

    def test_force_dispatch_is_separate_from_waiting_on_the_same_handle(self):
        record = {'pid': 13, 'identity': ['guest.exe', 55]}
        with process_identity.process_target(record, force=True) as target:
            self.kernel.WaitForSingleObject.reset_mock()
            target.terminate()
            self.kernel.TerminateProcess.assert_called_once_with(41, 1)
            self.kernel.WaitForSingleObject.assert_not_called()
            self.kernel.WaitForSingleObject.return_value = 0
            self.assertTrue(target.wait(60))
            self.kernel.WaitForSingleObject.assert_called_once_with(41, 250)
        self.kernel.CloseHandle.assert_called_once_with(41)

    def test_out_of_range_pid_cannot_wrap_to_another_windows_handle(self):
        with self.assertRaises(ValueError):
            process_identity.terminate({'pid': 2**32 + 13, 'identity': ['guest.exe', 55]})
        self.kernel.OpenProcess.assert_not_called()


class PosixTerminationTests(unittest.TestCase):
    def test_already_exited_child_is_not_signalled_by_synchronous_cleanup(self):
        platform = Mock()
        platform.name = 'posix'
        with patch.object(process_identity, 'os', platform), patch.object(process_identity, 'signal') as signals, \
                patch.object(process_identity, 'identity', return_value=None):
            process_identity.terminate({'pid': 13, 'identity': ['/guest', '55']})
        signals.pidfd_send_signal.assert_not_called()
        platform.close.assert_called_once()

    def test_confirmed_exit_before_escalation_does_not_signal_again(self):
        platform = Mock()
        platform.name = 'posix'
        platform.pidfd_open.return_value = 42
        signals = Mock(SIGTERM=15, SIGKILL=9)
        record = {'pid': 13, 'identity': ['/guest', '55']}
        with patch.object(process_identity, 'os', platform), patch.object(process_identity, 'signal', signals), \
                patch.object(process_identity, 'identity', side_effect=[record['identity'], None, None]):
            with process_identity.process_target(record, force=True) as target:
                target.terminate()
                target.kill()
                self.assertTrue(target.wait(0))
        signals.pidfd_send_signal.assert_called_once_with(42, 15)
        platform.close.assert_called_once_with(42)

    def test_force_uses_one_pidfd_for_term_and_kill(self):
        platform = Mock()
        platform.name = 'posix'
        platform.pidfd_open.return_value = 42
        signals = Mock(SIGTERM=15, SIGKILL=9)
        record = {'pid': 13, 'identity': ['/guest', '55']}
        with patch.object(process_identity, 'os', platform), patch.object(process_identity, 'signal', signals), \
                patch.object(process_identity, 'identity', return_value=record['identity']):
            with process_identity.process_target(record, force=True) as target:
                target.terminate()
                target.kill()
            platform.pidfd_open.assert_called_once_with(13)
            platform.close.assert_called_once_with(42)
            self.assertEqual([call.args for call in signals.pidfd_send_signal.call_args_list], [(42, 15), (42, 9)])


class LinuxListenerTests(unittest.TestCase):
    def setUp(self):
        platform = patch.object(process_identity, 'os', Mock())
        platform.start().name = 'posix'
        self.addCleanup(platform.stop)

    def test_time_wait_without_listeners_needs_no_external_helper(self):
        closed = 'header\n0: 0100007F:08AE 0100007F:ABCD 06 0 0 0 0 0 0\n'
        with patch.object(Path, 'read_text', side_effect=[closed, FileNotFoundError]), \
                patch.object(subprocess, 'run') as helper:
            self.assertEqual(process_identity.listener_pids(2222), set())
        helper.assert_not_called()

    def test_wildcard_listener_without_owner_data_never_counts_as_free(self):
        table = 'header\n0: 00000000:08AE 00000000:0000 0A 0 0 0 0 0 27\n'
        with patch.object(Path, 'read_text', return_value=table), \
                patch.object(subprocess, 'run', side_effect=FileNotFoundError):
            self.assertIsNone(process_identity.listener_pids(2222))

    def test_listener_diagnostics_share_the_deadline_and_only_report_matching_pids(self):
        rows = (b'LISTEN 0 1 127.0.0.1:2222 0.0.0.0:* users:(("test",pid=123,fd=1))\n'
                b'LISTEN 0 1 127.0.0.2:2222 0.0.0.0:* users:(("other",pid=456,fd=1))\n')
        with patch.object(process_identity, '_linux_listeners', return_value=[('0100007F', 2222, '27')]), \
                patch.object(process_identity.time, 'monotonic', return_value=15), \
                patch.object(subprocess, 'run', return_value=Mock(stdout=rows)) as helper:
            self.assertEqual(process_identity.listener_pids(2222, deadline=15.25), {123})
        self.assertEqual(helper.call_args.kwargs['timeout'], .25)


class IndependentGuestTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.record_file = self.home / 'running.json'
        self.config = dict(state_dir=str(self.home), graphical=False, os='ubuntu', ssh_port=32230)
        self.record = machine.launched(self.config, self.home, 'a' * 32, 'b' * 32, os.getpid(), identity(os.getpid()))
        self.record['phase'] = 'ready'
        write_record(self.record_file, self.record)
        self.directory = self.home / '.qmp'
        self.directory.mkdir(mode=0o700)
        self.socket_path = self.directory / 'control'
        environment = patch.dict(os.environ, QEMU_GUESTS_REGISTRY_DIR=str(self.home / 'registry'),
                                 QEMU_GUEST_SCOPE='')
        environment.start()
        self.addCleanup(environment.stop)
        self.kill = Mock()

    def recover(self):
        with lease.guard(self.home / lease.SESSION):
            return guest_session.recover(self.config, self.home)

    def test_exit_waiter_observes_a_real_child_keeping_its_listener_until_exit(self):
        command = ('import socket, sys\n'
                   's = socket.socket()\n'
                   's.bind(("127.0.0.1", 0))\n'
                   's.listen()\n'
                   'print(s.getsockname()[1], flush=True)\n'
                   'sys.stdin.buffer.read(1)\n')
        with subprocess.Popen([sys.executable, '-c', command], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE) as child:
            port = int(child.stdout.readline())
            record = {'pid': child.pid, 'identity': identity(child.pid)}
            self.assertTrue(process_identity.owns_listeners(child.pid, {port}))
            self.assertFalse(process_identity.owns_listeners(os.getpid(), {port}))
            with process_identity.process_target(record) as target:
                self.assertFalse(target.wait(0))
                self.assertFalse(lease.retired_process(record))
                child.stdin.write(b'x')
                child.stdin.flush()
                self.assertTrue(target.wait(5))
            self.assertTrue(lease.retired_process(record))
            with socket.socket() as probe:
                probe.bind(('127.0.0.1', port))
            self.assertEqual(child.wait(timeout=5), 0)

    def test_launch_does_not_depend_on_a_terminal_or_inherit_private_handles(self):
        with patch.object(subprocess, 'Popen') as start, patch.object(guest_process, '_job_limits', return_value=0):
            log = object()
            guest_process.spawn(['qemu'], log, None)
        options = start.call_args.kwargs
        self.assertEqual(options['stdin'], subprocess.DEVNULL)
        self.assertIs(options['stdout'], log)
        self.assertIs(options['stderr'], log)
        self.assertTrue(options['close_fds'])
        if os.name == 'nt':
            self.assertTrue(options['creationflags'] & subprocess.DETACHED_PROCESS)
            self.assertTrue(options['creationflags'] & subprocess.CREATE_NEW_PROCESS_GROUP)
        else:
            self.assertTrue(options['start_new_session'])

    def test_job_exit_policy_is_checked_before_spawning(self):
        self.assertFalse(guest_process._breakaway(0))
        self.assertFalse(guest_process._breakaway(0x3000))
        self.assertTrue(guest_process._breakaway(0x2800))
        with self.assertRaisesRegex(RuntimeError, 'Windows job'):
            guest_process._breakaway(0x2000)

    def test_changed_native_process_or_connected_peer_denies_even_force_before_qmp(self):
        with patch.object(guest_qmp, 'endpoint', return_value=self.socket_path), \
                patch.object(guest_qmp, 'Qmp') as protocol:
            for pid, native in [(os.getpid() + 1, self.record['identity']), (os.getpid(), None)]:
                with patch.object(guest_qmp, '_connect', return_value=pid), \
                        patch.object(guest_qmp, 'identity', return_value=native):
                    self.assertEqual(guest_registry.state(self.config)[0], 'unknown')
                    for force in (True, False):
                        with self.assertRaisesRegex(RuntimeError, 'peer'):
                            machine.powerdown(self.home, self.record, terminate=self.kill if force else None)
                    self.assertEqual(machine.read(self.home), self.record)
                    self.kill.assert_not_called()
                    protocol.assert_not_called()

    def test_force_checks_peer_but_does_not_need_a_responsive_monitor(self):
        with patch.object(guest_qmp, 'endpoint', return_value=self.socket_path), \
                patch.object(guest_qmp, '_connect', return_value=os.getpid()) as peer, \
                patch.object(guest_qmp, 'Qmp', side_effect=TimeoutError) as protocol:
            machine.powerdown(self.home, self.record, terminate=self.kill)
        peer.assert_called_once()
        protocol.assert_not_called()
        self.kill.assert_called_once_with()
        self.assertEqual(machine.read(self.home)['phase'], 'stopping')

    def test_windows_async_connect_preserves_the_refused_socket_error_for_recovery(self):
        client = Mock()
        client.fileno.return_value = 42
        client.getsockopt.return_value = 10061
        winsock = Mock()
        winsock.connect.return_value = -1
        winsock.WSAGetLastError.return_value = 10035
        with patch('ctypes.WinDLL', return_value=winsock, create=True), \
                patch('select.select', return_value=([], [], [client])), self.assertRaises(OSError) as caught:
            guest_qmp._windows_connect(client, Path('local'))
        self.assertEqual(caught.exception.errno, 10061)

    def test_failed_acpi_delivery_leaves_a_durable_barrier_for_borrowers(self):
        def dispatch(command):
            self.assertEqual(command, 'system_powerdown')
            self.assertEqual(machine.read(self.home)['phase'], 'stopping')
            raise TimeoutError('reply lost')

        with patch.object(machine, 'control') as stream:
            stream.return_value.__enter__.return_value.execute.side_effect = dispatch
            with self.assertRaisesRegex(TimeoutError, 'reply lost'):
                machine.powerdown(self.home, self.record)
            self.kill.assert_not_called()
            self.assertEqual(machine.read(self.home)['phase'], 'stopping')

    def test_stopping_remains_visible_after_monitor_disconnect_until_process_exit(self):
        record = {**self.record, 'phase': 'stopping'}
        write_record(self.record_file, record)
        with patch.object(machine, 'control', side_effect=ConnectionRefusedError):
            self.assertEqual(guest_registry.state(self.config), ('stopping', record))
        with patch.object(lease, 'process_start', side_effect=OSError):
            self.assertEqual(guest_registry.state(self.config), ('unknown', None))
        self.assertEqual(machine.read(self.home), record)

    def test_force_rechecks_scope_and_launch_after_connecting(self):
        for changed in ('scope', 'launch'):
            @contextmanager
            def connect(*args, **kwargs):
                if changed == 'scope':
                    (self.home / 'dedicated.json').write_text('{"scope":"unavailable"}')
                else:
                    write_record(self.record_file, {**self.record, 'launch': 'c' * 32})
                yield None

            with patch.object(machine, 'control', connect), self.assertRaises(RuntimeError):
                machine.powerdown(self.home, self.record, terminate=self.kill)
            self.kill.assert_not_called()
            (self.home / 'dedicated.json').unlink(missing_ok=True)
            self.assertEqual(machine.read(self.home)['phase'], 'ready')

    def test_recovery_refuses_foreign_corrupt_and_live_records_even_without_a_launcher(self):
        for changes in (dict(version=1), dict(version=2.0), dict(session='unknown'), dict(launch='../unsafe'),
                        dict(location='other'), dict(pid=False), dict(phase='done'), dict(ssh_port=0),
                        dict(identity=['relative', 1]), dict(unknown_field=True), {}):
            candidate = {**self.record, **changes}
            write_record(self.record_file, candidate)
            with self.subTest(changes=changes), self.assertRaises(RuntimeError):
                self.recover()
            self.assertEqual(machine.read(self.home), candidate)
            self.kill.assert_not_called()

    def test_recovery_preserves_non_socket_entries_and_live_listeners(self):
        with patch.object(guest_qmp, 'endpoint', return_value=self.socket_path), \
                patch.object(lease, 'retired_process', return_value=True), \
                patch.object(guest_session, 'check_endpoints'):
            self.socket_path.write_bytes(b'operator')
            with self.assertRaisesRegex(RuntimeError, 'socket file'):
                self.recover()
            self.assertEqual(self.socket_path.read_bytes(), b'operator')
            self.assertEqual(machine.read(self.home), self.record)
            self.socket_path.unlink()
            if os.name != 'nt':
                with socket.socket(socket.AF_UNIX) as live:
                    live.bind(str(self.socket_path))
                    live.listen()
                    with self.assertRaisesRegex(RuntimeError, 'still in use'):
                        self.recover()
                self.assertEqual(machine.read(self.home), self.record)
                self.assertTrue(self.recover())
                self.assertFalse(self.socket_path.exists())

    def test_recovery_rechecks_the_actual_record_after_checking_the_retired_ports(self):
        foreign = {**self.record, 'launch': 'd' * 32}

        def replace(_, **kwargs):
            write_record(self.record_file, foreign)

        with patch.object(lease, 'retired_process', return_value=True), \
                patch.object(guest_session, 'check_endpoints', side_effect=replace), \
                self.assertRaisesRegex(RuntimeError, 'changed'):
            self.recover()
        self.assertEqual(machine.read(self.home), foreign)

    def test_expired_port_verification_keeps_the_launch_record(self):
        with lease.guard(self.home / lease.SESSION), patch.object(lease, 'retired_process', return_value=True), \
                patch.object(guest_session, 'check_endpoints') as probe, \
                self.assertRaisesRegex(RuntimeError, 'cleanup is pending'):
            guest_session.recover(self.config, self.home, deadline=0)
        probe.assert_called()
        self.assertEqual(machine.read(self.home), self.record)

    def test_dead_launcher_still_requires_the_original_listener_ports_to_be_idle(self):
        session = self.home / lease.SESSION
        token = machine.session_id(self.record)
        lease.create(session, token)
        launch = guest_session.begin_launch(self.home, token)
        write_record(self.record_file, {**self.record, 'launch': launch})
        self.config['ssh_port'] += 1

        def busy(record, **kwargs):
            if record['ssh_port'] == self.record['ssh_port']:
                raise RuntimeError('old port busy')

        with patch.object(lease, 'retired_process', return_value=True), \
                patch.object(guest_session, 'check_endpoints', side_effect=busy), \
                self.assertRaisesRegex(RuntimeError, 'old port busy'):
            self.recover()
        self.assertTrue(session.exists())
        self.assertTrue(self.record_file.exists())

    def test_panel_uses_concurrent_probes_with_one_deadline_and_preserves_order(self):
        first = threading.Event()
        second = threading.Event()
        budgets = []

        def probe(item, *, deadline):
            budgets.append(deadline)
            if item['id'] == 'first':
                first.set()
                self.assertTrue(second.wait(2))
                return 'unknown', None
            self.assertTrue(first.wait(2))
            second.set()
            return 'ready', self.record

        items = [dict(self.config, id=key, name=key, cpus=1, memory=512) for key in ('first', 'second')]
        with patch.object(guest_registry, 'entries', return_value=items), patch.object(guest_registry, 'state', probe):
            result = guest_registry.snapshot()['items']
        self.assertEqual(len(set(budgets)), 1)
        self.assertEqual([(x['id'], x['state']) for x in result], [('first', 'unknown'), ('second', 'ready')])

    def test_expired_panel_query_never_opens_a_connection_or_supplies_stale_ready(self):
        with patch.object(guest_qmp, 'endpoint', return_value=self.socket_path), \
                patch.object(guest_qmp, '_connect') as connect:
            self.assertEqual(machine.state(self.home, self.record, deadline=0)[0], 'unknown')
        connect.assert_not_called()

    def test_partial_qmp_reply_cannot_extend_the_panel_deadline(self):
        now = [0.0]
        chunks = iter([b'{"QMP":{}}\n', b'{"return":{}}\n', b'{"event":"STOP"}\n{"ret',
                       b'urn":{"running":', b'true}}\r\n'])
        client = Mock()

        def receive(_):
            now[0] += .55
            return next(chunks)

        client.recv.side_effect = receive
        with patch.object(guest_qmp.time, 'monotonic', side_effect=lambda: now[0]):
            monitor = guest_qmp.Qmp(client, deadline=2)
            try:
                with self.assertRaises(TimeoutError):
                    monitor.execute('query-status')
            finally:
                monitor.close()
        self.assertLess(client.settimeout.call_args.args[0], .5)

    def test_qmp_accepts_buffered_events_and_fragmented_replies(self):
        client = Mock()
        client.recv.side_effect = [b'{"QMP":{}}\r\n{"return":{}}\r\n',
                                   b'{"event":"RESUME"}\n{"ret', b'urn":{"running":true}}\n']
        monitor = guest_qmp.Qmp(client)
        try:
            self.assertEqual(monitor.execute('query-status'), {'running': True})
        finally:
            monitor.close()
        client.close.assert_called_once()

    def test_control_path_is_bounded_and_per_boot(self):
        first = guest_qmp.endpoint(Path('state'), 'a' * 32)
        self.assertNotEqual(first, guest_qmp.endpoint(Path('state'), 'b' * 32))
        long_path = Path('long' * 50)
        with patch.object(Path, 'home', return_value=Path('short')):
            short = guest_qmp.endpoint(long_path, 'c' * 32)
            self.assertLess(len(os.fsencode(short)), 108)
            self.assertEqual(short.parts[:2], ('short', '.qemu-guests'))
        with patch.object(Path, 'home', return_value=long_path), self.assertRaisesRegex(ValueError, 'short'):
            guest_qmp.endpoint(long_path, 'c' * 32)
        with self.assertRaises(ValueError):
            guest_qmp.endpoint(self.home, '../invalid')

    @unittest.skipUnless(os.name == 'posix', 'Linux peer credentials and permissions')
    def test_linux_peer_credentials_and_directory_permissions(self):
        self.directory.chmod(0o755)
        with self.assertRaisesRegex(ValueError, 'private'):
            guest_qmp.check_directory(self.directory)
        self.directory.chmod(0o700)
        with socket.socket(socket.AF_UNIX) as server, socket.socket(socket.AF_UNIX) as client:
            server.bind(str(self.socket_path))
            server.listen()
            self.assertEqual(guest_qmp._connect(client, self.socket_path), os.getpid())


if __name__ == '__main__':
    unittest.main()
