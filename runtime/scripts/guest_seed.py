"""Render private unattended installation media for work guests."""
import base64
import hashlib
import io
import json
from pathlib import Path
import secrets
import re
import shlex
import zipfile
from xml.sax.saxutils import escape
from initialization_snapshot import record_for

TEMPLATES = Path(__file__).resolve().parents[1] / 'templates' / 'guests'


def render(name, values):
    content = (TEMPLATES / name).read_text(encoding='utf-8')
    for key, value in values.items():
        content = content.replace('{{' + key + '}}', str(value))
    if '{{' in content:
        raise ValueError(f'Unresolved template value in {name}')
    return content


def public_access_key(config):
    public = Path(config['access_key'] + '.pub').read_text().split()
    if len(public) < 2 or public[0] != 'ssh-ed25519' or not re.fullmatch('[A-Za-z0-9+/=]+', public[1]):
        raise ValueError('access_key must have an Ed25519 public key')
    return ' '.join(public[:2])


def appium_files(config, values):
    """Only this component supplies Node, runtime extensions and Appium startup."""
    if 'appium' not in config:
        return {}
    files = {'appium-runtime.zip': Path(config['appium']['runtime_archive']).read_bytes(),
             'appium-run.cjs': render('appium-run.cjs.tpl', {}).encode(),
             'relocate-runtime.cjs': render('relocate-runtime.cjs.tpl', {}).encode()}
    system = config['os']
    if system == 'windows':
        files['appium.ps1'] = render('appium.ps1.tpl', values).encode()
    elif system == 'macos':
        files['appium.plist'] = render('appium.plist.tpl', values).encode()
    else:
        files['appium.service'] = render('appium.service.tpl', values).encode()
        if system == 'custom':
            files['appium.plist'] = render('appium.plist.tpl', values).encode()
    requirements = record_for(config)
    if requirements is not None:
        snapshot = config.get('initialization_snapshot')
        if snapshot is None and requirements['hooks']['guest_setup']:
            raise ValueError('Guest scripts require an initialization snapshot; supply project requirements')
        if snapshot is not None:
            files.update(snapshot.guest_files)
        files['setup-hooks.json'] = snapshot.guest_hooks_json if snapshot is not None else b'[]'
        files['run-setup-hooks.cjs'] = render('run-setup-hooks.cjs.tpl', {}).encode()
    return files


def desktop_files(config, values):
    requirements = record_for(config)
    desktop = requirements['desktop'] if requirements is not None else config.get('desktop')
    if desktop is None:
        return {}
    files = {'desktop.json': json.dumps(desktop).encode()}
    if requirements is not None:
        files['runtime-requirements.json'] = json.dumps(requirements['runtime']).encode()
    geometry = {'WIDTH': desktop['width'], 'HEIGHT': desktop['height']}
    if config['os'] == 'windows':
        files['desktop-setup.ps1'] = render('desktop-setup.ps1.tpl', geometry).encode()
        if 'desktop_helper' in config:
            helper = config['desktop_helper']
            data = Path(helper['path']).read_bytes()
            if hashlib.sha256(data).hexdigest() != helper['sha256'].lower():
                raise ValueError('Windows desktop helper checksum mismatch')
            files['desktop-helper.dll'] = data
        return files

    gpu = config.get('qemu_runtime') == 'virgl-whpx'
    display = render('desktop-display-' + ('virgl' if gpu else 'xvfb') + '.sh.tpl', geometry)
    files['desktop_session.py'] = Path(__file__).with_name('guest_desktop_session.py').read_bytes()
    files['desktop-session.sh'] = render('desktop-session.sh.tpl', {
        **geometry, 'DISPLAY_SETUP': display, **values}).encode()
    if gpu:
        files['graphics.json'] = json.dumps({'backend': 'virgl'}).encode()
        files['verify-gpu.py'] = Path(__file__).with_name('guest_gpu.py').read_bytes()
        files['desktop-autostart.desktop'] = render('desktop-autostart.desktop.tpl', {}).encode()
    else:
        files['desktop.service'] = render('desktop.service.tpl', values).encode()
    return files


def payload(config):
    public_key = public_access_key(config)
    values = {'USER': config['ssh_user'], 'PUBLIC_KEY': public_key,
              'APPIUM': int('appium' in config), 'GRAPHICAL': int(config.get('graphical', False))}
    files = desktop_files(config, values)
    values['DESKTOP'] = int('desktop.json' in files)
    values['GPU'] = int('graphics.json' in files)
    files.update(appium_files(config, values))
    if config['os'] == 'windows':
        files['account-password'] = ('Qemu!' + secrets.token_urlsafe(24)).encode()
        files['bootstrap.ps1'] = render('bootstrap.ps1.tpl', values).encode()
        files['verify.ps1'] = render('verify.ps1.tpl', values).encode()
        files['session.ps1'] = render('session.ps1.tpl', values).encode()
    else:
        files['bootstrap.sh'] = render('bootstrap.sh.tpl', values).encode()
        if config['os'] != 'macos':
            files['verify.py'] = render('verify.py.tpl', values).encode()
        if config['os'] == 'macos':
            files['macos-firstboot.sh'] = render('macos-firstboot.sh.tpl', values).encode()
            files['macos-firstboot.plist'] = render('macos-firstboot.plist.tpl', {}).encode()
            files['account-password'] = secrets.token_urlsafe(24).encode()
            files['access.pub'] = public_key.encode()
            if 'appium' not in config:
                files['native-desktop'] = b"1\n"
            files['verify-macos.sh'] = render('verify-macos.sh.tpl', values).encode()
    return files


