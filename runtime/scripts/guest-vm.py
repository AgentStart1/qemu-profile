#!/usr/bin/env python3
"""Launch and manage independent work VMs on demand."""
import argparse
from contextlib import contextmanager
from enum import Enum, auto
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import uuid

from guest_config import check_launch_options, load, verify_inputs
from guest_hardware import check_drives, check_layout, hardware_arguments
import guest_lease
import guest_layers
import guest_machine as machine
from guest_machine import read as read_record
import guest_process
from guest_qmp import check_directory, endpoint, remove_endpoint
import guest_session
from guest_seed import prepare_seed
from guest_registry import check_available, register, state
from guest_reuse import (EndpointUnavailable, check_endpoints, check_idle, check_installation, check_registration,
                         check_scope, completion_check, installation_record, required_packages)
from guest_packages import ensure_packages
from test_cli_lifecycle import CliSignalScope
from test_environment_owner import TestEnvironmentOwner
from test_guest_transport import GuestTransport, known_hosts_option
from process_identity import identity, owns_listeners, process_target, terminate, write_record
from resource_ownership import Cancelled, defer_cancellation, signals


def alive(record):
    return identity(record['pid']) == record['identity']


def process_environment(config):
    if config.get('qemu_runtime') == 'reims-whpx':
        # The qualified Windows path presents through QMP; SDL is not qualified.
        return {**os.environ, 'REIMS_VGPU_WINDOW': '0'}
    return None


def arguments(config, home, installing, first_boot=True, launch=None):
    check_launch_options(config)
    hardware = hardware_arguments(config, home)
    channel = endpoint(home, launch or '0' * 32)  # A plan never creates a socket.
    command = [config.get('qemu', 'qemu-system-x86_64'), '-name', config['name'],
               '-m', str(config['memory']), '-smp', str(config['cpus']),
               *hardware, '-display', 'none',
               '-serial', 'file:' + str(home / 'console.log'), '-monitor', 'none',
               '-qmp', 'unix:' + str(channel).replace(',', ',,') + ',server=on,wait=off',
               *config['qemu_args']]
    if config['graphical'] or config['os'] == 'macos':
        command += ['-qmp', f'tcp:127.0.0.1:{config["qmp_port"]},server=on,wait=off']
    if installing:
        if config.get('install_reboots', 0):
            command += ['-no-reboot']
        seed = str(home / 'seed.iso').replace(',', ',,')
        if config.get('installer_iso'):
            media = config['installer_iso'].replace(',', ',,')
            if config['os'] == 'macos':
                # createinstallmedia/UDTO is a partitioned Apple disk image,
                # not ISO9660 optical media. OpenCore must remain the bootloader.
                command += ['-drive', f'file={media},format=raw,if=none,readonly=on,id=macos-installer',
                            '-device', 'usb-storage,drive=macos-installer', '-boot', 'order=c']
            else:
                # Later Windows installer reboots must select the disk.
                command += ['-drive', f'file={media},format=raw,media=cdrom,readonly=on,index=2',
                            '-boot', 'order=c,once=d' if first_boot else 'order=c']
        command += ['-drive', f'file={seed},format=raw,media=cdrom,readonly=on,index=3']
        command += [v.replace('{state}', str(home)).replace('{seed}', str(home / 'seed'))
                    for v in config['install_args']]
    elif (config['os'] == 'ubuntu' and (home / guest_layers.LAYER).is_file()
          and not (home / 'installed.json').exists()):
        # An Ubuntu clone only needs its own NoCloud identity, never the installer.
        seed = str(home / 'seed.iso').replace(',', ',,')
        command += ['-drive', f'file={seed},format=raw,media=cdrom,readonly=on,index=3']
    if installing or (home / guest_layers.BOOTSTRAP).exists() or (home / guest_layers.LAYER).exists():
        check_drives(command[1:], str(home / guest_layers.DISK), str(home / 'vars.fd'),
                     require_files=launch is not None)
    return command


def child_owns_listeners(child, ports):
    """A bounded probe timeout is inconclusive, never evidence of readiness."""
    try:
        return owns_listeners(child.pid, ports)
    except subprocess.TimeoutExpired:
        # The startup loop owns the overall deadline. No SSH action has begun.
        return False
    except OSError:
        # Linux may revoke access to /proc/PID/fd between poll() and the scan
        # during exit. Reap our child to prove exit, never infer it from errno.
        if child.poll() is None:
            raise
        return False


