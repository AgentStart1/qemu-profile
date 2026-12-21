"""Serialize launch and recover confirmed exits without signalling unverified processes."""
from contextlib import ExitStack, contextmanager
import json
import re
import time
import uuid

import guest_lease as lease
import guest_machine as machine
from guest_qmp import remove_endpoint
from guest_registry import registered
from guest_reuse import check_endpoints, check_idle, check_registration
from process_identity import write_record
from resource_ownership import defer_cancellation


def _set_work(home, token, work):
    path = home / lease.SESSION
    owner = lease.read(path)
    if owner['token'] != token:
        raise RuntimeError('Session lease changed; inspect retained state')
    updated = {**owner, 'phase': 'active', 'work': work}
    write_record(path / 'owner.json', updated)
    return updated


def initializing(home, token):
    _set_work(home, token, {'kind': 'initializing'})


def begin_launch(home, token):
    # A cold boot reuses the session token. The previous PID cannot attest to
    # the next child in the gap between Popen and publication of running.json.
    lease.check_scope(home)
    launch = uuid.uuid4().hex
    _set_work(home, token, {'kind': 'qemu', 'launch': launch})
    return launch


@contextmanager
def startup_action(home, record):
    """Recheck admission after slow probes, excluding stop through the final write."""
    test = home / lease.TEST
    with ExitStack() as locks:
        try:
            locks.enter_context(lease.guard(test))
            lease.recover_test(test)
        except FileExistsError:
            yield False
            return
        check_idle(home)
        machine.require_current(home, record)
        yield True


@contextmanager
def launch_slot(home, token, previous=None):
    """Cover the final admission check through PID publication on every boot."""
    with lease.guard(home / lease.TEST), defer_cancellation():
        running = home / 'running.json'
        if previous is not None:
            current = machine.read(home)
            if current == {**previous, 'phase': 'stopping'} or (home / f'stop-{token}.json').exists():
                yield None
                return
            if current != previous:
                raise RuntimeError('Guest ownership changed before cold boot')
            remove_endpoint(home, previous['launch'])
        elif running.exists():
            raise RuntimeError('Guest ownership changed before launch. Inspect retained state')
        check_idle(home)
        yield begin_launch(home, token)


def _read_stop(request):
    """Validate old supervisor requests for cleanup only, never for execution."""
    order = json.loads(request.read_text())
    if not isinstance(order, dict) or type(order.get('force')) is not bool or request.is_symlink():
        raise ValueError('Invalid guest stop request')
    if set(order) == {'force'}:
        return order
    if (set(order) != {'force', 'publisher', 'scope'}
            or not isinstance(order['publisher'], str) or not re.fullmatch('[0-9a-f]{32}', order['publisher'])
            or order['scope'] is not None and (not isinstance(order['scope'], str)
                                               or not re.fullmatch('[0-9a-f]{64}', order['scope']))):
        raise ValueError('Invalid guest stop metadata')
    return order


def release_launcher(home, record):
    """The running record is now authoritative. Only retire this launch reservation."""
    owner = machine.launcher(home, record)
    if owner is None or machine.read(home) != record:
        raise RuntimeError('Guest launcher changed during handoff')
    lease.retire(home / lease.SESSION, owner)


def finish_rollback(config, home, token, launched):
    """The launcher owns SESSION. Serialize the last record read with stop dispatch."""
    with lease.mutex(home / lease.STOP, wait=True):
        current = machine.read(home)
        if launched is None or current == launched:
            return _finish(home, token)
        if current != {**launched, 'phase': 'stopping'} or current['session'] != token:
            raise RuntimeError('Guest changed during launch rollback')
        # The child exited before startup observed the stop. Hand its record to
        # normal recovery, just as abort_boot does for a still-running child.
        release_launcher(home, current)
    recover(config, home)


def finish(home, token):
    """Called after a positive wait, or after _verify_exit under both guards."""
    with lease.mutex(home / lease.STOP, wait=True):
        _finish(home, token)


