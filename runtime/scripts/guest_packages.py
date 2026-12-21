"""Bounded Ubuntu binary runtime installation over a verified SSH transport."""
from pathlib import Path
import re
import shlex

from guest_desktop import LINUX_PACKAGES, validate


# Project requirements are not permission to run arbitrary package maintainer scripts.
# Unknown names can be verified if already installed, never added automatically.
RUNTIMES = frozenset(LINUX_PACKAGES) | {
    'at-spi2-core', 'dbus-daemon', 'fonts-dejavu-core', 'fonts-liberation',
    'fonts-noto-core', 'fonts-noto-cjk', 'fonts-noto-color-emoji', 'gir1.2-atspi-2.0',
    'libfaketime', 'libgl1', 'libgtk-3-0t64', 'libx11-6', 'libxtst6',
    'openjdk-21-jre', 'python3-pytest', 'python3-tk', 'xauth', 'xclip', 'xsel',
}
BUILD_TOOL = re.compile(r'(^|-)(?:build-essential|gcc|g\+\+|clang|cmake|make|ninja-build|'
                        r'dpkg-dev|dev|rustc|cargo|jdk|dkms|gfortran|golang|gobjc|gnat)(?:-|$)')


def check_additions(packages):
    """Require reviewed direct dependencies for both cloud-init and live APT."""
    unknown = set(packages) - RUNTIMES
    if unknown:
        raise ValueError('Unreviewed runtime packages: ' + ', '.join(sorted(unknown)))


def _plan(output, missing):
    additions = {}
    configurations = set()
    for line in output.decode().splitlines():
        if line.startswith(('Remv ', 'Purg ')):
            raise RuntimeError('Runtime plan would remove a package')
        if line.startswith('Conf '):
            configurations.add(line.split()[1].removesuffix(':amd64'))
        if line.startswith('Inst '):
            # In C locale a new package starts "Inst name (version ...)".
            # An upgrade/reinstall includes the previous version in brackets.
            match = re.match(r'Inst ([a-z0-9][a-z0-9+.-]*)(?::amd64)? \(([a-zA-Z0-9.+:~-]+)[ )]', line)
            if not match or BUILD_TOOL.search(match[1]) or match[1] in additions:
                raise RuntimeError('Runtime plan includes a change, build tool or unknown package')
            additions[match[1]] = match[2]
    if configurations - additions.keys():
        raise RuntimeError('Runtime plan would configure unrelated packages')
    if not missing <= additions.keys():
        raise RuntimeError('Runtime plan does not install the requested packages')
    return additions


def plan_guard(additions):
    # APT resolves again under its own locks. Bind the actual dpkg transaction
    # to the reviewed versions before it can change the guest.
    guard = Path(__file__).with_name('guest_apt_guard.py').read_text(encoding='utf-8')
    command = shlex.join(['/usr/bin/python3', '-I', '-B', '-c', guard,
                          *(f'{name}={version}' for name, version in sorted(additions.items()))])
    return ['-o', 'DPkg::Tools::options::/usr/bin/python3::Version=3',
            '-o', 'DPkg::Pre-Install-Pkgs::=' + command]


def installed_packages(inventory):
    installed = set()
    for line in inventory.decode().splitlines():
        name, arch, status = line.split('\t')
        if arch in {'amd64', 'all'} and status in {'install ok installed', 'hold ok installed'}:
            installed.add(name)
    return installed


def ensure_packages(transport, packages, owner):
    """Check the real guest each time. Never write a receipt or uninstall extras."""
    requested = set(validate({'packages': list(packages)}, 'ubuntu', True)['packages'])
    if not requested:
        return

    def execute(*args, timeout=30):
        return transport.run([*transport.ssh(), transport.target, shlex.join(args)],
                             operation='runtime preflight', timeout=timeout)

    def absent():
        inventory = execute('dpkg-query', '-W', r'-f=${Package}\t${Architecture}\t${Status}\n')
        return requested - installed_packages(inventory)

    if execute('dpkg', '--print-architecture').strip() != b'amd64':
        raise RuntimeError('Ubuntu runtime requires amd64')
    missing = absent()
    if not missing:
        return
    check_additions(missing)
    options = ['--no-install-recommends', '--no-remove', '--no-upgrade', 'install', *sorted(missing)]
    plan = execute('env', 'LC_ALL=C', 'apt-get', '--simulate', *options, timeout=90)
    additions = _plan(plan, missing)
    print('Ubuntu runtime additions: ' + ', '.join(sorted(additions)), flush=True)
    guard = plan_guard(additions)
    # Only the original, successful transaction can publish this short-lived
    # root-owned completion marker. It is never a substitute for dpkg checks.
    commit = f'"$@" && /usr/bin/mkdir -m 700 -- /run/qemu-guests-apt.{owner.token}'
    with owner.guest_mutation('apt', packages=sorted(requested)):
        execute('sudo', '-n', 'env', 'DEBIAN_FRONTEND=noninteractive', '/bin/sh', '-c', commit, 'apt',
                'apt-get', '-y',
                *guard, *options, timeout=300)
        if execute('dpkg', '--audit').strip() or absent():
            raise RuntimeError('Ubuntu runtime package verification failed after one installation attempt')
