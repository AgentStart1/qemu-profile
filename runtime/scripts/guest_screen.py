"""Bounded read-only QMP screen capture for a registered, verified work guest."""
import base64
from pathlib import Path
import re
import tempfile

from guest_qmp import Qmp
from guest_registry import entries, state
from process_identity import identity, owns_listeners


def capture(identifier):
    if not re.fullmatch('[a-f0-9]{24}', identifier):
        raise ValueError('Invalid guest identifier')
    item = next((entry for entry in entries() if entry['id'] == identifier), None)
    if item is None or not item['graphical']:
        raise ValueError('No registered graphical guest')
    if not item.get('qmp_capture', True):
        raise ValueError('GPU scanout has no QMP surface; use native Appium screenshots')
    phase, record = state(item)
    if phase not in {'booting', 'ready', 'paused'} or record is None:
        raise ValueError('Guest is not verified and running')
    if not owns_listeners(record['pid'], {item['qmp_port']}):
        raise ValueError('QMP listener does not belong to this guest')
    # Temp files are private, bounded and removed even when capture fails. The
    # panel receives only PNG data, never a host path or a general QMP endpoint.
    with tempfile.TemporaryDirectory(prefix='screen-', dir=item['state_dir']) as temporary:
        path = Path(temporary) / 'screen.png'
        client = Qmp(item['qmp_port'])
        try:
            client.execute('screendump', {'filename': str(path), 'format': 'png'})
        finally:
            client.close()
        if identity(record['pid']) != record['identity']:
            raise ValueError('Guest process changed during capture')
        if not path.is_file() or path.stat().st_size > 8 * 1024 * 1024:
            raise ValueError('Screen unavailable or exceeds capture limit')
        data = path.read_bytes()
        if not data.startswith(b'\x89PNG\r\n\x1a\n'):
            raise ValueError('Invalid screen image')
    return {'guestId': identifier, 'mimeType': 'image/png', 'data': base64.b64encode(data).decode()}
