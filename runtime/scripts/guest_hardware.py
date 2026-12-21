"""Admission rules for custom QEMU arguments and the actual managed system disk."""
from pathlib import Path
import re


def options(args):
    for i, arg in enumerate(args):
        if arg.startswith('-'):
            name, _, inline = arg.lstrip('-').partition('=')
            yield name, inline or (args[i + 1] if i + 1 < len(args) else '')


def check_config(path, *, required=False, layered=False):
    """Allow device-only readconfig files. Never log their private values."""
    path = Path(path)
    if not required and not path.exists():
        return
    section = ''
    for line in path.read_text(encoding='utf-8-sig').splitlines():
        header = re.match(r'^\s*\[\s*([\w.-]+)', line)
        if header:
            section = header[1]
            if section in {'smp-opts', 'memory', 'accel', 'mon'}:
                raise ValueError('Use explicit profile resources and the managed monitor')
            if layered and section in {'drive', 'blockdev'}:
                raise ValueError('Declare all layered guest drives in hardware_args')
        if section == 'machine' and re.match(r'^\s*(accel|memory|smp|memdev)\s*=', line):
            raise ValueError('Use explicit profile CPU, memory and accelerator values')


def check_drives(args, disk, variables, *, require_files=False, require_config=False):
    """Exactly one persistent primary disk. Other writable files must be per guest."""
    instances = 0
    connections = [part[6:] for name, value in options(args) if name == 'device'
                   for part in value.replace(',,', '\0').split(',') if part.startswith('drive=')]
    for option, value in options(args):
        if option in {'hda', 'hdb', 'hdc', 'hdd', 'fda', 'fdb', 'sd', 'mtdblock', 'pflash',
                      'blockdev', 'snapshot', 'loadvm', 'incoming', 'set'}:
            raise ValueError('Use explicit independent -drive media for managed disks')
        if option == 'readconfig':
            check_config(value, required=require_files or require_config, layered=True)
        if option != 'drive':
            continue
        fields = {}
        for part in value.replace(',,', '\0').split(','):
            name, equals, field = part.partition('=')
            if not equals or name in fields or name.startswith(('file.', 'backing.')):
                raise ValueError('Ambiguous managed drive options')
            fields[name] = field.replace('\0', ',')
        filename = fields.get('file')
        if not filename:
            raise ValueError('Specify each managed drive file')
        if ('read-only' in fields and 'readonly' in fields) or 'auto-read-only' in fields:
            raise ValueError('Use an unambiguous drive write policy')
        readonly = fields.get('read-only', fields.get('readonly', 'off'))
        if filename == disk:
            instances += 1
            if (fields.get('format') != 'qcow2' or fields.get('snapshot', 'off') != 'off'
                    or readonly != 'off' or 'backing' in fields or fields.get('media', 'disk') != 'disk'
                    or fields.get('if') == 'pflash'):
                raise ValueError('The work disk must be a persistent writable QCOW2 drive')
            if fields.get('if') == 'none' and (not fields.get('id') or connections.count(fields['id']) != 1):
                raise ValueError('Attach the managed work disk to exactly one device')
        elif readonly == 'on':
            continue
        elif (fields.get('snapshot') == 'on' and fields.get('format') == 'raw'
              and fields.get('id') == 'opencore' and fields.get('if') == 'none'):
            continue
        elif Path(filename) == Path(variables) and fields.get('if') == 'pflash':
            path = Path(filename)
            if require_files and (path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1):
                raise ValueError('Missing or shared writable firmware variables')
        else:
            raise ValueError('Unexpected shared writable drive')
    if instances != 1:
        raise ValueError('Expected exactly one managed work disk')


def hardware_arguments(config, home):
    disk = str(home / 'disk.qcow2').replace(',', ',,')
    port = str(config.get('ssh_port', ''))
    hardware = config.get('hardware_args') or [
        '-drive', 'file={disk},format=qcow2,if=ide',
        '-netdev', 'user,id=worknet,hostfwd=tcp:127.0.0.1:{ssh_port}-:22',
        '-device', 'e1000,netdev=worknet']
    return [v.replace('{state}', str(home)).replace('{disk}', disk).replace('{ssh_port}', port)
            for v in hardware]


def check_layout(config, *, installing=False, require_config=True, require_files=False):
    home = Path(config.get('state_dir', '.'))
    args = hardware_arguments(config, home) + config.get('qemu_args', [])
    if installing:
        args.extend(v.replace('{state}', str(home)).replace('{seed}', str(home / 'seed'))
                    for v in config.get('install_args', []))
    check_drives(args, str(home / 'disk.qcow2'), str(home / 'vars.fd'),
                 require_config=require_config, require_files=require_files)
