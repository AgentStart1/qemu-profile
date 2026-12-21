"""Crash-released exclusion and durable recovery evidence for one local work VM."""
from contextlib import contextmanager
import errno
import hashlib
import json
import os
import re
import socket
import stat
import sys

from process_identity import identity, process_start, write_record
from resource_ownership import defer_cancellation


TEST = 'test-environment.lock'
SESSION = 'session.lock'
STOP = 'stop.lock'


class ScopeUnavailable(RuntimeError):
    """The current operator cannot start, borrow or stop this guest."""


def _dedicated_scope(home):
    try:
        marker = json.loads((home / 'dedicated.json').read_text(encoding='utf-8'))
    except FileNotFoundError:
        return
    except (OSError, ValueError) as error:
        raise ScopeUnavailable('Dedicated guest: cannot verify operator scope') from error
    if (not isinstance(marker, dict) or set(marker) != {'scope'}
            or not isinstance(marker['scope'], str) or not marker['scope'].strip()):
        raise ScopeUnavailable('Dedicated guest: invalid scope marker')
    return marker['scope']


def check_scope(home):
    """A name or an old task id never grants or denies exclusive access."""
    scope = _dedicated_scope(home)
    if scope is not None and scope != os.environ.get('QEMU_GUEST_SCOPE'):
        raise ScopeUnavailable('Dedicated guest: operator scope is missing or does not match')
    return scope


def scope_id(home, *, issuing=False):
    scope = check_scope(home) if issuing else _dedicated_scope(home)
    return hashlib.sha256(scope.encode()).hexdigest() if scope else None


def guard(path):
    """Admission requires matching the current operator scope."""
    check_scope(path.parent)
    return mutex(path)


@contextmanager
def mutex(path, *, wait=False):
    """Serialize admission or completion of an already authorized handoff."""
    gate = path.with_suffix('.guard')
    fd = os.open(gate, os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode) or gate.is_symlink():
            raise RuntimeError('Invalid guest guard file')
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise FileExistsError(f'Guest lease in use: {path.name}') from error
            raise
        yield
    finally:
        os.close(fd)


def location(path):
    # A copied directory or another PID namespace cannot attest to process death.
    namespace = os.readlink('/proc/self/ns/pid') if os.name == 'posix' else ''
    parts = [socket.gethostname(), namespace, os.path.normcase(str(path.resolve()))]
    return hashlib.sha256(os.fsencode('\0'.join(parts))).hexdigest()


def create(path, token):
    """Publish a complete, side-effect-free reservation before starting work."""
    record = {'version': 1, 'location': location(path), 'pid': os.getpid(),
              'identity': identity(os.getpid()), 'token': token, 'phase': 'preparing',
              'work': {'kind': 'idle'}}
    if not record['identity']:
        raise RuntimeError('Cannot verify guest lease owner')
    pending = path.with_name(f'.{path.name}.{token}')
    pending.mkdir(mode=0o700)
    try:
        write_record(pending / 'owner.json', record)
        if path.exists():
            raise FileExistsError(f'Guest lease appeared: {path.name}')
        pending.rename(path)
    except BaseException:
        (pending / 'owner.json').unlink(missing_ok=True)
        pending.rmdir()
        raise
    return record


def read(path):
    return json.loads((path / 'owner.json').read_text(encoding='utf-8'))


def valid_process(record):
    if type(record['pid']) is not int or not 0 < record['pid'] < 2**32:
        return False
    previous = record['identity']
    if (not isinstance(previous, list) or len(previous) != 2
            or not isinstance(previous[0], str) or not os.path.isabs(previous[0])):
        return False
    born = previous[1]
    if os.name == 'nt':
        return type(born) is int and born > 0
    return isinstance(born, str) and bool(re.fullmatch(r'[1-9][0-9]*', born))


def retired_process(record):
    """A changed executable alone can be exec(), not a different process."""
    if not valid_process(record):
        return False
    return process_start(record['pid']) != record['identity'][1]


def _contents(path, allow_draining=False):
    files = list(path.iterdir())
    allowed = {'owner.json', 'draining'} if allow_draining else {'owner.json'}
    for item in files:
        if ((item.name not in allowed and not re.fullmatch(r'owner\.json\.[a-z0-9_]{8}', item.name))
                or not item.is_file() or item.is_symlink()
                or item.name == 'draining' and item.stat().st_size):
            raise ValueError('Unknown guest lease contents; inspect before recovery')
    return files


