"""Prepare the Windows display assembly on the host, independently of Appium."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile


def build_helper(output):
    if os.name != 'nt':
        raise ValueError('Build the Windows desktop helper on a Windows host')
    output = output.resolve()
    if output.exists():
        raise FileExistsError('Choose a new desktop helper output')
    templates = Path(__file__).resolve().parents[1] / 'templates' / 'guests'
    with tempfile.TemporaryDirectory(prefix='guest-display-') as folder:
        source = Path(folder) / 'desktop-helper.cs'
        source.write_bytes((templates / 'desktop-helper.cs.tpl').read_bytes())
        compiler = Path(folder) / 'compile-desktop-helper.ps1'
        compiler.write_bytes((templates / 'compile-desktop-helper.ps1.tpl').read_bytes())
        # Compilation happens here on the host. Guests only load the assembly.
        subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(compiler),
            str(source), str(output)], check=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    build_helper(args.output)
    print(json.dumps({'desktop_helper': {'path': str(args.output.resolve()),
                                         'sha256': hashlib.sha256(args.output.read_bytes()).hexdigest()}}))
