"""Guest-side readiness for the isolated Linux desktop, independent of test drivers."""
import json
import os
from pathlib import Path
import sys
import time


ROOT = Path(__file__).resolve().parent
READY = ROOT / 'state/desktop-ready.json'


def started(pid):
    if type(pid) is not int or pid <= 0:
        raise ValueError('Invalid desktop process')
    fields = Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()
    if fields[0] in ('Z', 'X'):
        raise ValueError('Desktop process exited')
    return fields[19]


def identity(session, service):
    return {'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
            'pid': session, 'start': started(session),
            'service': service, 'service_start': started(service)}


def wait_unlocked(service):
    from gi.repository import Gio, GLib
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)

    def query(destination, path, interface, method, args):
        result = bus.call_sync(destination, path, interface, method, args, None,
                               Gio.DBusCallFlags.NO_AUTO_START, 1000, None)
        return result.unpack()[0]

    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        started(service)
        try:
            owner = query('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                          'GetConnectionUnixProcessID', GLib.Variant('(s)', ('org.freedesktop.secrets',)))
            if owner != service:
                raise RuntimeError('Unexpected service on isolated desktop bus')
            locked = query('org.freedesktop.secrets', '/org/freedesktop/secrets/collection/login',
                           'org.freedesktop.DBus.Properties', 'Get',
                           GLib.Variant('(ss)', ('org.freedesktop.Secret.Collection', 'Locked')))
            if locked is False:
                return
        except GLib.Error:
            pass  # The bus name and login collection appear asynchronously.
        time.sleep(.1)
    raise TimeoutError('Desktop login collection did not unlock')


def publish(session, service):
    expected = identity(session, service)
    wait_unlocked(service)
    if identity(session, service) != expected:
        raise RuntimeError('Desktop process changed during setup')
    geometry = json.loads((ROOT / 'desktop.json').read_text())
    temporary = READY.with_suffix(f'.{session}.tmp')
    temporary.write_text(json.dumps(dict(expected, width=geometry['width'], height=geometry['height'],
                                          isolated=True)))
    temporary.replace(READY)


def verify():
    current = json.loads(READY.read_text())
    expected = json.loads((ROOT / 'desktop.json').read_text())
    if (current['width'] != expected['width'] or current['height'] != expected['height']
            or any(current[k] != v for k, v in identity(current['pid'], current['service']).items())):
        raise ValueError('Stale or incompatible desktop session')


def clear(session):
    if READY.exists() and json.loads(READY.read_text())['pid'] == session:
        READY.unlink(missing_ok=True)


if __name__ == '__main__':
    operation, pid, *rest = sys.argv[1:]
    if int(pid) != os.getppid():
        raise ValueError('Expected desktop parent process')
    if operation == 'publish':
        publish(int(pid), int(rest[0]))
    elif operation == 'clear':
        clear(int(pid))
    else:
        raise ValueError('Expected publish or clear')