def checked_owner(path):
    if (path.is_symlink() or getattr(path.lstat(), 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or (path / 'owner.json').is_symlink()):
        raise ValueError('Invalid guest lease path')
    _contents(path, allow_draining=path.name == SESSION)
    record = read(path)
    if (not isinstance(record, dict)
            or set(record) != {'version', 'location', 'pid', 'identity', 'token', 'phase', 'work'}
            or type(record['version']) is not int or record['version'] != 1
            or record['location'] != location(path)
            or not re.fullmatch('[0-9a-f]{32}', record['token'])
            or not isinstance(record['work'], dict) or not isinstance(record['work'].get('kind'), str)
            or record['phase'] not in ('preparing', 'active', 'cleanup-uncertain')
            or record['phase'] == 'preparing' and record['work'] != {'kind': 'idle'}):
        raise ValueError('Unknown guest lease record')
    return record


def owner_status(path):
    """Advisory only. Absence of a process does not authorize releasing its work."""
    if not path.exists():
        return 'absent'
    try:
        record = checked_owner(path)
        if record['phase'] == 'cleanup-uncertain':
            return 'cleanup-uncertain'
        if retired_process(record):
            return 'owner-exited'
        if record['identity'] and identity(record['pid']) == record['identity']:
            return 'active'
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        pass
    return 'unknown'


def session_owner(path, running):
    """Allow live legacy supervisors but never mix records across launches."""
    if 'launch' not in running:
        owner = read(path)
        if isinstance(owner, dict) and set(owner) == {'pid', 'identity', 'token'}:
            return owner
        raise ValueError('Missing guest launch identity')
    owner = checked_owner(path)
    launch = running['launch']
    if (not isinstance(launch, str) or not re.fullmatch('[0-9a-f]{32}', launch)
            or owner['phase'] != 'active' or owner['work'] != {'kind': 'qemu', 'launch': launch}):
        raise ValueError('Guest launch identity changed')
    return owner


def abandoned(path, *, expected=None):
    """Only the holder of guard(path) may inspect and retire an abandoned lease."""
    try:
        record = checked_owner(path)
        if ((expected is not None and expected != record['token'])
                or (record['phase'] == 'cleanup-uncertain' and expected is None)
                or not retired_process(record)):
            raise ValueError
        return record
    except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
        raise FileExistsError(f'Live, retained or unverified guest lease: {path.name}') from error


def retire(path, record):
    """Commit release by rename. A crash cannot leave an empty live lock directory."""
    if read(path) != record:
        raise RuntimeError('Guest lease ownership changed; refusing release')
    files = _contents(path)
    retired = path.with_name(f'.released-{path.name}.{record["token"]}')
    path.rename(retired)
    try:
        for entry in files:
            (retired / entry.name).unlink()
        retired.rmdir()
    except OSError:
        # The rename already committed release. A cleanup error must not
        # attempt to retain a missing lease or overwrite a subsequent owner.
        try:
            print('Guest lease released. Retired metadata remains in the state directory.', file=sys.stderr)
        except (OSError, ValueError):
            pass


def work_after_child(record):
    work = dict(record['work'])
    if 'child' in work:
        child = work.pop('child')
        try:
            if (not isinstance(child, dict) or set(child) != {'pid', 'identity'}
                    or not retired_process(child)):
                raise ValueError
        except (OSError, ValueError, IndexError, TypeError) as error:
            raise FileExistsError('Guest SSH child still running or unverified') from error
    return work


@contextmanager
def watch_command(path, token):
    """Journal SSH before spawn, including probes running under an abandoned lease."""
    original = read(path)
    if original['token'] != token:
        raise RuntimeError('Guest lease changed before transport launch')
    if (original['phase'] not in ('active', 'cleanup-uncertain')
            or original['work']['kind'] not in ('idle', 'apt', 'native-staging', 'native', 'native-cleanup')):
        yield None  # These operations already require manual reconciliation.
        return
    work = work_after_child(original)
    current = original
    child = None

    def publish(record):
        nonlocal current
        with defer_cancellation():
            if read(path) != current:
                raise RuntimeError('Guest lease changed during transport handoff')
            write_record(path / 'owner.json', record)
            current = record

    def started(process):
        nonlocal child
        child = process
        native = {'pid': process.pid, 'identity': identity(process.pid)}
        publish({**original, 'work': {**work, 'child': native}})

    try:
        publish({**original, 'work': {**work, 'child': None}})
        yield started
    finally:
        if current is not original and (child is None or child.poll() is not None):
            publish(original)


def recover_test(path, verify=None):
    if not path.exists():
        return False
    record = abandoned(path)
    work = work_after_child(record)
    if work != {'kind': 'idle'}:
        if not (verify and verify({**record, 'work': work})):
            raise FileExistsError('Guest test lease has unresolved work; inspect owner.json before recovery')
        from test_cancellation import current_cancellation
        request = current_cancellation()
        if request:
            request.checkpoint()
    with defer_cancellation():
        check_scope(path.parent)
        retire(path, record)
    return True
