"""A durable native report handoff shared by the initial runner and explicit recovery."""
import hashlib
import json
import os
from pathlib import Path
import re
import sys

from guest_lease import location
from process_identity import write_record


def digest(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def validate_files(sources, reports):
    reserved = ['stdout.log', 'stderr.log', 'transport-error.log', 'exit-code.txt', 'runtime',
                'recovery.json', 'missing-reports.json', 'transport']
    names = [source.name for source in sources] + reports + reserved
    if (any(not isinstance(name, str) or not re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9._+-]*', name)
            or name.endswith('.') or re.fullmatch(r'(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])', name.partition('.')[0])
            for name in names)
            or len({name.lower() for name in names}) != len(names)):
        raise ValueError('Use distinct simple file names for native artifacts and reports')
    if any(not source.is_file() for source in sources):
        raise ValueError('Provide prebuilt regular files')


def manifest(token, output, reports):
    validate_files([], reports)
    return {'directory': '/tmp/qemu-test.' + token, 'unit': 'qemu-test-' + token + '.service',
            'reports': reports, 'destination': location(output)}


def _missing_checksum(missing):
    return hashlib.sha256(json.dumps({'missing': missing}).encode('ascii')).hexdigest()


def verify_delivery(output, plan, receipt, *, allow_lost=False):
    """Check the original transfer inventory. Never rebuild it from whatever files remain."""
    names = ['stdout.log', 'stderr.log', *plan['reports']]
    files = receipt['files']
    status = receipt['status']
    if (not isinstance(files, dict) or 'exit-code.txt' not in files
            or set(files) - {*names, 'exit-code.txt', 'missing-reports.json'}
            or type(status) is not int or not 0 <= status <= 255):
        raise ValueError('Invalid native report receipt')
    missing = [name for name in names if name not in files]
    if (files.get('missing-reports.json') != (_missing_checksum(missing) if missing else None)
            or missing and not status):
        raise ValueError('Inconsistent missing report record')
    complete = True
    for name in [*names, 'exit-code.txt', 'missing-reports.json']:
        target = output / name
        if target.is_symlink():
            raise ValueError('Invalid report path')
        if not target.exists() and name in files and allow_lost:
            complete = False
            continue
        if (target.exists() != (name in files)
                or name in files and (not target.is_file() or digest(target) != files[name])):
            raise RuntimeError('Collected results changed before cleanup')
    return complete


def collect(output, plan, raw_status, transport, shell, verify, *, original=None):
    """A crash leaves only complete, verified files at their final names."""
    if not re.fullmatch(rb'[0-9]{1,3}', raw_status) or int(raw_status) > 255:
        raise RuntimeError('Invalid native test exit status')
    status = int(raw_status)
    reports = plan['reports']
    root = plan['directory']
    checksums = {}
    missing = []

    def expect(name, checksum):
        if original is not None and original['files'].get(name) != checksum:
            raise RuntimeError('Collected results changed before cleanup')
        if checksum is not None:
            checksums[name] = checksum

    # One private, non-report name per reservation. A killed SCP must not
    # expose a truncated XML file to recursive test report collectors.
    part = output / ('.' + Path(root).name + '.part')
    if part.is_symlink() or (part.exists() and (not part.is_file() or part.stat().st_nlink != 1)):
        raise RuntimeError('Unexpected native transfer staging file')
    part.unlink(missing_ok=True)
    for name in ['exit-code.txt', 'stdout.log', 'stderr.log', *reports]:
        local = output / name
        if local.is_symlink() or (local.exists() and not local.is_file()):
            raise RuntimeError('Invalid native report destination')
        if name == 'exit-code.txt':
            code = str(status).encode('ascii') + b'\n'
            expected = hashlib.sha256(code).hexdigest()
            expect(name, expected)
            part.write_bytes(code)
        else:
            target = root + '/' + name
            checksum = shell(f'if test -f {target} && ! test -L {target}; then sha256sum -- {target}; '
                             f'else test ! -e {target} && ! test -L {target}; fi')
            expected = checksum.split()[0].decode('ascii') if checksum else None
            expect(name, expected)
            if expected is None:
                missing.append(name)
                continue
            if local.is_file() and digest(local) == expected:
                continue
            verify()
            transport.run([*transport.scp(), transport.target + ':' + target, str(part)],
                          operation='report download')
            if digest(part) != expected:
                raise RuntimeError('Native report checksum mismatch')
        if local.exists():
            if digest(local) != expected:
                raise RuntimeError('Existing native report differs; preserve both copies for inspection')
            part.unlink()
        else:
            os.replace(part, local)
    if missing:
        expect('missing-reports.json', _missing_checksum(missing))
        if not (output / 'missing-reports.json').exists():
            write_record(output / 'missing-reports.json', {'missing': missing})
        print('Missing native reports: ' + ', '.join(missing), file=sys.stderr)
    receipt = {'destination': plan['destination'], 'reports': reports,
               'status': status or int(bool(missing)), 'files': checksums}
    verify_delivery(output, plan, receipt)
    return receipt