def _finish(home, token):
    path = home / lease.SESSION
    running = home / 'running.json'
    exited = {'kind': 'exited'}
    if running.exists():
        record = json.loads(running.read_text())
        if (not isinstance(record, dict) or machine.session_id(record) != token
                or not isinstance(record.get('launch'), str)):
            raise RuntimeError('Running guest changed during cleanup; inspect retained state')
        if 'version' in record:
            remove_endpoint(home, record['launch'])
        exited['launch'] = record['launch']
    owner = _set_work(home, token, exited)
    running.unlink(missing_ok=True)
    (home / f'stop-{token}.json').unlink(missing_ok=True)
    (path / 'draining').unlink(missing_ok=True)
    lease.retire(path, owner)


def _verify_exit(home, owner):
    token = owner['token']
    work = owner['work']
    request = home / f'stop-{token}.json'
    if any(path != request for path in home.glob('stop-*.json')):
        raise RuntimeError('Unrelated stop request; inspect retained state')
    if request.exists():
        _read_stop(request)
        if work == {'kind': 'idle'}:
            raise RuntimeError('Unverified stop request; inspect retained state')
    running = home / 'running.json'
    if not running.exists():
        if (work in ({'kind': 'idle'}, {'kind': 'exited'})
                or set(work) == {'kind', 'launch'} and work['kind'] == 'exited'
                and isinstance(work['launch'], str) and re.fullmatch('[0-9a-f]{32}', work['launch'])):
            return
        raise RuntimeError('Guest launch or initialization unconfirmed; inspect retained state')
    record = machine.read(home)
    if isinstance(record, dict) and 'version' in record:
        machine.validate(home, record)
    elif (not isinstance(record, dict)
          or set(record) != {'token', 'identity', 'pid', 'launch', 'phase'}
          or record['phase'] not in ('booting', 'ready', 'paused', 'stopping')):
        raise RuntimeError('Unverified guest ownership record')
    if (machine.session_id(record) != token or not isinstance(record['launch'], str)
            or not re.fullmatch('[0-9a-f]{32}', record['launch'])
            or work not in ({'kind': 'qemu', 'launch': record['launch']},
                            {'kind': 'exited', 'launch': record['launch']})
            or not lease.retired_process(record)):
        raise RuntimeError('QEMU is still running or ownership is uncertain; inspect retained state')
    return record


def _retired_machine(home):
    try:
        record = machine.read(home)
        machine.validate(home, record)
    except (ValueError, TypeError) as error:
        raise RuntimeError('Retained VM ownership record. Inspect status before recovery') from error
    if not lease.retired_process(record):
        raise RuntimeError('QEMU is still running or ownership is uncertain. Inspect status before recovery')
    if any(home.glob('stop-*.json')):
        raise RuntimeError('Unexpected stop request for an independent guest')
    return record


def recover(config, home, *, deadline=None):
    """Called with the launch guard. Always take the test guard second."""
    path = home / lease.SESSION
    owner = lease.abandoned(path) if path.exists() else None
    test = home / lease.TEST
    running = home / 'running.json'
    retired = None
    try:
        with lease.guard(test):
            if owner is not None:
                retired = _verify_exit(home, owner)
            elif running.exists() or running.is_symlink():
                retired = _retired_machine(home)
            elif any(home.glob('stop-*.json')):
                raise RuntimeError('Unverified stop request. Inspect retained state')
            if owner or retired:
                check_registration(config, home)
                item = registered(home)
                if item:
                    check_endpoints(item, deadline=deadline)
                if retired and 'version' in retired:
                    check_endpoints(retired, deadline=deadline)
                check_endpoints(config, deadline=deadline)
            if deadline is not None and time.monotonic() >= deadline:
                raise RuntimeError('Guest exited but cleanup is pending. Port verification timed out')
            recovered = lease.recover_test(test)
            lease.check_scope(home)
            if retired and machine.read(home) != retired:
                raise RuntimeError('Guest changed during recovery')
            if owner:
                finish(home, owner['token'])
            elif retired:
                remove_endpoint(home, retired['launch'])
                running.unlink()
            check_idle(home)
    except FileExistsError as error:
        raise RuntimeError('Active or retained test lease; inspect before recovery') from error
    return recovered or bool(owner or retired)