def payload_archive(config):
    return _archive(payload(config))


def _archive(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def prepare_seed(config, directory):
    requirements = record_for(config)
    if requirements is not None:
        config = {**config, 'desktop': requirements['desktop'], 'runtime_requirements': requirements}
    directory = Path(directory)
    directory.mkdir(mode=0o700)
    bootstrap_needed = 'appium' in config or 'desktop' in config
    if config['os'] == 'windows' or (config['os'] != 'macos' and bootstrap_needed):
        files = payload(config)
        (directory / 'payload.zip').write_bytes(_archive(files))
    if config['os'] == 'ubuntu':
        # Binary runtimes live in payload.zip on the seed disk. Feeding hundreds
        # of MB through YAML/base64 can stall cloud-init before SSH even starts.
        user = {'name': config['ssh_user'], 'shell': '/bin/bash', 'sudo': 'ALL=(ALL) NOPASSWD:ALL',
                'ssh_authorized_keys': [public_access_key(config)]}
        cloud = {'users': [user], 'ssh_pwauth': False, 'packages': ['openssh-client', 'openssh-server', 'python3']}
        # The cloud-init schema rejects empty write_files and runcmd arrays.
        if bootstrap_needed:
            bootstrap = render('seed-bootstrap.sh.tpl', {}).encode()
            cloud['write_files'] = [{'path': '/opt/qemu-guests/seed-bootstrap.sh', 'encoding': 'b64',
                                    'content': base64.b64encode(bootstrap).decode(), 'permissions': '0600'}]
            cloud['runcmd'] = [['bash', '/opt/qemu-guests/seed-bootstrap.sh']]
        if config.get('graphical'):
            cloud['packages'] += ['xfce4', 'lightdm', 'lightdm-gtk-greeter', 'xserver-xorg']
            cloud.setdefault('runcmd', []).extend([['systemctl', 'set-default', 'graphical.target'],
                                                   ['systemctl', 'start', 'lightdm']])
        if 'desktop' in config:
            from guest_desktop import LINUX_PACKAGES
            from guest_packages import check_additions
            check_additions(config['desktop']['packages'])
            cloud['packages'] += LINUX_PACKAGES + config['desktop']['packages']
            cloud['write_files'].append({'path': '/etc/lightdm/lightdm.conf.d/60-test-autologin.conf',
                'permissions': '0644', 'content': '[Seat:*]\nautologin-user=' + config['ssh_user'] + '\nautologin-user-timeout=0\nautologin-session=xfce\nuser-session=xfce\n'})
        if config.get('qemu_runtime') == 'virgl-whpx':
            cloud['packages'] += ['mesa-utils', 'x11-xserver-utils']
            # LightDM can start during package installation, before the autostart file exists.
            cloud['runcmd'][-1] = ['systemctl', 'restart', 'lightdm']
        (directory / 'user-data').write_text('#cloud-config\n' + json.dumps(cloud), encoding='utf-8')
        (directory / 'meta-data').write_text(json.dumps({'instance-id': config['name'], 'local-hostname': config['name']}), encoding='utf-8')
    elif config['os'] == 'windows':
        image = config.get('windows_image', 'Windows 10 Pro')
        (directory / 'Autounattend.xml').write_text(render('Autounattend.xml.tpl', {
            'USER': config['ssh_user'], 'PASSWORD': files['account-password'].decode(),
            'IMAGE': escape(image),
        }), encoding='utf-8')
    elif config['os'] == 'macos':
        settings = config['macos']
        (directory / 'bootstrap.pkg').write_bytes(Path(settings['bootstrap_package']).read_bytes())
        (directory / 'macos-target-disk.awk').write_text(render('macos-target-disk.awk.tpl', {}),
                                                       encoding='utf-8', newline='\n')
        (directory / 'macos-install.sh').write_text(render('macos-install.sh.tpl', {
            'TARGET_DISK': shlex.quote(settings['target_disk']),
            'INSTALLER_APP': shlex.quote(settings['installer_app']),
        }), encoding='utf-8', newline='\n')
    else:
        for source in Path(config['seed_dir']).iterdir():
            target = directory / source.name
            if target.exists() or (bootstrap_needed and source.name.lower() == 'payload.zip'):
                raise ValueError('Custom seed cannot replace generated payload.zip')
            if not source.is_file() or source.is_symlink():
                raise ValueError('Custom seed must contain flat regular files')
            target.write_bytes(source.read_bytes())
    write_iso(directory, 'cidata' if config['os'] == 'ubuntu' else 'GUESTSEED')


def write_iso(directory, label):
    # pycdlib provides cross-platform media creation without mounting or admin access.
    import pycdlib
    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, joliet=3, vol_ident=label)
    index = 0
    for source in sorted(directory.rglob('*')):
        relative = source.relative_to(directory).as_posix()
        # Installer adapters use Joliet paths. The ISO9660 tree has stable aliases.
        if source.is_dir():
            raise ValueError('Custom seed files must be flat; use an archive for nested payloads')
        index += 1
        iso.add_file(str(source), iso_path=f'/F{index:07d}.DAT;1', joliet_path='/' + relative)
    try:
        iso.write(str(directory.parent / 'seed.iso'))
    finally:
        iso.close()
