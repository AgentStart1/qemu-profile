"""One versioned QEMU launch record, independent of the short-lived launcher."""
import json
import re

import guest_lease as lease
from guest_qmp import control
from guest_hardware import check_config, options
from process_identity import identity, write_record


def read(home):
    path = home / 'running.json'
    if path.is_symlink():
        raise ValueError('Invalid guest ownership path')
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None


def runtime(config, *, installing=False, require_files=False):
    """Record the single accelerator QEMU can start with. Never infer one from the host."""
    accelerators = []
    groups = ['qemu_args', 'hardware_args']
    if installing:
        groups.append('install_args')
    for group in groups:
        for option, value in options(config.get(group, ())):
            if option == 'readconfig':
                check_config(value.replace('{state}', str(config.get('state_dir', ''))), required=require_files)
            elif option == 'accel':
                accelerators.append(value.split(',')[0].removeprefix('accel='))
            elif option in ('machine', 'M'):
                accelerators.extend(part[6:] for part in value.split(',') if part.startswith('accel='))
            elif option == 'enable-kvm':
                accelerators.append('kvm')
            elif option in ('m', 'smp'):
                raise ValueError('Use profile memory, cpus and explicit arguments for verifiable hardware')
    if len(accelerators) > 1 or any(not re.fullmatch('[a-z][a-z0-9_-]*', a) for a in accelerators):
        raise ValueError('Choose a single explicit QEMU accelerator without fallback')
    return {'accelerator': accelerators[0] if accelerators else None,
            'qemu_runtime': config.get('qemu_runtime', 'system'),
            'cpus': config.get('cpus', 4), 'memory': config.get('memory', 4096)}


def _valid_runtime(value):
    return (isinstance(value, dict) and set(value) == {'accelerator', 'qemu_runtime', 'cpus', 'memory'}
            and isinstance(value['qemu_runtime'], str)
            and (value['accelerator'] is None or isinstance(value['accelerator'], str)
                 and re.fullmatch('[a-z][a-z0-9_-]*', value['accelerator']))
            and all(type(value[k]) is int and value[k] > 0 for k in ('cpus', 'memory')))


def require_runtime(config, record, item):
    required = runtime(config)
    # An earlier launcher cannot attest to an explicit accelerator requirement.
    actual = record.get('runtime') or {'cpus': item.get('cpus', 0), 'memory': item.get('memory', 0),
                                       'accelerator': None, 'qemu_runtime': None}
    if not record.get('runtime') and 'qemu_runtime' not in config:
        required['qemu_runtime'] = None
    missing = [key for key in ('accelerator', 'qemu_runtime')
               if required[key] is not None and actual[key] != required[key]]
    missing += [key for key in ('cpus', 'memory') if key in config and actual[key] < required[key]]
    if missing:
        raise RuntimeError('Running guest does not satisfy or cannot verify: ' + ', '.join(missing))


def launched(config, home, token, launch, pid, native, *, capabilities=None):
    # Deliberately omit the old supervisor token field. Old clients must not
    # publish unconsumed stop orders during the short launch reservation.
    return {'version': 3, 'location': lease.location(home), 'session': token, 'launch': launch,
            'runtime': capabilities or runtime(config),
            'pid': pid, 'identity': native, 'phase': 'booting', 'ssh_port': config['ssh_port'],
            'qmp_port': config.get('qmp_port') if config['graphical'] or config['os'] == 'macos' else None}


def session_id(record):
    return record.get('session' if 'version' in record else 'token')


def validate(home, record):
    fields = {'version', 'location', 'session', 'launch', 'pid', 'identity', 'phase', 'ssh_port', 'qmp_port'}
    if (not isinstance(record, dict)
            or type(record.get('version')) is not int or record['version'] not in (2, 3)
            or set(record) != (fields if record['version'] == 2 else fields | {'runtime'})
            or record['version'] == 3 and not _valid_runtime(record['runtime'])
            or record['location'] != lease.location(home)
            or not all(isinstance(record[k], str) and re.fullmatch('[0-9a-f]{32}', record[k])
                       for k in ('launch', 'session'))
            or not lease.valid_process(record)
            or record['phase'] not in ('booting', 'ready', 'stopping', 'runtime-uncertain')
            or type(record['ssh_port']) is not int or not 1 <= record['ssh_port'] <= 65535
            or record['qmp_port'] is not None and (type(record['qmp_port']) is not int
                                                  or not 1024 <= record['qmp_port'] <= 65535)):
        raise ValueError('Unverified QEMU ownership record')


def launcher(home, record):
    path = home / lease.SESSION
    if not path.exists():
        return None
    owner = lease.session_owner(path, record)
    if owner['token'] != record['session']:
        raise ValueError('Guest launcher changed')
    return owner


def require_current(home, record):
    if read(home) != record or identity(record['pid']) != record['identity']:
        raise RuntimeError('QEMU ownership changed during operation')


def running(home, record, *, deadline=None):
    with control(home, record, deadline=deadline) as client:
        reply = client.execute('query-status')
    if not isinstance(reply, dict) or type(reply.get('running')) is not bool:
        raise ValueError('Invalid QMP machine status')
    require_current(home, record)
    return reply['running']


def state(home, record, *, deadline=None):
    validate(home, record)
    if lease.retired_process(record):
        retained = ((home / lease.SESSION).exists() or (home / lease.TEST).exists()
                    or any(home.glob('stop-*.json')))
        return ('recovery-required' if retained else 'stopped'), None
    owner = launcher(home, record)
    phase = record['phase']
    if phase == 'stopping':
        # QMP can disconnect before the process object is signalled. The
        # shutdown barrier remains in effect and never grants admission.
        return phase, record
    if phase == 'booting' and (owner is None or identity(owner['pid']) != owner['identity']):
        return 'recovery-required', record
    try:
        active = running(home, record, deadline=deadline)
    except (OSError, ValueError, RuntimeError):
        return 'unknown', record
    if phase in ('ready', 'booting') and not active:
        return 'paused', record
    return phase, record


def powerdown(home, record, *, terminate=None):
    """Caller owns the test guard. Close admission before dispatch on the verified peer."""
    validate(home, record)
    launcher(home, record)
    if any(home.glob('stop-*.json')):
        raise RuntimeError('Unexpected stop request. Inspect retained guest state')
    with control(home, record, peer_only=terminate is not None) as client:
        require_current(home, record)
        lease.check_scope(home)
        if record['phase'] != 'stopping':
            write_record(home / 'running.json', {**record, 'phase': 'stopping'})
        if terminate is not None:
            terminate()
        else:
            client.execute('system_powerdown')
