"""Private per-guest discovery records shared by launchers and read-only status."""
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import hashlib
import json
import os
import re
import time
from pathlib import Path

import guest_machine
from guest_lease import SESSION, mutex, session_owner
from process_identity import identity, write_record


def directory():
    return Path(os.environ.get('QEMU_GUESTS_REGISTRY_DIR', Path.home() / '.qemu-guests/registry'))


def identifier_for(home):
    return hashlib.sha256(os.path.normcase(str(home.resolve())).encode()).hexdigest()[:24]


def registered(home):
    """Look up an exact state directory without relying on the display name or panel limit."""
    identifier = identifier_for(home)
    try:
        item = json.loads((directory() / (identifier + '.json')).read_text())
    except FileNotFoundError:
        return None
    if (not isinstance(item, dict) or item.get('id') != identifier
            or not isinstance(item.get('state_dir'), str) or Path(item['state_dir']) != home.resolve()
            or not isinstance(item.get('os'), str) or type(item.get('graphical')) is not bool
            or type(item.get('ssh_port')) is not int):
        raise ValueError('Unknown registry record; inspect before recovery')
    return item


def ports(config):
    return {port for port in (config.get('ssh_port'), config.get('qmp_port'),
                              config.get('appium_port'), config.get('appium', {}).get('host_port')) if port}


def instance_binding(config):
    return {'name': config['name'], 'ssh_port': config['ssh_port'], 'qmp_port': config.get('qmp_port'),
            'appium_port': config.get('appium', {}).get('host_port')}


def check_available(config, home, *, clone, new):
    """Protect independent clones without changing how pre-existing shared names are handled."""
    for path in directory().glob('*.json'):
        try:
            item = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(item, dict):
                raise TypeError('Invalid guest registry entry')
            if not clone and not item.get('clone'):
                continue
            if Path(item['state_dir']).resolve() == home.resolve():
                if not new:
                    continue
                raise ValueError('Clone state directory is already registered')
            if item['name'] == config['name'] or ports(config).intersection(ports(item)):
                raise ValueError('Clone conflicts with a registered name or port')
        except (OSError, KeyError, TypeError, UnicodeError, json.JSONDecodeError) as error:
            if clone:
                raise ValueError('Cannot verify the full guest registry') from error


def register(config, home, *, clone=False, staged=None):
    """Commit both clone publication and (re)registration under the same writer lock."""
    root = directory()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    identifier = identifier_for(home)
    metadata = {key: config[key] for key in ('name', 'os', 'graphical', 'memory', 'cpus', 'ssh_port')}
    metadata.update(id=identifier, state_dir=str(home.resolve()), qmp_port=config.get('qmp_port'),
                    qmp_capture=True)
    if config.get('appium'):
        metadata['appium_port'] = config['appium']['host_port']
    if clone:
        metadata['clone'] = True
    with mutex(root / 'registry.lock', wait=True):
        check_available(config, home, clone=clone, new=staged is not None)
        if staged is not None:
            if not clone or os.path.lexists(home):
                raise FileExistsError('Destination appeared during clone preparation')
            staged.rename(home)
            # Only a complete guest can appear at home. If writing its registry
            # record is interrupted, run rechecks uniqueness under this lock.
        write_record(root / (identifier + '.json'), metadata)
    return identifier


def entries():
    root = directory()
    if not root.exists():
        return []
    result = []
    for path in sorted(root.glob('*.json'))[:64]:
        try:
            item = json.loads(path.read_text())
            if item['id'] != path.stem or not Path(item['state_dir']).is_absolute():
                continue
            result.append(item)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return result


def state(item, *, deadline=None):
    home = Path(item['state_dir'])
    try:
        record_path = home / 'running.json'
        if not record_path.exists():
            retained = ((home / 'session.lock').exists() or (home / 'test-environment.lock').exists()
                        or any(home.glob('stop-*.json')))
            return ('recovery-required' if retained else 'stopped'), None
        record = guest_machine.read(home)
        if 'version' in record:
            return guest_machine.state(home, record, deadline=deadline)
        # Older live guests still need their original supervisor until stopped.
        if (not record['identity'] or not re.fullmatch(r'[a-zA-Z0-9_-]+', record['token'])
                or identity(record['pid']) != record['identity']):
            return 'recovery-required', None
        owner = session_owner(home / SESSION, record)
        if (not owner['identity'] or owner['token'] != record['token']
                or identity(owner['pid']) != owner['identity']):
            return 'recovery-required', record
        return record['phase'], record
    except (OSError, ValueError, KeyError, TypeError):
        return 'unknown', None


def snapshot():
    result = []
    items = entries()
    # One shared QMP budget for the whole panel. A stalled monitor must not
    # multiply the timeout by the number of registered work guests.
    probe = partial(state, deadline=time.monotonic() + 2)
    with ThreadPoolExecutor(max_workers=8) as pool:
        states = list(pool.map(probe, items))
    for item, (phase, record) in zip(items, states):
        result.append({key: item[key] for key in ('id', 'name', 'os', 'graphical', 'memory', 'cpus', 'ssh_port')} | {
            'state': phase, 'pid': record['pid'] if record else None,
            'appiumEndpoint': f'http://127.0.0.1:{item["appium_port"]}' if item.get('appium_port') else None,
            'screenAvailable': bool(item['graphical'] and item.get('qmp_capture', True)
                                    and record and phase in {'booting', 'ready', 'paused'}),
            'diskPresent': (Path(item['state_dir']) / 'disk.qcow2').is_file()})
    return {'state': 'available', 'items': result}
