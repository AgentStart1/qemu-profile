# /// script
# requires-python = ">=3.10"
# dependencies = ["mcp==2.2.0"]
# ///
"""Exercise both launchers and the stdio status API using disposable TCG guests."""
import argparse
import asyncio
import base64
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def ports():
    with socket.socket() as ssh, socket.socket() as qmp:
        for s in (ssh, qmp):
            s.bind(('127.0.0.1', 0))
        return ssh.getsockname()[1], qmp.getsockname()[1]


async def check_server(cli, env):
    params = StdioServerParameters(command=str(cli), args=['mcp'], env=env)
    async with stdio_client(params) as streams:
        async with ClientSession(*streams) as session:
            await session.initialize()
            reply = await session.call_tool('qemu_docker_status', {})
            assert not reply.is_error
            guests = reply.structured_content['workGuests']['items']
            assert {item['name'] for item in guests} == {'work', 'native'}, guests
            for item in guests:
                assert item['screenAvailable']
                assert not {'state_dir', 'revision', 'launch', 'access_key'}.intersection(item)


def test(binary):
    cli = binary / ('qemu-profile.exe' if os.name == 'nt' else 'qemu-profile')
    with tempfile.TemporaryDirectory(prefix='qc-') as directory:
        root = Path(directory)
        env = dict(os.environ, QEMU_GUESTS_REGISTRY_DIR=str(root / 'registry'),
                   QEMU_PROFILE_HOME=str(root / 'catalog'), QEMU_ALPINE_BASE_DIR=str(root / 'alpine'),
                   QEMU_PROFILE_PYTHON=sys.executable)
        # Explicitly isolate the status adapter's Alpine service probes.
        ssh, docker = ports()
        (root / 'test.profile').write_text(f'VM_NAME=isolated\nSSH_PORT={ssh}\nDOCKER_DAEMON_PORT={docker}\n')
        env['QEMU_STATUS_PROFILE'] = str(root / 'test.profile')

        def run(*args):
            return subprocess.check_output([cli, *args], cwd=root, env=env, timeout=45)

        home = root / 'vm'
        home.mkdir()
        subprocess.run(['qemu-img', 'create', '-q', '-f', 'qcow2', home / 'disk.qcow2', '64M'], check=True)
        ssh_port, qmp_port = ports()
        profile = {
            'name': 'work', 'state_dir': 'vm', 'os': 'ubuntu', 'graphical': True,
            'access_key': 'unused', 'base_image': 'unused', 'media_sha256': '0'*64,
            'memory': 512, 'cpus': 1, 'timeout': 20, 'ssh_port': ssh_port, 'qmp_port': qmp_port,
            'qemu_args': ['-accel', 'tcg'], 'acceptance': [sys.executable, '-c', 'pass'],
        }
        receipt = dict(os='ubuntu', arch='x86_64', graphical=True, media_sha256='0'*64,
                       ssh_user='developer', appium_sha256=None)
        (home / 'installation.json').write_text(json.dumps(receipt))
        (home / 'installed.json').write_text('{"os":"ubuntu"}')
        (root / 'work.json').write_text(json.dumps(profile))
        run('import', 'work.json', '--json')
        run('create', '--preset', 'disk', '--name', 'native', '--memory', '512', '--cpus', '1', '--disk-size', '64M', '--json')
        try:
            for name in ('work', 'native'):
                run('start', name)
                assert json.loads(run('status', name))['screenAvailable']
                data = run('screenshot', name, '-o', '-')
                assert base64.b64encode(data).startswith(b'iVBORw0KGgo')
            library = json.loads(run('list', '--json'))
            assert len(library['machines']) == 2
            asyncio.run(check_server(cli, env))
            print('PASS: independent TCG disks, legacy registration, screenshots and MCP')
        finally:
            try:
                if (home / 'running.json').is_file():
                    launch = json.loads((home / 'running.json').read_text())['launch']
                    run('guest', 'stop', 'work.json', '--force', '--wait', '--if-launch', launch)
            finally:
                native = json.loads(run('status', 'native'))
                if native.get('launch'):
                    run('stop', 'native', '--force', '--if-launch', native['launch'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bin', type=Path, default=Path('target/debug'))
    test(parser.parse_args().bin.resolve())
