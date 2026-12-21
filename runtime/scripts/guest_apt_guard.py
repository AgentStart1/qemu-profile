"""Read APT Pre-Install-Pkgs protocol v3 on the guest before dpkg runs."""
import sys


def matches(stream, expected):
    if stream.readline().strip() != 'VERSION 3':
        return False
    # Ignore APT configuration. Never print it, even on a malformed plan.
    for line in stream:
        if line == '\n':
            break
    unpack = set()
    for line in stream:
        fields = line.split(maxsplit=8)
        if len(fields) != 9:
            return False
        name, old, _, _, direction, version, arch, _, action = fields
        if (old != '-' or direction != '<' or arch not in {'amd64', 'all'}
                or expected.get(name) != version):
            return False
        if action.strip() == '**CONFIGURE**':
            continue
        if not action.startswith('/') or name in unpack:
            return False
        unpack.add(name)
    return bool(unpack) and unpack == expected.keys()


if __name__ == '__main__':
    if not matches(sys.stdin, dict(item.split('=', 1) for item in sys.argv[1:])):
        sys.exit('Refusing a changed or unsupported APT transaction')