def acceptance(config, home):
    if config['acceptance']:
        return [v.replace('{state}', str(home)).replace('{ssh_port}', str(config['ssh_port']))
                for v in config['acceptance']]
    if config['os'] == 'macos':
        # Older packages always installed Appium and ignore arguments.
        remote = '/bin/bash /opt/qemu-guests/verify-macos.sh ' + ('1' if 'appium' in config else '0')
        if 'appium' not in config:
            remote = 'test -f /opt/qemu-guests/native-desktop && ' + remote
    elif config['os'] == 'ubuntu':
        checks = []
        if 'appium' not in config:
            checks.extend(['test "$(dpkg --print-architecture)" = amd64', '/usr/bin/python3 -I -B -V'])
        if ('appium' in config or config.get('qemu_runtime') == 'virgl-whpx'
                or (home / 'runtime-requirements.json').is_file()):
            checks.append('sudo python3 /opt/qemu-guests/verify.py')
        remote = ' && '.join(checks)
        if not (home / 'installed.json').exists():
            layer = home / guest_layers.LAYER
            if layer.exists():
                instance = json.loads(layer.read_text(encoding='utf-8')).get('instance', '')
                if not re.fullmatch('[0-9a-f]{32}', instance):
                    raise ValueError('Missing Ubuntu clone identity')
                remote = f'test "$(cloud-init query v1.instance_id)" = {instance} && ' + remote
            remote = ('status=$(sudo cloud-init status --format=json) && printf \'%s\' "$status" | '
                      'python3 -c "import json,sys; sys.exit(json.load(sys.stdin)[\'status\'] != \'done\')" && '
                      + remote)
    else:
        remote = 'powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:/ProgramData/qemu-guests/verify.ps1'
    policy = 'yes' if (home / 'known_hosts').is_file() else 'accept-new'
    return ['ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=' + policy,
            '-o', known_hosts_option(home / 'known_hosts'), '-o', 'ConnectTimeout=3',
            '-i', config['access_key'], '-p', str(config['ssh_port']),
            config['ssh_user'] + '@127.0.0.1', remote]


def acceptance_passed(config, home):
    # Only the read-only acceptance probe may time out and be retried.
    with open(home / 'acceptance.log', 'ab') as log:
        try:
            return subprocess.run(acceptance(config, home), stdout=log, stderr=log, timeout=15).returncode == 0
        except subprocess.TimeoutExpired:
            return False


def runtime_checks(config, home):
    packages = config.get('packages', ())
    if 'runtime_requirements' in config:
        from initialization_snapshot import record_for
        packages = (*packages, *required_packages(home, record_for(config), config['os']))
    return packages


def reserve_if_idle(owner, home, verify=None):
    try:
        owner.acquire_lease(home, verify)
    except (FileExistsError, guest_lease.ScopeUnavailable):
        if owner.path is not None:
            raise  # Failure publishing our own reservation, not contention.
        return False
    return True


def prepare_runtime(config, home, packages, owner, record):
    """Return zero on success or one for contention before any SSH work."""
    if not (home / 'known_hosts').is_file():
        raise RuntimeError('Cannot prepare runtime without a pinned SSH host key')
    with owner:
        if not reserve_if_idle(owner, home) or any(home.glob('stop-*.json')):
            return 1
        machine.require_current(home, record)
        owner.bind_guest(machine.session_id(record), config['ssh_user'])
        transport = GuestTransport(config, home / 'session')
        owner.own_transport(transport)
        ensure_packages(transport, packages, owner)
        return 0


@contextmanager
def finish_startup():
    """Complete teardown without letting a later signal replace an accepted cancellation."""
    original = sys.exc_info()[1]
    try:
        with defer_cancellation():
            yield
    except Cancelled:
        if not isinstance(original, Cancelled):
            raise


