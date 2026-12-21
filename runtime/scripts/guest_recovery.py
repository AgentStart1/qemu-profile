"""Read-only completion probes. Never replay a lost SSH command or erase its reports."""
from pathlib import Path
import re
import shlex
import subprocess
import tempfile

from guest_desktop import validate
from guest_lease import TEST
from guest_machine import session_id
from guest_packages import installed_packages
from test_guest_transport import GuestTransport


# Read locks conflict with APT/dpkg writers. Keep both descriptors open while
# checking audit and inventory. The marker lives in /run, outside user control.
APT_CHECK = r"""
import fcntl, os, stat, subprocess, sys
if len(sys.argv) > 1:
    marker = os.lstat('/run/qemu-guests-apt.' + sys.argv[1])
    if marker.st_uid != 0 or not stat.S_ISDIR(marker.st_mode) or stat.S_IMODE(marker.st_mode) != 0o700:
        sys.exit(1)
locks = [open('/var/lib/dpkg/' + name, 'rb') for name in ('lock-frontend', 'lock')]
for lock in locks:
    fcntl.lockf(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
if subprocess.check_output(['/usr/bin/dpkg', '--audit']):
    sys.exit(1)
sys.stdout.buffer.write(subprocess.check_output(
    ['/usr/bin/dpkg-query', '-W', r'-f=${Package}\t${Architecture}\t${Status}\n']))
"""


def native_check(token, kind):
    unit = f'qemu-test-{token}.service'
    root = f'/tmp/qemu-test.{token}'
    # An empty unit list alone could precede delayed submission over SSH.
    proof = {'native': (f'test -d {root}/.finished && ! test -L {root}/.finished && '
                        f'test "$(stat -c %u -- {root})" = "$(id -u)"'),
             'native-staging': f'test -d {root} && test "$(stat -c %u -- {root})" = "$(id -u)"',
             'native-cleanup': f'! test -e {root}'}[kind]
    return (f'! test -L {root} && {proof} && '
            f'units=$(systemctl --user list-units --all --no-legend --plain {unit}) && '
            'test -z "$units" && printf done')


def _probe(config, token, command):
    with tempfile.TemporaryDirectory() as directory:
        transport = GuestTransport(config, Path(directory) / 'probe')
        transport.reservation = (Path(config['state_dir']) / TEST, token)
        try:
            if not transport.host_keys:
                raise RuntimeError('Missing pinned guest host key')
            ssh = [*transport.ssh(), '-F', 'none', '-o', 'GlobalKnownHostsFile=none',
                   '-o', 'UpdateHostKeys=no', '-T', transport.target, command]
            return transport.run(ssh, operation='lease recovery check', timeout=15)
        finally:
            transport.close()


def verified_completion(config, record, ready_record):
    """Only accept a positive result on the same verified, still running VM."""
    work = record['work']
    kind = work.get('kind')
    keys = {'kind', 'session', 'user'}
    # A finished unit can still have undelivered reports, including on older
    # leases without a manifest. Only explicit recovery can discharge 'native'.
    if (config['os'] != 'ubuntu' or kind not in ('native-staging', 'native-cleanup', 'apt')
            or set(work) != (keys | {'packages'} if kind == 'apt' else keys)
            or work['user'] != config.get('ssh_user')
            or not isinstance(work['session'], str) or not re.fullmatch('[0-9a-f]{32}', work['session'])):
        return False
    try:
        session = ready_record(config)
        if session_id(session) != work['session']:
            return False
        if kind != 'apt':
            if _probe(config, record['token'], native_check(record['token'], kind)) != b'done':
                return False
        else:
            packages = validate({'packages': work['packages']}, 'ubuntu', True)['packages']
            if not packages:
                return False
            command = shlex.join(['sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', APT_CHECK, record['token']])
            if set(packages) - installed_packages(_probe(config, record['token'], command)):
                return False
        return ready_record(config) == session
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return False
