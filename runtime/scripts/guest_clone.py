"""Create independent work guests from reviewed, read-only QCOW2 templates."""
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

import guest_layers as layers
from guest_hardware import check_layout
import guest_registry as registry
from guest_reuse import check_endpoints, installation_record, required_packages
from guest_seed import public_access_key, write_iso
from process_identity import write_record


def _specialize(script, system, disk, instance):
    # Only the operator may select the host adapter. Never load code from a template.
    request = disk.parent / 'instance.json'
    write_record(request, instance)
    command = [sys.executable, '-B', script, system, disk, request]
    result = subprocess.run(command, check=True, cwd=disk.parent, timeout=3600, stdout=subprocess.PIPE)
    if json.loads(result.stdout) != {'version': 1, 'instance-id': instance['instance-id'], 'os': system}:
        raise ValueError('Offline adapter did not confirm the clone identity')


def _distinct(config, template):
    if config['name'] == template['source_name'] or registry.ports(config).intersection(template['source_ports']):
        raise ValueError('Give the clone a new name and independent ports')
    registry.check_available(config, Path(config['state_dir']), clone=True, new=True)
    check_endpoints(config, include_appium=True)


def _provision(config, home, specialize):
    instance = {'instance-id': uuid.uuid4().hex, 'local-hostname': config['name']}
    user = {'name': config['ssh_user'], 'ssh_authorized_keys': [public_access_key(config)]}
    if config['os'] == 'ubuntu':
        # Templates must be free of credentials and previous cloud-init state.
        # This seed never reruns installation or project hooks.
        seed = home / 'seed'
        seed.mkdir(mode=0o700)
        (seed / 'meta-data').write_text(json.dumps(instance), encoding='utf-8')
        settings = {'users': [user], 'ssh_pwauth': False, 'ssh_deletekeys': True}
        (seed / 'user-data').write_text('#cloud-config\n' + json.dumps(settings), encoding='utf-8')
        write_iso(seed, 'cidata')
    if specialize:
        _specialize(specialize, config['os'], home / layers.DISK, {**instance, 'user': user})
    return instance['instance-id']


def clone(config, template, specialize, private_home):
    """Prepare an independent leaf. Only the subsequent launch can issue installed.json."""
    if not template:
        raise ValueError('Select a reviewed --template directory')
    if config['os'] == 'ubuntu' and config.get('acceptance'):
        raise ValueError('Ubuntu clones require the built-in instance identity check')
    if specialize or config['os'] != 'ubuntu':
        if not specialize or not specialize.is_file() or specialize.suffix != '.py':
            raise ValueError('Provide a reviewed offline Python adapter for this platform')
        specialize = specialize.resolve()
    # A platform adapter can create device configuration and firmware inside
    # the new state directory. Validate those files before publishing it.
    check_layout(config, require_config=False)
    template = template.expanduser().resolve()
    path = template / 'template.json'
    layers._file(path)
    source = json.loads(path.read_text(encoding='utf-8'))
    base = layers.check_base(source, template=True)
    if (base.parent != template or source['installation'] != installation_record(config, source.get('requirements'))
            or source['user'] != config['ssh_user']):
        raise ValueError('Template does not match this installation, platform or test account')
    size = config['disk_size']
    expected = int(size[:-1]) * (1024**3 if size.endswith('G') else 1024**2)
    if source['virtual_size'] != expected or layers.info(config, base) != expected:
        raise ValueError('Match the template disk size before cloning')
    home = Path(config['state_dir'])
    if os.path.lexists(home) or not Path(config['access_key']).is_file():
        raise ValueError('Clone requires a new state directory and a prepared access key')
    public_access_key(config)
    _distinct(config, source)
    # Build out of sight. Neither a partial seed nor a failed adapter reserves
    # the final name, port or state directory. Keep failed copies private.
    staged = home.with_name('.clone-' + uuid.uuid4().hex)
    private_home(staged, exclusive=True)
    disk = staged / layers.DISK
    layers.overlay(config, base, disk)
    record = {key: source[key] for key in ('version', 'base', 'virtual_size', 'fingerprint', 'sha256')}
    record['binding'] = registry.instance_binding(config)
    record['instance'] = _provision(config, staged, specialize)
    check_layout(dict(config, state_dir=str(staged)), require_files=True)
    if config['os'] == 'ubuntu':
        record['seed_sha256'] = layers.digest(staged / 'seed.iso')
    record.update(mode='clone', guest=str(staged.resolve()), leaf=layers.fingerprint(disk)[:2])
    write_record(staged / layers.LAYER, record)
    layers.check_disk(config, staged)
    if 'requirements' in source:
        write_record(staged / 'runtime-requirements.json', source['requirements'])
        required_packages(staged, source['requirements'], config['os'])
    record['guest'] = str(home.resolve())
    write_record(staged / layers.LAYER, record)
    write_record(staged / 'installation.json', source['installation'])
    _distinct(config, source)
    registry.register(config, home, clone=True, staged=staged)
    return record
