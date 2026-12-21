"""Bounded read-only observations using the installed guest ownership protocol."""
import json
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import socket
import sys
import time

import guest_registry
from guest_screen import capture


def reachable(port, ssh=False):
    if not port:
        return None
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=0.35) as client:
            return not ssh or client.recv(256).startswith(b'SSH-')
    except OSError:
        return False


def inspect(item, deadline):
    home = Path(item['state_dir'])
    if guest_registry.identifier_for(home) != item['id']:
        return {'state': 'unknown'}
    if item['alpine']:
        # Use the same native identity and partial-publication checks as stop.
        from vm_lifecycle import state_module
        locks = home.parent.parent / 'run'
        state = state_module.State(SimpleNamespace(name=home.name, owner=None, vm_dir=home.parent,
            run_dir=locks, active_lock=locks / 'active-vm.lock', state_guard=locks / 'vm-state.guard'))
        busy = state.operation.exists()
        try:
            record = state.process_record() or {}
        except state_module.StateError:
            return {'state': 'unknown', 'busy': busy}
        phase = 'running' if record else 'stopped'
        if not record and state_module.read(state.active / 'vm-name') == home.name:
            phase = 'recovery-required'
    else:
        phase, current = guest_registry.state(item, deadline=deadline)
        record = current or {}
        busy = any((home / lock).exists() for lock in ('test-environment.lock', 'session.lock', 'stop.lock'))
    result = {'state': phase, 'pid': record.get('pid'), 'launch': record.get('launch'),
              'busy': busy, 'dedicated': (home / 'dedicated.json').exists(),
              'accelerator': (record.get('runtime') or {}).get('accelerator')}
    if phase in ('running', 'ready') and time.monotonic() < deadline:
        result['sshReady'] = reachable(item['ssh'], ssh=True)
        result['serviceReady'] = reachable(item['service'])
    return result


def safe_state(item, deadline):
    try:
        return item['id'], inspect(item, deadline)
    except (OSError, ValueError, KeyError, RuntimeError, TypeError):
        return item['id'], {'state': 'unknown'}


if __name__ == '__main__':
    if sys.argv[1:] == ['snapshot']:
        items = json.load(sys.stdin)
        limit = time.monotonic() + 3
        with ThreadPoolExecutor(max_workers=8) as pool:
            print(json.dumps(dict(pool.map(lambda item: safe_state(item, limit), items))))
    elif len(sys.argv) == 3 and sys.argv[1] == 'screen':
        import base64
        sys.stdout.buffer.write(base64.b64decode(capture(sys.argv[2])['data']))
    else:
        sys.exit('Unknown observation')
