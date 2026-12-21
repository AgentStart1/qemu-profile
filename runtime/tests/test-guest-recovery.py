"""Exercise actual process death and races, without touching any registered VM."""
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import signal
import socket
import stat
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import guest_lease as lease
from guest_packages import ensure_packages
import guest_recovery
import guest_reconcile
import guest_registry
import guest_reuse
import guest_session
from process_identity import identity, write_record
from test_cli_lifecycle import CliSignalScope
from test_environment_owner import TestEnvironmentOwner

spec = importlib.util.spec_from_file_location('vm', SCRIPTS / 'guest-vm.py')
vm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vm)

CHILD = """
import os, sys, uuid
from pathlib import Path
import guest_lease as lease
import guest_session
from process_identity import identity, write_record
from test_environment_owner import TestEnvironmentOwner

home = Path(sys.argv[1])
test = home / lease.TEST
session = home / lease.SESSION
token = uuid.uuid4().hex
"""


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.home = root / 'state'
        self.home.mkdir()
        self.test = self.home / lease.TEST
        self.session = self.home / lease.SESSION
        self.running = self.home / 'running.json'
        self.config = {'state_dir': str(self.home), 'os': 'ubuntu', 'graphical': False,
                       'ssh_user': 'tester', 'ssh_port': 0}
        self.ready = {'token': 'b' * 32, 'phase': 'ready'}
        env = patch.dict(os.environ, QEMU_GUESTS_REGISTRY_DIR=str(root / 'registry'), QEMU_GUEST_SCOPE='')
        env.start()
        self.addCleanup(env.stop)

    def command(self, code):
        return [sys.executable, '-B', '-c', CHILD + code, str(self.home)]

    def crash(self, code):
        result = subprocess.run(self.command(code), cwd=SCRIPTS, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 42, result.stderr.decode(errors='replace'))

    def abandoned(self, action='pass'):
        self.crash("with TestEnvironmentOwner(home) as owner:\n    " + action + "\n    os._exit(42)")
        return lease.read(self.test)

    def dead_session(self, pid='os.getpid()'):
        self.crash(f"""
with lease.guard(session):
    lease.create(session, token)
    launch = guest_session.begin_launch(home, token)
    pid = {pid}
    write_record(home / 'running.json', dict(token=token, launch=launch, pid=pid,
                                           identity=identity(pid), phase='ready'))
    write_record(home / ('stop-' + token + '.json'), dict(force=False))
    (session / 'draining').touch()
    os._exit(42)
""")
        return lease.read(self.session)

    def recover(self):
        with lease.guard(self.session):
            return guest_session.recover(self.config, self.home)

    def blocked(self):
        original = (self.test / 'owner.json').read_bytes()
        with self.assertRaises(FileExistsError), TestEnvironmentOwner(self.home):
            self.fail('An unverified lease was stolen')
        self.assertEqual((self.test / 'owner.json').read_bytes(), original)

    def test_dead_borrower_is_reclaimed_on_demand_only(self):
        previous = self.abandoned()
        self.assertIsNone(identity(previous['pid']))
        self.assertEqual(guest_registry.state(self.config), ('recovery-required', None))
        self.assertEqual(lease.owner_status(self.test), 'owner-exited')
        self.assertEqual(lease.read(self.test), previous)
        with TestEnvironmentOwner(self.home) as owner:
            self.assertNotEqual(owner.token, previous['token'])
            self.assertEqual(lease.owner_status(self.test), 'active')
            self.blocked()
        self.assertFalse(self.test.exists())
        self.assertTrue(self.test.with_suffix('.guard').is_file())
        self.assertEqual(guest_registry.state(self.config), ('stopped', None))

    def test_cleanup_failure_after_release_cannot_retain_a_nonexistent_lease(self):
        unlink = Path.unlink

        def fail_retired_file(path, *args, **kwargs):
            if path.parent.name.startswith('.released-'):
                raise PermissionError('file still open')
            return unlink(path, *args, **kwargs)

        with patch.object(Path, 'unlink', fail_retired_file), patch('sys.stderr') as diagnostics:
            with TestEnvironmentOwner(self.home) as owner:
                pass
            self.assertFalse(owner.lease_retained)
            self.assertFalse(self.test.exists())
            self.assertTrue(diagnostics.write.called)
        with TestEnvironmentOwner(self.home):
            pass

    def test_linux_preflight_and_recovery_probe_cannot_outlive_their_reservations(self):
        for probe in (False, True):
            with self.subTest(probe=probe):
                if probe:
                    self.abandoned(f"owner.bind_guest('{self.ready['token']}', 'tester')\n"
                                   "    owner.mark_work('native-staging')")
                # Replace only the network child. Its handle refers to this live
                # test process so the abandoned SSH identity remains verifiable.
                self.crash(f"""
import guest_reuse, test_environment, subprocess
from test_cli_lifecycle import CliSignalScope
from unittest.mock import Mock
guest = dict(state_dir=str(home), os='ubuntu', ssh_user='tester', access_key='fixture',
             ssh_port=2222, appium={{}})
guest_reuse.ready_record = lambda config, **kwargs: dict(token='b' * 32, phase='ready')
test_environment.guest_config = lambda profile: guest
os.environ.pop('TEST_ENV_LINUX_RUNTIME', None)
(home / 'known_hosts').touch()
def start(command, **kwargs):
    assert command[0] == 'ssh'
    child = Mock(pid={os.getpid()})
    child.communicate.side_effect = lambda **options: os._exit(42)
    return child
subprocess.Popen = start
with CliSignalScope() as cli:
    owner = TestEnvironmentOwner(cancellation=cli.cancellation)
    config = dict(environment={{}}, workspace=home, appium=dict(guest='fixture'))
    cli.execute(lambda: test_environment.run(config, ['unused'], owner))
""")
                previous = lease.read(self.test)
                self.assertEqual(previous['work']['child']['pid'], os.getpid())
                self.assertEqual(previous['work']['kind'], 'native-staging' if probe else 'idle')
                with patch.object(guest_reuse, 'ready_record', return_value=self.ready), \
                        patch.object(guest_recovery, '_probe', return_value=b'done') as remote, \
                        self.assertRaises(FileExistsError), TestEnvironmentOwner() as owner:
                    guest_reuse.reserve_guest(owner, self.config)
                remote.assert_not_called()
                (self.test / 'owner.json').unlink()
                self.test.rmdir()

    def test_cancellation_interrupts_read_only_recovery_without_claiming(self):
        self.check_cancelled_probe(complete=False)

    def test_cancellation_with_a_successful_reply_keeps_the_abandoned_record(self):
        self.check_cancelled_probe(complete=True)

    def check_cancelled_probe(self, complete):
        previous = self.abandoned(f"owner.bind_guest('{self.ready['token']}', 'tester')\n"
                                  "    owner.mark_work('native-staging')")
        (self.home / 'known_hosts').touch()
        config = {**self.config, 'access_key': 'fixture'}
        with CliSignalScope() as cli, patch.object(guest_reuse, 'ready_record', return_value=self.ready), \
                patch('subprocess.Popen') as start:
            child = start.return_value
            child.pid = os.getpid()
            child.returncode = 0
            child.poll.return_value = 0

            def interrupt(**kwargs):
                if child.communicate.call_count == 1:
                    signal.raise_signal(signal.SIGINT)
                    if not complete:
                        raise subprocess.TimeoutExpired('fixture', .1)
                return b'done', b''

            child.communicate.side_effect = interrupt
            owner = TestEnvironmentOwner(cancellation=cli.cancellation)

            def borrow():
                with owner:
                    guest_reuse.reserve_guest(owner, config)

            cli.execute(borrow)
            self.assertEqual(cli.result(owner).status, 130)
        self.assertEqual(child.communicate.call_count, 1)
        self.assertEqual(lease.read(self.test), previous)

    def test_process_death_during_publication_and_recovery_is_retryable(self):
        self.crash("with lease.guard(test):\n    lease.create(test, token)\n    os._exit(42)")
        self.assertEqual(lease.read(self.test)['phase'], 'preparing')
        self.crash("with lease.guard(test):\n    lease.abandoned(test)\n    os._exit(42)")
        with TestEnvironmentOwner(self.home):
            pass
        self.assertFalse(self.test.exists())

    def test_only_one_process_wins_recovery_even_if_owner_is_replaced(self):
        previous = self.abandoned()
        code = """
try:
    with TestEnvironmentOwner(home) as owner:
        print(owner.token, flush=True)
        sys.stdin.readline()
except FileExistsError:
    print('busy', flush=True)
"""
        contenders = []
        try:
            for _ in range(4):
                contenders.append(subprocess.Popen(self.command(code), cwd=SCRIPTS, stdin=subprocess.PIPE,
                                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
            with ThreadPoolExecutor(max_workers=4) as readers:
                answers = list(readers.map(lambda p: p.stdout.readline().strip(), contenders, timeout=15))
            self.assertEqual(answers.count('busy'), 3, answers)
            winner = lease.read(self.test)['token']
            self.assertNotEqual(winner, previous['token'])
            self.assertIn(winner, answers)
            self.blocked()
        finally:
            for process in contenders:
                try:
                    _, error = process.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()
                    raise
                self.assertEqual(process.returncode, 0, error)
        self.assertFalse(self.test.exists())

    def test_live_pid_scope_old_format_and_corrupt_records_are_preserved(self):
        original = self.abandoned()
        path = self.test / 'owner.json'
        (self.home / 'dedicated.json').write_text('{"scope":"other"}')
        with self.assertRaisesRegex(RuntimeError, 'Dedicated'), TestEnvironmentOwner(self.home):
            self.fail()
        self.assertEqual(lease.read(self.test), original)
        (self.home / 'dedicated.json').unlink()
        live = identity(os.getpid())
        for change in (dict(pid=os.getpid(), identity=live),
                       dict(pid=os.getpid(), identity=[live[0] + '.changed', live[1]]),
                       dict(identity=None), dict(pid=False), dict(version=True), dict(location='other'),
                       dict(token='../other'), dict(work=None), dict(phase='cleanup-uncertain'),
                       dict(work={'kind': 'idle', 'unrecognized': True})):
            with self.subTest(change=change):
                write_record(path, {**original, **change})
                self.blocked()
        write_record(path, {k: original[k] for k in ('pid', 'identity', 'phase', 'token')})
        self.blocked()
        path.write_text('not json')
        self.blocked()
        write_record(path, original)
        with patch.object(lease, 'process_start', side_effect=PermissionError()):
            self.blocked()

    def test_reused_pid_is_never_signalled(self):
        previous = self.abandoned()
        live = identity(os.getpid())
        other = int(live[1]) + 1
        write_record(self.test / 'owner.json', {**previous, 'pid': os.getpid(),
                     'identity': [live[0], other if os.name == 'nt' else str(other)]})
        with patch('process_identity.terminate') as signal, TestEnvironmentOwner(self.home):
            signal.assert_not_called()

    def test_unfinished_mutations_and_retention_are_not_idle(self):
        for action in ('with owner.guest_mutation(): os._exit(42)', 'owner.retain()', 'owner.callback(print)',
                       "owner.mark_work('appium')", "owner.mark_work('macos-desktop')"):
            with self.subTest(action=action):
                self.abandoned(action)
                self.blocked()
                with self.assertRaisesRegex(RuntimeError, 'lease'):
                    self.recover()
                (self.test / 'owner.json').unlink()
                self.test.rmdir()

    def test_release_after_verified_mutation_is_automatic(self):
        self.abandoned("with owner.guest_mutation(): pass")
        self.assertTrue(self.recover())
        self.assertFalse(self.test.exists())

    def test_transport_checks_local_children_before_using_a_completion_probe(self):
        previous = self.abandoned(f"with lease.watch_command(test, owner.token) as started: "
                                  f"started(type('Process', (), dict(pid={os.getpid()}))); os._exit(42)")
        self.assertEqual(previous['work']['child']['pid'], os.getpid())
        self.blocked()
        write_record(self.test / 'owner.json', {**previous, 'work': {'kind': 'idle', 'child': None}})
        self.blocked()
        child = {key: previous[key] for key in ('pid', 'identity')}
        write_record(self.test / 'owner.json', {**previous, 'work': {'kind': 'idle', 'child': child}})
        with TestEnvironmentOwner(self.home):
            pass
        self.assertFalse(self.test.exists())

    def test_transport_journals_real_child_before_wait_and_clears_after_exit(self):
        from test_guest_transport import GuestTransport
        transport = GuestTransport({**self.config, 'access_key': 'fixture'}, self.home)
        with TestEnvironmentOwner(self.home) as owner:
            owner.own_transport(transport)
            command = [sys.executable, '-B', '-c', 'print("ok")']
            communicate = subprocess.Popen.communicate

            def check(child, *args, **kwargs):
                work = lease.read(self.test)['work']
                self.assertEqual(work['child']['pid'], child.pid)
                return communicate(child, *args, **kwargs)

            with patch.object(subprocess.Popen, 'communicate', check):
                self.assertEqual(transport.run(command).strip(), b'ok')
            self.assertEqual(lease.read(self.test)['work'], {'kind': 'idle'})

    def test_dead_supervisor_and_dead_guest_retire_only_their_records(self):
        self.dead_session()
        self.abandoned()
        disk = self.home / 'disk.qcow2'
        disk.write_bytes(b'unmodified')
        self.assertTrue(self.recover())
        self.assertFalse(self.recover())
        self.assertEqual(disk.read_bytes(), b'unmodified')
        self.assertFalse(list(self.home.glob('stop-*.json')))
        self.assertEqual(guest_registry.state(self.config), ('stopped', None))

    def test_expired_scope_order_cannot_signal_a_guest_but_can_retire_with_its_dead_session(self):
        owner = self.dead_session()
        request = self.home / ('stop-' + owner['token'] + '.json')
        write_record(request, dict(force=True, scope=None, publisher='f' * 32))
        (self.home / 'dedicated.json').write_text('{"scope":"next"}')
        with self.assertRaisesRegex(RuntimeError, 'Dedicated'):
            self.recover()
        with patch.dict(os.environ, QEMU_GUEST_SCOPE='next'):
            self.assertTrue(self.recover())
        self.assertFalse(request.exists())
        self.assertEqual(guest_registry.state(self.config), ('stopped', None))

    def test_stop_can_finish_a_dead_session_without_sending_a_signal(self):
        self.dead_session()
        with patch.object(vm, 'load', return_value=self.config), patch.object(vm, 'terminate') as kill:
            vm.main(['stop', 'profile', '--force'])
            kill.assert_not_called()
        self.assertEqual(guest_registry.state(self.config), ('stopped', None))

    def publish_session(self):
        token = self.ready['token']
        lease.create(self.session, token)
        launch = guest_session.begin_launch(self.home, token)
        write_record(self.running, {**self.ready, 'launch': launch, 'pid': os.getpid(),
                                    'identity': identity(os.getpid())})

    def test_mismatched_supervisor_generation_cannot_certify_a_ready_guest(self):
        self.publish_session()
        self.assertEqual(guest_registry.state(self.config)[0], 'ready')
        guest_session.begin_launch(self.home, self.ready['token'])
        self.assertNotEqual(guest_registry.state(self.config)[0], 'ready')

    def test_crashed_stop_publisher_and_supervisor_share_the_publication_guard(self):
        self.publish_session()
        self.crash("""
import importlib.util
spec = importlib.util.spec_from_file_location('vm', 'guest-vm.py')
vm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vm)
vm.load = lambda profile: dict(state_dir=str(home))
def interrupt_stop(path, data):
    try:
        with lease.guard(home / 'stop.lock'):
            raise AssertionError('stop publication was not protected')
    except FileExistsError:
        pass
    write_record(path, data)
    os._exit(42)
vm.write_record = interrupt_stop
vm.main(['stop', 'fixture'])
""")
        self.assertEqual(len(list(self.home.glob('stop-*.json'))), 1)

        def finish_record(path, data):
            with self.assertRaises(FileExistsError), lease.guard(self.home / 'stop.lock'):
                self.fail('session cleanup could race a late stop')
            write_record(path, data)

        with lease.guard(self.session), patch.object(guest_session, 'write_record', finish_record):
            guest_session.finish(self.home, self.ready['token'])
        self.assertFalse(list(self.home.glob('stop-*.json')))
        self.assertTrue(self.recover())
        self.assertEqual(guest_registry.state(self.config), ('stopped', None))

    def test_recovery_survives_another_exit_after_running_record_was_removed(self):
        self.dead_session()
        with patch.object(lease, 'retire', side_effect=OSError('interrupted release')):
            with self.assertRaisesRegex(OSError, 'interrupted release'):
                self.recover()
        self.assertFalse(self.running.exists())
        self.assertTrue(self.recover())
        self.assertEqual(guest_registry.state(self.config), ('stopped', None))

    def test_preparing_can_be_recovered_but_unconfirmed_initialization_is_retained(self):
        self.crash("with lease.guard(session):\n    lease.create(session, token)\n    os._exit(42)")
        self.assertTrue(self.recover())
        self.crash("with lease.guard(session):\n    lease.create(session, token)\n"
                   "    guest_session.initializing(home, token)\n    os._exit(42)")
        with self.assertRaisesRegex(RuntimeError, 'initialization'):
            self.recover()
        self.assertTrue(self.session.is_dir())

    def test_live_orphan_and_interrupted_cold_boot_are_never_adopted(self):
        owner = self.dead_session(str(os.getpid()))
        before = self.running.read_bytes()
        with self.assertRaisesRegex(RuntimeError, 'QEMU'):
            self.recover()
        self.assertEqual(self.running.read_bytes(), before)
        self.assertEqual(lease.read(self.session), owner)
        old = json.loads(before)
        write_record(self.running, {**old, 'pid': owner['pid'], 'identity': owner['identity'], 'launch': 'a' * 32})
        with self.assertRaisesRegex(RuntimeError, 'QEMU'):
            self.recover()
        self.running.unlink()
        with self.assertRaisesRegex(RuntimeError, 'unconfirmed'):
            self.recover()
        self.assertEqual(lease.read(self.session), owner)

    def test_unrelated_stop_busy_endpoint_and_retained_test_prevent_session_recovery(self):
        owner = self.dead_session()
        other = self.home / 'stop-other.json'
        other.touch()
        with self.assertRaisesRegex(RuntimeError, 'stop'):
            self.recover()
        other.unlink()
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen()
            self.config['ssh_port'] = listener.getsockname()[1]
            with self.assertRaisesRegex(RuntimeError, 'endpoint'):
                self.recover()
        self.config['ssh_port'] = 0
        self.abandoned('owner.retain()')
        with self.assertRaisesRegex(RuntimeError, 'lease'):
            self.recover()
        self.assertEqual(lease.read(self.session), owner)
        self.assertTrue(self.running.is_file())

    def test_controlled_stop_recovers_a_crashed_idle_borrower(self):
        self.abandoned()
        with patch.object(vm, 'load', return_value=self.config), \
                patch.object(vm, 'state', return_value=('ready', self.ready)), \
                patch.object(vm, 'read_record', return_value=self.ready):
            vm.main(['stop', 'profile'])
        self.assertFalse(self.test.exists())
        self.assertTrue((self.home / ('stop-' + self.ready['token'] + '.json')).exists())

    def test_apt_probe_checks_marker_and_takes_both_locks_before_inventory(self):
        token = 'd' * 32
        for outcome in ('foreign', 'busy', 'audit', 'complete'):
            with self.subTest(outcome=outcome):
                fcntl = Mock(LOCK_SH=1, LOCK_NB=4)
                if outcome == 'busy':
                    fcntl.lockf.side_effect = [None, BlockingIOError()]
                marker = Mock(st_uid=1 if outcome == 'foreign' else 0, st_mode=stat.S_IFDIR | 0o700)
                output = io.BytesIO()
                results = [b'pending' if outcome == 'audit' else b'', b'inventory']
                with patch.dict(sys.modules, fcntl=fcntl), patch.object(sys, 'argv', ['probe', token]), \
                        patch('os.lstat', return_value=marker) as inspect, \
                        patch('subprocess.check_output', side_effect=results) as commands, \
                        patch.object(sys, 'stdout', Mock(buffer=output)):
                    def probe():
                        exec(guest_recovery.APT_CHECK, {'open': Mock()})
                    if outcome == 'complete':
                        probe()
                    else:
                        with self.assertRaises(BlockingIOError if outcome == 'busy' else SystemExit):
                            probe()
                inspect.assert_called_once_with('/run/qemu-guests-apt.' + token)
                self.assertEqual(fcntl.lockf.call_count, 0 if outcome == 'foreign' else 2)
                self.assertEqual(commands.call_count, {'audit': 1, 'complete': 2}.get(outcome, 0))
                self.assertEqual(output.getvalue(), b'inventory' if outcome == 'complete' else b'')

    @unittest.skipUnless(sys.platform == 'linux', 'Ubuntu shell and directory modes')
    def test_only_successful_package_commands_leave_private_markers(self):
        transport = Mock(target='tester@127.0.0.1')
        transport.ssh.return_value = ['ssh']
        transport.run.side_effect = [b'amd64', b'', b'Inst xclip (1.0 Ubuntu [amd64])', b'', b'',
                                     b'xclip\tamd64\tinstall ok installed\n']
        with TestEnvironmentOwner(self.home) as owner:
            ensure_packages(transport, ['xclip'], owner)
        args = shlex.split(transport.run.call_args_list[3].args[0][-1])
        commit = args[args.index('-c') + 1]
        remote = '/run/qemu-guests-apt.' + owner.token
        self.assertIn(remote, commit)
        script = commit.replace(remote, './done')
        marker = self.home / 'done'
        for command, success in [('false', False), ('true', True)]:
            result = subprocess.run(['/bin/sh', '-c', script, 'fixture', command], cwd=self.home, timeout=5)
            self.assertEqual(result.returncode == 0, success)
            self.assertEqual(marker.is_dir(), success)
        self.assertEqual(stat.S_IMODE(marker.stat().st_mode), 0o700)

    @unittest.skipUnless(sys.platform == 'linux', 'Ubuntu shell and filesystem checks')
    def test_native_shell_requires_completed_dispatch_and_successful_empty_unit_query(self):
        root = self.home / 'private'
        root.mkdir()
        token = 'd' * 32

        def check(kind, query='true'):
            script = guest_recovery.native_check(token, kind).replace('/tmp/qemu-test.' + token, './private')
            command = 'systemctl() { ' + query + '; }\n' + script
            result = subprocess.run(['/bin/sh', '-c', command], cwd=self.home, capture_output=True, timeout=5)
            return result.returncode == 0 and result.stdout == b'done'

        self.assertTrue(check('native-staging'))
        self.assertFalse(check('native'))
        (root / '.finished').mkdir()
        self.assertTrue(check('native'))
        self.assertFalse(check('native', 'printf active'))
        self.assertFalse(check('native', 'return 1'))
        self.assertFalse(check('native-cleanup'))
        (root / '.finished').rmdir()
        root.rmdir()
        self.assertTrue(check('native-cleanup'))

    def test_pending_order_cannot_grant_authority_or_retire_an_unrelated_lease(self):
        previous = self.abandoned()
        marker = self.home / 'dedicated.json'
        marker.write_text('{"scope":"next"}')
        request = self.home / ('stop-' + self.ready['token'] + '.json')
        with patch.dict(os.environ, QEMU_GUEST_SCOPE='next'):
            scope = lease.scope_id(self.home, issuing=True)
            for publisher in ('d' * 32, previous['token']):
                write_record(request, dict(force=True, scope=scope, publisher=publisher))
                with self.assertRaisesRegex(RuntimeError, 'stop request'):
                    self.recover()
                self.assertEqual(lease.read(self.test), previous)
            marker.write_text('{"scope":"another"}')
            with self.assertRaisesRegex(RuntimeError, 'Dedicated'):
                self.recover()
        self.assertEqual(lease.read(self.test), previous)
        self.assertTrue(request.exists())

    def test_apt_requires_verified_session_success_and_actual_inventory(self):
        self.abandoned(f"owner.bind_guest('{self.ready['token']}', 'tester')\n"
                       "    owner.mark_work('apt', packages=['xclip'])")
        verify = guest_reuse.completion_check(self.config)
        before = lease.read(self.test)
        with patch.object(guest_reuse, 'ready_record', return_value=self.ready), \
                patch.object(guest_recovery, '_probe') as probe:
            for result in [OSError('busy'), b'', b'xclip\tamd64\tinstall ok unpacked\n']:
                probe.side_effect = [result]
                with self.assertRaises(FileExistsError), TestEnvironmentOwner() as owner:
                    owner.acquire_lease(self.home, verify)
                self.assertEqual(lease.read(self.test), before)
            probe.side_effect = [b'xclip\tamd64\tinstall ok installed\n']
            with TestEnvironmentOwner() as owner:
                guest_reuse.reserve_guest(owner, self.config)
            command = probe.call_args.args[-1]
            self.assertIn('lock-frontend', command)
            self.assertIn('--audit', command)
            self.assertNotIn('apt-get', command)
        self.assertFalse(self.test.exists())

    def test_explicit_review_requires_the_original_scope_token_and_a_dead_owner(self):
        with TestEnvironmentOwner(self.home) as owner:
            with self.assertRaises(FileExistsError):
                guest_reconcile.recover(self.config, owner.token, confirmed=True)
        previous = self.abandoned("owner.retain()")
        token = previous['token']
        self.assertEqual(guest_reconcile.inspect(self.config)['lease'], token)
        with self.assertRaises(FileExistsError):
            guest_reconcile.recover(self.config, '1' * 32, confirmed=True)
        with self.assertRaises(RuntimeError):
            guest_reconcile.recover(self.config, token)
        write_record(self.home / 'dedicated.json', {'scope': 'review'})
        with self.assertRaises(lease.ScopeUnavailable):
            guest_reconcile.recover(self.config, token, confirmed=True)
        self.assertEqual(lease.read(self.test), previous)
        with patch.dict(os.environ, QEMU_GUEST_SCOPE='review'):
            guest_reconcile.recover(self.config, token, confirmed=True)
        self.assertFalse(self.test.exists())

    def test_native_exit_during_download_blocks_stop_until_verified_report_recovery(self):
        self.crash("""
import runpy, tempfile
tempfile.tempdir = str(home)
module = runpy.run_path(str(Path.cwd().parent / 'tests/test-native-test.py'))
native = module['native']
case = module['NativeTests']()
case.setUp()
case.home, case.lock = home, test
case.output = home / 'reports'
case.options[2] = str(case.output)
case.status = 17
case.ready.return_value = {'token': 'b' * 32, 'phase': 'ready'}
native.load.return_value.update(state_dir=str(home), ssh_user='tester')
def interrupt(command, **kwargs):
    if command[0] == 'scp' and command[-2].endswith('/junit.xml'):
        Path(command[-1]).write_bytes(b'<part')
        os._exit(42)
    return case.respond(command, **kwargs)
case.transport.run.side_effect = interrupt
native.main(case.options)
""")
        output = self.home / 'reports'
        self.assertTrue((output / 'stdout.log').is_file())
        self.assertFalse((output / 'junit.xml').exists())
        previous = lease.read(self.test)
        token = previous['token']
        self.assertEqual(previous['work']['reports'], ['junit.xml'])
        with patch.object(vm, 'state', return_value=('ready', self.ready)), \
                patch.object(vm, 'stop_legacy') as stop, self.assertRaises(FileExistsError):
            vm.stop(self.config, self.home, False)
        stop.assert_not_called()
        with self.assertRaises(ValueError):
            guest_reconcile.recover(self.config, token, confirmed=True)
        with self.assertRaises(ValueError):
            guest_reconcile.recover(self.config, token, self.home)
        files = {'stdout.log': b'out', 'stderr.log': b'err', 'junit.xml': b'<testsuite/>'}
        commands = []
        done = False
        corrupt = True
        lose_log = False

        def reply(command, **kwargs):
            commands.append(command[-1])
            if command[0] == 'scp':
                self.assertTrue(command[-2].endswith('/junit.xml'))
                if lose_log:
                    (output / 'stdout.log').unlink()
                Path(command[-1]).write_bytes(b'bad' if corrupt else files['junit.xml'])
                return b''
            line = command[-1]
            if line.startswith('if test -f '):
                return hashlib.sha256(files[line.split()[3].split('/')[-1]]).hexdigest().encode()
            if 'exit-code.txt' in line:
                return b'17'
            return b'done' if done else b''

        transport = Mock(target='guest')
        transport.ssh.return_value = ['ssh']
        transport.scp.return_value = ['scp']
        transport.run.side_effect = reply
        with patch.object(guest_reconcile, 'ready_record', return_value=self.ready), \
                patch.object(guest_reconcile, 'GuestTransport', return_value=transport):
            with self.assertRaisesRegex(RuntimeError, 'completion'):
                guest_reconcile.recover(self.config, token, output)
            done = True
            with self.assertRaisesRegex(RuntimeError, 'checksum'):
                guest_reconcile.recover(self.config, token, output)
            self.assertEqual(lease.read(self.test), previous)
            self.assertFalse((output / 'junit.xml').exists())
            self.assertFalse(any('rm -rf' in line for line in commands))
            corrupt = False
            lose_log = True
            with self.assertRaisesRegex(RuntimeError, 'results changed'):
                guest_reconcile.recover(self.config, token, output)
            self.assertFalse(any('rm -rf' in line for line in commands))
            self.assertEqual(lease.read(self.test), previous)
            (output / 'stdout.log').write_bytes(files['stdout.log'])
            result = guest_reconcile.recover(self.config, token, output)
        self.assertEqual(result['recovered_test_status'], 17)
        self.assertEqual((output / 'junit.xml').read_bytes(), files['junit.xml'])
        self.assertEqual(list(output.rglob('junit.xml')), [output / 'junit.xml'])
        self.assertFalse(list(output.glob('*.part')))
        self.assertFalse((output / 'recovery.json').exists())
        self.assertFalse(self.test.exists())
        self.assertEqual(sum('rm -rf' in line for line in commands), 1)

    def test_resume_cleanup_after_lost_request_or_reply_preserves_nonzero_test_result(self):
        for presence in (b'present', b'absent'):
            with self.subTest(presence=presence):
                record = self.abandoned("owner.bind_guest('b' * 32, 'tester')\n"
                                        "    owner.mark_work('native', reports=[], destination=lease.location(home/'out'))")
                output = self.home / 'out'
                token = record['token']
                transport = Mock(target='guest')
                transport.ssh.return_value = ['ssh']
                transport.scp.return_value = ['scp']
                removals = []
                code = b'17'
                log = b'log'

                def reply(command, **kwargs):
                    if command[0] == 'scp':
                        Path(command[-1]).write_bytes(b'log')
                        return b''
                    line = command[-1]
                    if line.startswith('if test -f '):
                        return hashlib.sha256(log).hexdigest().encode() if log else b''
                    if 'exit-code.txt' in line:
                        return code
                    if line.startswith('if test -e '):
                        return presence
                    if line.startswith('rm -rf'):
                        removals.append(line)
                        if len(removals) == 1:
                            raise RuntimeError('interrupted cleanup')
                    return b'done'

                transport.run.side_effect = reply
                with patch.object(guest_reconcile, 'ready_record', return_value=self.ready), \
                        patch.object(guest_reconcile, 'GuestTransport', return_value=transport):
                    with self.assertRaisesRegex(RuntimeError, 'interrupted cleanup'):
                        guest_reconcile.recover(self.config, token, output)
                    self.assertEqual(lease.read(self.test)['work']['kind'], 'native-cleanup')
                    self.assertTrue((output / 'recovery.json').is_file())
                    with self.assertRaises(ValueError):
                        guest_reconcile.recover(self.config, token, confirmed=True)
                    (output / 'stdout.log').write_bytes(b'changed')
                    with self.assertRaisesRegex(RuntimeError, 'results changed'):
                        guest_reconcile.recover(self.config, token, output)
                    if presence == b'present':
                        shutil.rmtree(output)
                        code = b'0'
                        with self.assertRaisesRegex(RuntimeError, 'results changed'):
                            guest_reconcile.recover(self.config, token, output)
                        self.assertFalse((output / 'exit-code.txt').exists())
                        code = b'17'
                        for log in (b'', b'different'):
                            with self.assertRaisesRegex(RuntimeError, 'results changed'):
                                guest_reconcile.recover(self.config, token, output)
                            self.assertFalse((output / 'stdout.log').exists())
                            self.assertFalse((output / 'missing-reports.json').exists())
                        log = b'log'
                    else:
                        (output / 'stdout.log').write_bytes(b'log')
                    result = guest_reconcile.recover(self.config, token, output)
                    self.assertEqual((output / 'stdout.log').read_bytes(), b'log')
                    self.assertEqual((output / 'exit-code.txt').read_bytes(), b'17\n')
                self.assertEqual(result['recovered_test_status'], 17)
                self.assertEqual(len(removals), 2 if presence == b'present' else 1)
                self.assertFalse((output / 'recovery.json').exists())
                self.assertFalse(self.test.exists())

    def test_confirmed_loss_requires_operator_decision_and_no_remaining_guest_files_or_unit(self):
        record = self.abandoned("owner.bind_guest('b' * 32, 'tester')\n"
                                "    owner.mark_work('native', reports=[], destination=lease.location(home/'lost'))")
        token = record['token']
        with patch.object(guest_reconcile, 'ready_record', return_value=self.ready), \
                patch.object(guest_reconcile, '_probe', return_value=b'') as check:
            with self.assertRaises(ValueError):
                guest_reconcile.recover(self.config, token, disposition='lost')
            with self.assertRaises(RuntimeError):
                guest_reconcile.recover(self.config, token, confirmed=True, disposition='lost')
            self.assertEqual(lease.read(self.test), record)
            check.return_value = b'done'
            result = guest_reconcile.recover(self.config, token, confirmed=True, disposition='lost')
        self.assertIsNone(result['recovered_test_status'])
        self.assertEqual(result['report_disposition'], 'lost')
        self.assertTrue((self.home / ('report-disposition-' + token + '.json')).is_file())
        self.assertFalse(self.test.exists())

    def test_recovery_diagnostics_do_not_replace_first_failure(self):
        from test_guest_transport import GuestTransport
        transport = GuestTransport(dict(self.config, access_key='fixture'), self.home / 'transport')
        for failure in (b'original', b'retry'):
            reply = subprocess.CompletedProcess(['ssh'], 1, b'', failure)
            with patch('subprocess.run', return_value=reply), self.assertRaises(RuntimeError) as raised:
                transport.run(['ssh'])
            path = self.home / str(raised.exception).split()[-1]
            self.assertEqual(path.read_bytes(), failure)
        self.assertEqual((self.home / 'transport-error.log').read_bytes(), b'original')
        self.assertEqual([p.read_bytes() for p in self.home.glob('.transport-error-*.log')], [b'retry'])

    def test_staging_needs_positive_completion_and_same_session_without_deleting_reports(self):
        previous = self.abandoned(f"owner.bind_guest('{self.ready['token']}', 'tester')\n"
                                  "    owner.mark_work('native-staging')")
        other = {**self.ready, 'token': 'c' * 32}
        with patch.object(guest_reuse, 'ready_record') as ready, patch.object(guest_recovery, '_probe') as probe:
            ready.return_value = other
            with self.assertRaises(FileExistsError), TestEnvironmentOwner() as owner:
                guest_reuse.reserve_guest(owner, self.config)
            probe.assert_not_called()
            ready.return_value = self.ready
            probe.return_value = b''
            with self.assertRaises(FileExistsError), TestEnvironmentOwner() as owner:
                guest_reuse.reserve_guest(owner, self.config)
            probe.return_value = b'done'
            ready.side_effect = [self.ready, other]
            with self.assertRaises(FileExistsError), TestEnvironmentOwner() as owner:
                guest_reuse.reserve_guest(owner, self.config)
            self.assertEqual(lease.read(self.test), previous)
            ready.side_effect = None
            with TestEnvironmentOwner() as owner:
                guest_reuse.reserve_guest(owner, self.config)
            command = probe.call_args.args[-1]
            self.assertIn('qemu-test-' + previous['token'] + '.service', command)
            self.assertIn('stat -c', command)
            self.assertNotIn('rm ', command)
            self.assertNotIn('stop ', command)


if __name__ == '__main__':
    unittest.main()