def recovery_notice(message):
    try:
        print(message, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass  # A closed diagnostic pipe must not invalidate the handoff.


def initialize(config, home):
    verify_inputs(config)
    if config['os'] == 'windows':
        from windows_image import editions, select
        config = {**config, 'windows_image': select(editions(config['installer_iso']),
                  config.get('windows_image', 'Windows 10 Pro'), config['graphical'])}
    if any(os.path.lexists(home / name) for name in (guest_layers.LAYER, guest_layers.PENDING, guest_layers.BOOTSTRAP,
                                                 'disk.qcow2', 'seed', 'seed.iso', 'installation.json',
                                                 'installed.json', 'runtime-requirements.json')):
        raise ValueError('Installation state already exists; inspect before resuming with run')
    image_tool = config.get('qemu_img', 'qemu-img')
    if config.get('base_image'):
        subprocess.run([image_tool, 'convert', '-O', 'qcow2', config['base_image'], str(home / 'disk.qcow2')], check=True)
        subprocess.run([image_tool, 'resize', str(home / 'disk.qcow2'), config['disk_size']], check=True)
    else:
        subprocess.run([image_tool, 'create', '-f', 'qcow2', str(home / 'disk.qcow2'), config['disk_size']], check=True)
    prepare_seed(config, home / 'seed')
    from initialization_snapshot import record_for
    initialization = record_for(config)
    if initialization is not None:
        write_record(home / 'runtime-requirements.json', initialization)
    write_record(home / guest_layers.BOOTSTRAP, {'disk': guest_layers.fingerprint(home / 'disk.qcow2')[:2]})
    write_record(home / 'installation.json', installation_record(config, initialization))


def private_home(home, *, exclusive=False):
    """Restrict a newly created state directory before staging private seed files."""
    home.parent.mkdir(parents=True, exist_ok=True)
    try:
        home.mkdir(mode=0o700)
    except FileExistsError:
        if exclusive:
            raise
        return  # Existing state belongs to its operator; never rewrite its ACL.
    if os.name == 'nt':
        try:
            output = subprocess.check_output(['whoami', '/user', '/fo', 'csv', '/nh'])
            sid = re.search(rb'S-1-5-[0-9-]+', output)
            if sid is None:
                raise RuntimeError('Cannot identify Windows account for private state ACL')
            subprocess.run(['icacls', str(home), '/inheritance:r', '/grant:r',
                            '*' + sid.group().decode() + ':(OI)(CI)F',
                            '*S-1-5-18:(OI)(CI)F', '*S-1-5-32-544:(OI)(CI)F'],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            home.rmdir()  # Only our still-empty directory; no seed has been written.
            raise


def launch(config, home, installing, prepare=None):
    """Hold the launch guard only through preparation, acceptance and handoff."""
    check_launch_options(config)
    installer = installing or not ((home / 'installed.json').exists() or (home / guest_layers.LAYER).exists())
    if installing:
        check_available(config, home, clone=False, new=True)
    if installing or (home / guest_layers.BOOTSTRAP).exists() or (home / guest_layers.LAYER).exists():
        check_layout(config, installing=installer)
    machine.runtime(config, installing=installer, require_files=True)
    with defer_cancellation():
        private_home(home)
    with guest_lease.guard(home / guest_lease.SESSION):
        with defer_cancellation():
            guest_session.recover(config, home)
        if prepare:
            config = prepare(config)
            # Building a runtime can take minutes. Recheck all admission evidence.
            with defer_cancellation():
                guest_session.recover(config, home)
        if not installing:
            guest_layers.finish_install(config, home)
        Startup(config, home).run(installing)


class StartupCleanup(Enum):
    ROLLBACK = auto()
    PRESERVE = auto()
    HANDED_OFF = auto()


class Startup:
    """The launcher can roll back its child only until the ready record commits."""

    def __init__(self, config, home):
        self.config = config
        self.home = home
        self.token = uuid.uuid4().hex
        self.child = self.record = self.runtime_owner = None
        self.pending_launch = None
        self.cleanup = StartupCleanup.ROLLBACK

    def run(self, installing):
        acquired = False
        try:
            with defer_cancellation():
                guest_lease.create(self.home / guest_lease.SESSION, self.token)
                acquired = True
            check_registration(self.config, self.home)
            check_endpoints(self.config)
            packages = ()
            layer = None
            if installing:
                guest_session.initializing(self.home, self.token)
                initialize(self.config, self.home)
            else:
                check_installation(self.config, self.home)
                layer = guest_layers.check_disk(self.config, self.home)
                if ((self.home / 'installed.json').exists() and not self.config['acceptance']
                        and not (self.home / 'known_hosts').is_file()):
                    raise ValueError('Missing pinned host key for installed guest. Inspect before reconnecting')
                packages = runtime_checks(self.config, self.home)
            self.clone = bool(layer and layer['mode'] == 'clone')
            self.first_acceptance = not (self.home / 'installed.json').exists()
            self.boot_install = self.first_acceptance and not layer
            self.boot(first_boot=installing)
            self.wait_for_acceptance(packages)
        finally:
            if acquired and self.cleanup != StartupCleanup.HANDED_OFF:
                with finish_startup():
                    self.rollback()

    def boot(self, first_boot):
        with guest_session.launch_slot(self.home, self.token, self.record) as launch_id:
            if launch_id is None:
                raise RuntimeError('Guest stopped during installation')
            channel = endpoint(self.home, launch_id)
            # Never trust an inherited or pre-existing Windows socket ACL.
            private_home(channel.parent, exclusive=True)
            self.pending_launch = launch_id
            check_directory(channel.parent)
            if os.path.lexists(channel):
                raise RuntimeError('Unexpected existing QMP socket')
            if self.record is None:
                register(self.config, self.home, clone=self.clone)
            command = arguments(self.config, self.home, self.boot_install, first_boot, launch_id)
            capabilities = machine.runtime(self.config, installing=self.boot_install)
            with open(self.home / 'qemu.log', 'ab') as log:
                check_scope(self.home)
                self.child = guest_process.spawn(command, log, process_environment(self.config))
                self.record = None
            native = identity(self.child.pid)
            if native is None:
                raise RuntimeError('QEMU exited during launch. See qemu.log')
            record = machine.launched(self.config, self.home, self.token, launch_id, self.child.pid, native,
                                      capabilities=capabilities)
            write_record(self.home / 'running.json', record)
            self.record = record
            self.pending_launch = None

    def wait_for_acceptance(self, packages):
        deadline = time.monotonic() + self.config['timeout']
        driver = None
        if self.config['os'] == 'macos' and self.boot_install:
            from macos_install import RecoveryInstaller
            driver = RecoveryInstaller(self.config, self.home, self.record)
        reboots = 0
        next_probe = 0
        accepted = False
        while time.monotonic() < deadline:
            check_scope(self.home)
            if read_record(self.home) != self.record:
                raise RuntimeError('Guest stopped or changed during startup')
            if self.child.poll() is not None:
                if (accepted or self.child.returncode or not self.boot_install
                        or reboots >= self.config.get('install_reboots', 0)):
                    raise RuntimeError('QEMU exited before acceptance. Inspect qemu.log')
                # Retry only a clean installer shutdown, always disk-first.
                self.boot(first_boot=False)
                reboots += 1
                next_probe = 0
                continue
            if time.monotonic() >= next_probe:
                next_probe = time.monotonic() + 3
                if not accepted and self.monitor_ready():
                    if driver is not None:
                        driver.tick()
                    if child_owns_listeners(self.child, {self.config['ssh_port']}) and self.accept():
                        if packages and not self.runtime(packages):
                            continue
                        accepted = True
                        self.cleanup = StartupCleanup.PRESERVE
                if accepted and self.monitor_ready() and self.commit():
                    return
            time.sleep(.2)
        raise RuntimeError('Guest readiness timed out. Installation is retained for run/resume')

    def accept(self):
        check_scope(self.home)
        try:
            machine.require_current(self.home, self.record)
        except (RuntimeError, OSError):
            # A clean installer exit can race the listener scan. Only the
            # exact child's exit returns control to the cold-boot policy.
            if self.child.poll() is None or read_record(self.home) != self.record:
                raise
            return False
        return (acceptance_passed(self.config, self.home)
                and self.child.poll() is None and alive(self.record))

    def monitor_ready(self):
        try:
            return machine.running(self.home, self.record)
        except (ValueError, OSError, RuntimeError):
            # Retry the read-only probe within the original deadline, including
            # after successful acceptance. Never replay the accepted operations.
            return False

    def runtime(self, packages):
        with CliSignalScope() as cli:
            self.runtime_owner = TestEnvironmentOwner(cancellation=cli.cancellation)
            cli.execute(lambda: prepare_runtime(self.config, self.home, packages, self.runtime_owner, self.record))
            outcome = cli.result(self.runtime_owner)
        if outcome.error is None:
            return not outcome.status
        if not self.runtime_owner.lease_retained and not isinstance(outcome.error, Cancelled):
            # Request graceful shutdown once. Never wait indefinitely or force after a failed ACPI attempt.
            self.cleanup = StartupCleanup.PRESERVE
            try:
                with guest_session.startup_action(self.home, self.record) as admitted:
                    if not admitted:
                        raise RuntimeError('Guest lease in use')
                    machine.powerdown(self.home, self.record)
            except (OSError, RuntimeError, ValueError):
                recovery_notice('Runtime failed. Check guest status before explicit shutdown.')
        raise outcome.error

    def commit(self):
        with guest_session.startup_action(self.home, self.record) as admitted:
            if not admitted:
                return False
            with defer_cancellation():
                ready = {**self.record, 'phase': 'ready'}
                if self.first_acceptance:
                    write_record(self.home / 'installed.json', {'os': self.config['os']})
                write_record(self.home / 'running.json', ready)
                self.cleanup = StartupCleanup.HANDED_OFF
                guest_session.release_launcher(self.home, ready)
        print('Guest ready. QEMU is running independently.', flush=True)
        print(json.dumps({'launch': ready['launch']}), flush=True)
        return True

    def rollback(self):
        if self.child is not None:
            if self.child.poll() is None:
                if not self.record:
                    self.child.kill()
                elif not self.abort_boot():
                    return
            self.child.wait(timeout=15)
        if self.pending_launch:
            remove_endpoint(self.home, self.pending_launch)
        guest_session.finish_rollback(self.config, self.home, self.token, self.record)

    def abort_boot(self):
        """No waiting for a borrower, and no implicit stop across uncertain mutations."""
        test = self.home / guest_lease.TEST
        try:
            with guest_lease.guard(test):
                current = read_record(self.home)
                if current == {**self.record, 'phase': 'stopping'}:
                    guest_session.release_launcher(self.home, current)
                    return False
                if self.runtime_owner is not None and self.runtime_owner.lease_retained:
                    recovery_notice('Runtime lease retained. Verify APT and dpkg before stopping the guest.')
                    machine.require_current(self.home, self.record)
                    uncertain = {**self.record, 'phase': 'runtime-uncertain'}
                    write_record(self.home / 'running.json', uncertain)
                    guest_session.release_launcher(self.home, uncertain)
                    return False
                if self.cleanup == StartupCleanup.PRESERVE:
                    guest_session.release_launcher(self.home, self.record)
                    return False
                if any(self.home.glob('stop-*.json')):
                    raise RuntimeError('Unverified legacy stop order. Preserve guest for inspection')
                guest_lease.recover_test(test)
                if current is not None and current != self.record:
                    raise RuntimeError('Guest ownership changed')
                guest_lease.check_scope(self.home)
                terminate(self.record)
                return True
        except (OSError, ValueError, RuntimeError):
            recovery_notice('Startup could not safely finish. Inspect status and use an authorized stop.')
            # Relinquish only our launcher reservation. The unaccepted native
            # record stays non-borrowable, even if the CLI process is reused.
            try:
                guest_session.release_launcher(self.home, self.record)
            except (OSError, ValueError, RuntimeError):
                recovery_notice('Launch evidence retained for recovery.')
            return False


def stop_legacy(home, config, phase, record, owner, force):
    """Only a pre-upgrade supervisor consumes stop requests."""
    current_phase, current = state(config)
    if current != record or current_phase != phase:
        raise RuntimeError('Guest ownership or state changed. Refusing stop')
    request = home / ('stop-' + record['token'] + '.json')
    write_record(request, {'force': force, 'publisher': owner.token,
                           'scope': guest_lease.scope_id(home, issuing=True)})
    published = read_record(home)
    if published is None or published['token'] != record['token']:
        request.unlink(missing_ok=True)


STOP_TIMEOUT = 60


@contextmanager
def stop_owner(config, home, record=None):
    with TestEnvironmentOwner() as owner:
        check = (lambda: machine.require_current(home, record)) if record is not None else None
        owner.acquire_lease(home, completion_check(config), check_current=check)
        with guest_lease.guard(home / guest_lease.STOP):
            yield owner


def wait_after_force(target, home, record, deadline):
    """Keep the Linux TERM grace period and recheck authorization before KILL."""
    remaining = max(0, deadline - time.monotonic())
    if target.kill is None:
        return target.wait(remaining)
    if target.wait(min(10, remaining)):
        return True
    with guest_lease.guard(home / guest_lease.TEST), guest_lease.guard(home / guest_lease.STOP):
        if guest_lease.retired_process(record):
            return True
        check_idle(home)
        if read_record(home) != {**record, 'phase': 'stopping'}:
            raise RuntimeError('Guest changed during forced shutdown')
        if time.monotonic() >= deadline:
            return False
        target.kill()
    return target.wait(max(0, deadline - time.monotonic()))


def finish_stop(config, home, record, deadline):
    """Only reclaim the launch whose exit was confirmed, even if another launcher raced us."""
    stopping = {**record, 'phase': 'stopping'}
    while True:
        try:
            with guest_lease.guard(home / guest_lease.SESSION):
                if read_record(home) == stopping:
                    guest_session.recover(config, home, deadline=deadline)
            break
        except EndpointUnavailable as error:
            remaining = deadline - time.monotonic() if deadline is not None else 0
            if remaining > 0 and error.may_be_draining(stopping):
                # No locks while waiting. Revalidate the launch and all ports on each attempt.
                time.sleep(min(.1, remaining))
                if time.monotonic() < deadline:
                    continue
            raise RuntimeError(f'Guest exited but cleanup is pending. {error}') from error
        except FileExistsError:
            if deadline is not None and read_record(home) == stopping:
                raise RuntimeError('Guest exited but cleanup is pending. Retry stop before leaving this host') from None
            break
    print('Guest exited.')


def stop(config, home, force, wait=False, *, expected_launch=None):
    check_scope(home)
    # Avoid opening a second monitor connection before dispatch. In particular,
    # force only needs the peer identity, even when QMP is unresponsive.
    record = read_record(home)
    if expected_launch is not None and (not isinstance(record, dict) or 'version' not in record
                                        or record.get('launch') != expected_launch):
        raise RuntimeError('Requested launch is no longer current. No stop signal was sent')
    if isinstance(record, dict) and 'version' in record:
        machine.validate(home, record)
        phase = record['phase']
        if guest_lease.retired_process(record):
            if wait and phase == 'stopping':
                # A previous wait may have lost the race to an unrelated listener.
                # Retry cleanup for this launch without sending another signal.
                return finish_stop(config, home, record, time.monotonic() + STOP_TIMEOUT)
            phase, record = 'stopped', None
    else:
        phase, record = state(config)
    if record is None:
        if expected_launch is not None:
            raise RuntimeError('Requested launch has exited. No stop signal was sent')
        if phase in ('recovery-required', 'stopped') and home.is_dir():
            with guest_lease.guard(home / guest_lease.SESSION):
                if guest_session.recover(config, home):
                    print('Recovered abandoned guest reservation. No stop signal was sent.')
                    return
        raise RuntimeError('No verified running guest. Inspect status before recovery')
    if 'version' not in record:
        if phase not in {'booting', 'ready', 'paused', 'stopping', 'runtime-uncertain'}:
            raise RuntimeError('Unverified legacy guest. Inspect retained state')
        if wait:
            raise RuntimeError('Use stop without --wait for a legacy supervisor')
        with stop_owner(config, home) as owner, defer_cancellation():
            stop_legacy(home, config, phase, record, owner, force)
        print('Stop requested from the original supervisor.')
        return

    with process_target(record, force=force) as target:
        if target is None:
            raise RuntimeError('Guest exited before stop dispatch. Check status before recovery')
        with stop_owner(config, home, record):
            machine.powerdown(home, record, terminate=target.terminate)
        deadline = time.monotonic() + STOP_TIMEOUT if wait else None
        if force:
            # Without --wait keep the previous 10s termination and 5s final wait budget.
            exited = wait_after_force(target, home, record, deadline if wait else time.monotonic() + 15)
        else:
            exited = target.wait(STOP_TIMEOUT if wait else 0)
        if not exited:
            if wait or force:
                raise RuntimeError('Guest exit not confirmed. Inspect status before retrying')
            print('ACPI shutdown requested. Check status or use stop --force if needed.')
            return
    finish_stop(config, home, record, deadline)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['install', 'run', 'stop', 'status', 'plan', 'recover', 'clone'])
    parser.add_argument('profile', type=Path)
    parser.add_argument('--force', action='store_true', help='force stop the owned guest process')
    parser.add_argument('--wait', action='store_true', help='wait up to 60 seconds for guest exit and cleanup')
    parser.add_argument('--if-launch', help='stop only the launch returned by this run or install')
    parser.add_argument('--lease', help='recover the exact lease returned by read-only recover')
    parser.add_argument('--output-dir', type=Path, help='original native test output for report recovery')
    parser.add_argument('--confirm-clean', action='store_true', help='operator verified remote cleanup out of band')
    parser.add_argument('--report-disposition', choices=['archived', 'lost'],
                        help='explicit operator decision after out-of-band recovery or irrecoverable report loss')
    parser.add_argument('--template', type=Path, help='reviewed template directory for clone')
    parser.add_argument('--specialize', type=Path, help='reviewed offline Python clone provisioning adapter')
    parser.add_argument('--requirements', type=Path, help='Portable project desktop runtime requirements')
    parser.add_argument('--package', action='append', default=[], help='Ubuntu binary runtime package for run (repeatable)')
    args = parser.parse_args(argv)
    if (args.specialize or args.template) and args.action != 'clone':
        raise ValueError('Use --template and --specialize only with clone')
    if args.force and args.action != 'stop':
        raise ValueError('--force requires stop')
    if args.lease is not None and (args.action != 'recover' or not re.fullmatch('[0-9a-f]{32}', args.lease)):
        raise ValueError('--lease requires recover and the original lease ID')
    if (args.output_dir or args.confirm_clean) and not args.lease:
        raise ValueError('Explicit recovery requires --lease')
    if args.report_disposition and not args.confirm_clean:
        raise ValueError('Report disposition requires --confirm-clean')
    if args.wait and args.action != 'stop':
        raise ValueError('--wait requires stop')
    if args.if_launch is not None and (args.action != 'stop' or not re.fullmatch('[0-9a-f]{32}', args.if_launch)):
        raise ValueError('--if-launch requires stop and the original launch ID')
    config = load(args.profile)
    home = Path(config['state_dir'])
    if args.action == 'clone':
        from guest_clone import clone
        if args.package or args.requirements:
            raise ValueError('Cloning preserves the template runtime requirements')
        check_launch_options(config)
        record = clone(config, args.template, args.specialize, private_home)
        print(json.dumps({'mode': record['mode'], 'base': record['base'], 'sha256': record['sha256']}))
        return
    if args.action == 'recover':
        from guest_reconcile import inspect, recover
        if args.package or args.requirements:
            raise ValueError('Recovery never installs packages or prepares runtimes')
        result = (inspect(config) if not args.lease else
                  recover(config, args.lease, args.output_dir, confirmed=args.confirm_clean,
                          disposition=args.report_disposition))
        print(json.dumps(result))
        return
    if args.package:
        if args.action != 'run' or config['os'] != 'ubuntu':
            raise ValueError('--package requires run and Ubuntu')
        config['packages'] = args.package
    if args.requirements:
        from test_requirements import apply
        config = apply(config, args.requirements)
        if args.action == 'run':
            # Early diagnostic before preparing any runtime. Check again under session.lock.
            runtime_checks(config, home)
    if args.action == 'plan':
        from whpx_runtime import prepare
        config = prepare(config, build_runtime=False)
        installing = not ((home / 'installed.json').exists() or (home / guest_layers.LAYER).exists())
        machine.runtime(config, installing=installing)
        print(json.dumps(arguments(config, home, installing), indent=2))
        return
    if args.action == 'status':
        phase, record = state(config)
        print(json.dumps({'name': config['name'], 'phase': phase,
                          'launch': record.get('launch') if record and 'version' in record else None,
                          'runtime': record.get('runtime') if record else None,
                          'disk_layer': ('pending' if (home / guest_layers.PENDING).exists() else
                                         'managed' if (home / guest_layers.LAYER).exists() else 'unrecorded'),
                          'pid': record['pid'] if record else None,
                          'dedicated': (home / 'dedicated.json').exists(),
                          'draining': (home / 'session.lock/draining').exists(),
                          'launcher_owner': guest_lease.owner_status(home / guest_lease.SESSION),
                          'test_owner': guest_lease.owner_status(home / guest_lease.TEST),
                          'test_lease': (home / guest_lease.TEST).exists()}))
        return
    if args.action == 'stop':
        stop(config, home, args.force, args.wait, expected_launch=args.if_launch)
        return
    if args.action == 'run' and not home.is_dir():
        raise ValueError('No initialized disk; run install first')
    from whpx_runtime import prepare
    def cancel(number, _frame):
        raise Cancelled(number)
    for number in signals():
        signal.signal(number, cancel)
    launch(config, home, args.action == 'install', prepare)


if __name__ == '__main__':
    try:
        main()
    except Cancelled as error:
        sys.exit(error.status)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f'Guest operation failed: {error}', file=sys.stderr)
        sys.exit(1)
