"""Inspect one retained reservation or finish that exact handoff under its original guard."""
import json
from pathlib import Path
import shlex

import guest_lease as lease
import guest_machine as machine
from guest_recovery import APT_CHECK, native_check, _probe
from guest_registry import registered
from guest_reports import collect, manifest, verify_delivery
from guest_reuse import check_endpoints, completion_check, ready_record
from process_identity import write_record
from resource_ownership import defer_cancellation
from test_guest_transport import GuestTransport


def inspect(config):
    home = Path(config['state_dir'])
    lease.check_scope(home)
    path = home / lease.TEST
    status = lease.owner_status(path)
    if status in ('absent', 'unknown'):
        return {'owner': status}
    record = lease.checked_owner(path)
    work = record['work']
    return {'owner': status, 'lease': record['token'], 'operation': work['kind'],
            'reports_pending': work['kind'] == 'native', 'output_required': 'destination' in work,
            'child_recorded': 'child' in work}


def _reports(config, path, record, work, output):
    token = record['token']
    delivered = work['kind'] == 'native-cleanup'
    fields = {'kind', 'session', 'user', 'destination', 'reports'}
    if delivered:
        fields.update({'status', 'files'})
    if (config['os'] != 'ubuntu' or work.get('user') != config.get('ssh_user')
            or set(work) != fields
            or not isinstance(work['reports'], list) or output is None):
        raise ValueError('Native reports require the original --output-dir and manifest')
    output = output.resolve()
    plan = manifest(token, output, work['reports'])
    recovery = output / 'recovery.json'
    if (work['destination'] != plan['destination'] or recovery.is_symlink()
            or recovery.exists() and json.loads(recovery.read_text(encoding='utf-8')) != plan):
        raise ValueError('Recovery manifest or output directory changed')
    session = ready_record(config, recovery=True)
    if machine.session_id(session) != work['session']:
        raise RuntimeError('Native test session changed')
    output.mkdir(mode=0o700, exist_ok=True)
    if not recovery.exists():
        write_record(recovery, plan)
    transport = GuestTransport(config, output / 'transport')
    transport.reservation = (path, token)

    def verify():
        if ready_record(config, recovery=True) != session or lease.read(path) != current:
            raise RuntimeError('Guest or reservation changed during report recovery')

    def shell(command):
        verify()
        return transport.run([*transport.ssh(), transport.target, command], timeout=30).strip()

    current = record
    root = plan['directory']
    try:
        present = b'present'
        complete = delivered and verify_delivery(output, plan, work, allow_lost=True)
        if delivered:
            # A lost deletion reply differs from an operation that never reached the guest.
            present = shell(f'if test -e {root}; then printf present; else printf absent; fi')
            if present not in (b'present', b'absent'):
                raise RuntimeError('Unconfirmed remote directory status')
        if present == b'present':
            # A committed receipt proves completion even if partial deletion took
            # .finished. Still require the same private directory and an idle unit.
            if shell(native_check(token, 'native-staging' if complete else 'native')) != b'done':
                raise RuntimeError('Cannot confirm original test completion')
            if not complete:
                status = shell(f'test -f {root}/exit-code.txt && ! test -L {root}/exit-code.txt && cat {root}/exit-code.txt')
                receipt = collect(output, plan, status, transport, shell, verify, original=work if delivered else None)
                if delivered and any(work[key] != value for key, value in receipt.items()):
                    raise RuntimeError('Collected results changed before cleanup')
                verify()
                current = {**record, 'work': {**work, 'kind': 'native-cleanup', **receipt}}
                write_record(path / 'owner.json', current)
            verify_delivery(output, plan, current['work'])
            shell(f'rm -rf -- {root}')
        elif not complete:
            raise RuntimeError('Collected results changed after remote cleanup')
        if shell(native_check(token, 'native-cleanup')) != b'done':
            raise RuntimeError('Cannot confirm remote cleanup')
        verify()
    finally:
        transport.close()
    recovery.unlink()
    return current, current['work']['status']


def _reviewed(config, home, work, token, disposition):
    # Only an operator who verified resources outside the tool may acknowledge
    # these cases. No generic unlock for unfinished automated report handoffs.
    if work['kind'] not in {'idle', 'appium', 'macos-desktop', 'external', 'mutation', 'native', 'native-staging', 'native-cleanup', 'apt'}:
        raise ValueError('This operation requires its completion probe')
    if (work['kind'] == 'native' or 'reports' in work or 'destination' in work) and not disposition:
        raise ValueError('Collect the pending reports before releasing this lease')
    if 'session' in work:
        stopped = machine.read(home)
        if stopped and 'version' in stopped and lease.retired_process(stopped):
            machine.validate(home, stopped)
            if machine.session_id(stopped) != work['session'] or work.get('user') != config.get('ssh_user'):
                raise RuntimeError('Reviewed guest session changed')
            check_endpoints(registered(home) or config)
            check_endpoints(stopped)
            if machine.read(home) != stopped:
                raise RuntimeError('Guest changed during review')
            return
        record = ready_record(config, recovery=True, startup_apt=work['kind'] == 'apt')
        if machine.session_id(record) != work['session'] or work.get('user') != config.get('ssh_user'):
            raise RuntimeError('Reviewed guest session changed')
        if work['kind'] == 'apt':
            # Confirm quiescence after a manually inspected failure, even if
            # there is no success marker. This is not proof of installation.
            command = shlex.join(['sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', APT_CHECK])
            if not _probe(config, token, command):
                raise RuntimeError('Cannot verify package database after manual cleanup')
        if work['kind'].startswith('native') and _probe(config, token, native_check(token, 'native-cleanup')) != b'done':
            raise RuntimeError('Native directory or service still present')
        if ready_record(config, recovery=True, startup_apt=work['kind'] == 'apt') != record:
            raise RuntimeError('Reviewed guest session changed')
    elif work['kind'] not in {'idle', 'external', 'mutation'}:
        raise ValueError('Unverified original guest session')


def recover(config, token, output=None, *, confirmed=False, disposition=None):
    home = Path(config['state_dir'])
    path = home / lease.TEST
    if not token:
        raise ValueError('Specify the exact retained lease')
    with lease.guard(path):
        record = lease.abandoned(path, expected=token)
        work = lease.work_after_child(record)
        result = None
        if any(home.glob('stop-*.json')):
            raise RuntimeError('Pending stop request; inspect before recovering')
        if output is not None and (confirmed or work['kind'] not in ('native', 'native-cleanup')):
            raise ValueError('Only pending native reports use --output-dir')
        if disposition is not None and (not confirmed or disposition not in ('archived', 'lost')
                                        or work['kind'] not in ('native', 'native-cleanup')):
            raise ValueError('Report disposition requires a manually verified native reservation')
        if confirmed:
            _reviewed(config, home, work, token, disposition)
            if disposition:
                write_record(home / f'report-disposition-{token}.json',
                             {'lease': token, 'session': work['session'], 'reports': disposition})
        elif work['kind'] == 'native' or work['kind'] == 'native-cleanup' and 'destination' in work:
            record, result = _reports(config, path, record, work, output)
        elif not (work == {'kind': 'idle'} and record['phase'] != 'cleanup-uncertain'
                  or completion_check(config)({**record, 'work': work})):
            raise RuntimeError('No verified completion; inspect the original work and retained evidence')
        with defer_cancellation():
            lease.check_scope(home)
            lease.retire(path, record)
        return {'lease_released': True, 'recovered_test_status': result, 'report_disposition': disposition}
