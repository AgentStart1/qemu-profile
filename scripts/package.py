"""Package only the two release programs and explicitly tracked distribution inputs."""
from pathlib import Path
import argparse
import hashlib
import json
import os
import platform
import subprocess
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SOURCES = [
    'README.md', 'DEVELOPMENT.md', 'docs/migration.md', 'runtime/README.md', 'runtime/DEVELOPMENT.md',
    'runtime/docs', 'runtime/scripts', 'runtime/templates', 'runtime/profiles',
    'runtime/patches', 'runtime/drivers', 'runtime/container', 'runtime/.dockerignore',
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'artifacts')
    args = parser.parse_args()
    extension = '.exe' if os.name == 'nt' else ''
    bins = [ROOT / 'target/release' / (name + extension) for name in ('qemu-profile', 'qemu-profile-gui')]
    version = subprocess.check_output([bins[0], '--version'], text=True).strip().split()[-1]
    for config in ('package.json', 'package-lock.json', 'apps/desktop/tauri.conf.json'):
        if json.loads((ROOT / config).read_bytes())['version'] != version:
            raise SystemExit(f'Version mismatch: {config} and release CLI')
    cpu = platform.machine().lower().replace('amd64', 'x86_64')
    stem = f'qemu-profile-{version}-{platform.system().lower()}-{cpu}'
    args.output.mkdir(parents=True, exist_ok=True)
    archive = args.output / (stem + '.zip')
    paths = subprocess.check_output(['git', 'ls-files', '-z', '--', *SOURCES], cwd=ROOT)
    sources = [Path(p) for p in paths.decode('utf-8').split('\0') if p]
    for path in ('docs/migration.md', 'runtime/scripts/guest-vm.py', 'runtime/templates/status-panel.html', 'runtime/profiles/dev.profile'):
        if Path(path) not in sources:
            raise SystemExit(f'Missing tracked input: {path}')
    with tempfile.TemporaryDirectory(dir=args.output) as temporary:
        pending = Path(temporary) / archive.name
        with zipfile.ZipFile(pending, 'w', compression=zipfile.ZIP_DEFLATED) as package:
            for file, target in ([(p, Path(p.name)) for p in bins] + [(ROOT / p, p) for p in sources]):
                if (target.suffix.lower() in {'.qcow2', '.raw', '.img', '.iso', '.vhdx', '.key', '.pem', '.pfx'}
                        or target.name in {'.env', 'known_hosts', 'running.json', 'owner.json', 'installed.json'}):
                    raise SystemExit(f'Unexpected private state in distribution: {target}')
                if file.is_symlink() or not file.is_file() or not file.resolve().is_relative_to(ROOT):
                    raise SystemExit(f'Invalid package input: {target}')
                package.write(file, stem + '/' + target.as_posix())
        with zipfile.ZipFile(pending) as package:
            if package.testzip() is not None:
                raise SystemExit('Archive integrity check failed')
        pending.replace(archive)
    checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix('.zip.sha256').write_text(f'{checksum}  {archive.name}\n', encoding='ascii')
    print(f'{archive}  {checksum}')


if __name__ == '__main__':
    main()
