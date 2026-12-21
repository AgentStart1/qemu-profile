"""Seal new installations on first cold boot and verify managed QCOW2 chains."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import uuid

import guest_lease as lease
from guest_hardware import check_layout
from guest_reuse import check_endpoints, check_idle, check_installation, check_registration
from guest_registry import instance_binding, registered
from process_identity import write_record
from resource_ownership import defer_cancellation


LAYER = 'disk-layer.json'
PENDING = 'disk-layer.pending.json'
DISK = 'disk.qcow2'
BOOTSTRAP = 'layer-after-install.json'


def _image(config, *args):
    return subprocess.run([config.get('qemu_img', 'qemu-img'), *args], check=True,
                          stdout=subprocess.PIPE, timeout=3600).stdout


def _file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or path.is_symlink():
        raise ValueError('Expected a regular, local disk file')
    return info


def fingerprint(path):
    info = _file(path)
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def digest(path):
    result = hashlib.sha256()
    with path.open('rb') as data:
        for block in iter(lambda: data.read(4 * 1024 * 1024), b''):
            result.update(block)
    return result.hexdigest()


def info(config, disk, parent=None):
    """Inspect a closed disk without overriding image locks or probing other formats."""
    _file(disk)
    result = json.loads(_image(config, 'info', '-f', 'qcow2', '--output=json', '--backing-chain', disk))
    if not isinstance(result, list) or len(result) != (1 if parent is None else 2):
        raise ValueError('Unexpected QCOW2 backing chain depth')
    for image in result:
        details = image.get('format-specific', {}).get('data', {})
        if (image.get('format') != 'qcow2' or image.get('dirty-flag') or image.get('snapshots')
                or details.get('data-file') or details.get('corrupt') or image.get('encrypted')
                or not isinstance(image.get('virtual-size'), int) or image['virtual-size'] <= 0):
            raise ValueError('Use clean, self-contained QCOW2 files without internal snapshots')
    if result[-1].get('backing-filename'):
        raise ValueError('Expected a standalone base image')
    if parent is not None:
        leaf, base = result
        if (leaf.get('backing-filename-format') != 'qcow2'
                or Path(leaf.get('backing-filename', '')) != parent
                or Path(base['filename']).resolve() != parent
                or leaf['virtual-size'] != base['virtual-size']):
            raise ValueError('QCOW2 parent or virtual size changed')
    return result[0]['virtual-size']


def overlay(config, parent, disk):
    if os.path.lexists(disk):
        raise FileExistsError('Refusing to replace an existing work disk')
    # backing_fmt works across the change from -F to -B in qemu-img 11.
    _image(config, 'create', '-q', '-f', 'qcow2', '-b', parent, '-o', 'backing_fmt=qcow2', disk)
    info(config, disk, parent)
    _image(config, 'compare', '-q', disk, parent)


def readonly(path):
    path.chmod(stat.S_IRUSR)


def check_base(record, *, template=False):
    """Hash the full base when importing a template, not on routine starts."""
    modes = ('template',) if template else ('private', 'clone')
    if not isinstance(record, dict) or record.get('version') != 1 or record.get('mode') not in modes:
        raise ValueError('Unknown work disk format')
    base = Path(record.get('base', ''))
    if (not base.is_absolute() or base.resolve() != base or base.name != 'base.qcow2'
            or not re.fullmatch('[0-9a-f]{32}', base.parent.name)
            or not re.fullmatch('[0-9a-f]{64}', str(record.get('sha256', '')))
            or fingerprint(base) != record.get('fingerprint') or _file(base).st_nlink != 1
            or base.stat().st_mode & 0o222 or template and digest(base) != record['sha256']):
        raise ValueError('Missing, writable or changed QCOW2 base; restore the original version')
    return base


def check_disk(config, home):
    """Run under the launch guard, before opening any writable QEMU disk."""
    disk = home / DISK
    if os.path.lexists(home / PENDING):
        raise RuntimeError('Incomplete disk initialization. Inspect the installation state before starting')
    path = home / LAYER
    if not os.path.lexists(path):
        # Previous releases used a standalone disk. A lost receipt must not turn
        # an overlay into an unmanaged disk or silently accept a different chain.
        with disk.open('rb') as source:
            header = source.read(16)
        if header[:4] == b'QFI\xfb' and int.from_bytes(header[8:16], 'big'):
            raise ValueError('Unregistered backing file. Restore the disk-layer receipt')
        return None
    _file(path)
    record = json.loads(path.read_text(encoding='utf-8'))
    base = check_base(record)
    if (record.get('guest') != str(home.resolve()) or _file(disk).st_nlink != 1
            or record.get('leaf') != fingerprint(disk)[:2]
            or info(config, disk, base) != record.get('virtual_size')):
        raise ValueError('Work disk no longer matches its registered instance')
    if record['mode'] == 'clone' and not (home / 'installed.json').exists():
        if record.get('binding') != instance_binding(config):
            raise ValueError('Restore the original clone name and ports before first acceptance')
        if config['os'] != 'ubuntu':
            return record
        if config.get('acceptance'):
            raise ValueError('Ubuntu clone identity cannot be checked by custom acceptance')
        seed = home / 'seed.iso'
        _file(seed)
        if (not re.fullmatch('[0-9a-f]{32}', str(record.get('instance', '')))
                or record.get('seed_sha256') != digest(seed)):
            raise ValueError('Ubuntu clone identity or seed changed before first acceptance')
    return record


def finish_install(config, home):
    """Finish only an accepted new install. The caller holds the launch guard."""
    marker = home / BOOTSTRAP
    if not os.path.lexists(marker) or not (home / 'installed.json').is_file():
        return
    with lease.guard(home / lease.TEST), lease.guard(home / lease.STOP):
        check_layout(config)
        check_idle(home)
        if any(os.path.lexists(home / name) for name in (lease.SESSION, lease.TEST, 'running.json')):
            raise RuntimeError('New installation must be stopped before its first cold boot')
        check_registration(config, home)
        item = registered(home)
        if not item or item.get('clone'):
            raise ValueError('Expected a registered new installation')
        check_endpoints(item)
        check_endpoints(config)
        check_installation(config, home)
        _file(marker)
        original = json.loads(marker.read_text(encoding='utf-8'))
        lease.check_scope(home)
        if not os.path.lexists(home / LAYER) or os.path.lexists(home / PENDING):
            _seal_install(config, home, original)
        # A crash can leave the marker behind after the disk receipt was committed.
        record = check_disk(config, home)
        if not record or record['mode'] != 'private' or original != {'disk': record['fingerprint'][:2]}:
            raise RuntimeError('Disk receipt does not match this installation')
        marker.unlink()


def _install_record(config, home, original):
    """Derive the record from the installed bytes, even when resuming after a crash."""
    journal = home / PENDING
    disk = home / DISK
    pending = None
    if os.path.lexists(journal):
        _file(journal)
        pending = json.loads(journal.read_text(encoding='utf-8'))
        if not isinstance(pending, dict) or not isinstance(pending.get('base'), str):
            raise ValueError('Invalid installation journal')
        base = Path(pending['base'])
    else:
        base = home / 'bases' / uuid.uuid4().hex / 'base.qcow2'
    if (base.parent.parent != home / 'bases' or base.resolve() != base
            or base.name != 'base.qcow2' or not re.fullmatch('[0-9a-f]{32}', base.parent.name)):
        raise ValueError('Expected the private base directory inside the guest state')

    # Before the link exists, the original is still at disk.qcow2. After the
    # atomic swap only the base path refers to the installed bytes.
    source = base if pending and os.path.lexists(base) else disk
    before = fingerprint(source)
    if original != {'disk': before[:2]}:
        raise ValueError('Installed disk changed or journal belongs to another installation')
    if source == disk and _file(disk).st_nlink != 1:
        raise ValueError('Existing aliases to the writable guest disk')
    size = info(config, source)
    _image(config, 'check', '-q', '-f', 'qcow2', source)
    checksum = digest(source)
    if before != fingerprint(source):
        raise RuntimeError('Source changed while preparing base')
    record = {'version': 1, 'mode': 'private', 'guest': str(home.resolve()),
              'base': str(base), 'virtual_size': size, 'fingerprint': before, 'sha256': checksum}
    if pending is None:
        base.parent.mkdir(mode=0o700, parents=True)
        if base.parent.stat().st_dev != disk.stat().st_dev:
            raise ValueError('The private base must reside on the same filesystem as the work disk')
        write_record(journal, record)
    else:
        if 'leaf' in pending:
            record['leaf'] = pending['leaf']
        if record != pending:
            raise ValueError('Disk journal does not match this installation')
        receipt = home / LAYER
        if os.path.lexists(receipt):
            _file(receipt)
            if json.loads(receipt.read_text(encoding='utf-8')) != record:
                raise ValueError('Disk receipt conflicts with the installation journal')
    return record


def _seal_install(config, home, original):
    record = _install_record(config, home, original)
    base = Path(record['base'])
    disk = home / DISK
    journal = home / PENDING
    lease.check_scope(home)
    # A hard link preserves the complete original without a copy or a gap in
    # disk.qcow2. Only the verified leaf may replace its old directory entry.
    if not os.path.lexists(base):
        if fingerprint(disk) != record['fingerprint'] or _file(disk).st_nlink != 1:
            raise RuntimeError('Original work disk changed')
        os.link(disk, base)
    if fingerprint(base) != record['fingerprint']:
        raise RuntimeError('Interrupted transition no longer owns the original image')
    if disk.samefile(base):
        if _file(base).st_nlink != 2:
            raise RuntimeError('Unexpected alias to the base')
        # Never reopen a partial image from a killed qemu-img writer. Each
        # attempt owns a new name and validates it before recording its ID.
        with tempfile.TemporaryDirectory(prefix='.layer-', dir=home) as scratch:
            staged = Path(scratch) / DISK
            overlay(config, base, staged)
            record['leaf'] = fingerprint(staged)[:2]
            write_record(journal, record)
            with defer_cancellation():
                lease.check_scope(home)
                if (not disk.samefile(base) or fingerprint(base) != record['fingerprint']
                        or _file(staged).st_nlink != 1 or fingerprint(staged)[:2] != record['leaf']):
                    raise RuntimeError('Disk changed before overlay commit')
                os.replace(staged, disk)
    if (_file(base).st_nlink != 1 or _file(disk).st_nlink != 1
            or fingerprint(disk)[:2] != record.get('leaf') or info(config, disk, base) != record['virtual_size']):
        raise RuntimeError('Unverified disk handoff')
    readonly(base)
    check_base(record)
    lease.check_scope(home)
    write_record(home / LAYER, record)
    journal.unlink()
