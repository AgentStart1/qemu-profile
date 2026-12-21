"""QMP transport for work guests. Lifecycle commands use a private local socket."""
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import time

from process_identity import identity


def endpoint(home, launch):
    if not re.fullmatch('[0-9a-f]{32}', launch):
        raise ValueError('Invalid QMP launch identifier')
    # Both supported hosts have a 108-byte sockaddr_un.sun_path, including NUL.
    for directory in (home / '.qmp', Path.home() / '.qemu-guests/qmp'):
        path = directory / launch / 's'
        if len(os.fsencode(path)) < 108:
            return path
    raise ValueError('No short private path for QMP. Use a shorter state_dir')


def check_directory(directory):
    info = directory.lstat()
    if (not stat.S_ISDIR(info.st_mode)
            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or os.name != 'nt' and (info.st_uid != os.getuid() or info.st_mode & 0o077)):
        raise ValueError('QMP directory must be private and local')


def remove_endpoint(home, launch):
    """Only remove the socket of a confirmed exited launch, never a regular file."""
    path = endpoint(home, launch)
    try:
        info = path.lstat()
    except FileNotFoundError:
        if path.parent.name == launch:
            try:
                path.parent.rmdir()
            except FileNotFoundError:
                pass
        return
    if not (stat.S_ISSOCK(info.st_mode) or getattr(info, 'st_reparse_tag', 0) == 0x80000023):
        raise RuntimeError('Unexpected QMP socket file. Inspect retained state')
    check_directory(path.parent)
    with socket.socket(getattr(socket, 'AF_UNIX', 1), socket.SOCK_STREAM) as client:
        client.settimeout(3)
        try:
            _connect(client, path)
        except FileNotFoundError:
            return
        except OSError as error:
            if error.errno not in (errno.ECONNREFUSED, 10061):  # WSAECONNREFUSED
                raise
        else:
            raise RuntimeError('QMP socket still in use. Inspect retained state')
    if not os.path.samestat(info, path.lstat()):
        raise RuntimeError('QMP socket changed during recovery')
    path.unlink()
    if path.parent.name == launch:
        path.parent.rmdir()


def _windows_connect(client, path):
    # CPython on Windows does not expose AF_UNIX addresses or the peer PID ioctl.
    import ctypes
    import select
    winsock = ctypes.WinDLL('Ws2_32')
    fd = ctypes.c_size_t(client.fileno())
    address = struct.pack('=H108s', 1, os.fsencode(path))
    if winsock.connect(fd, address, len(address)):
        error = winsock.WSAGetLastError()
        if error != 10035:  # WSAEWOULDBLOCK on a non-blocking socket
            raise OSError(error, 'Cannot connect to local QMP')
        _, writable, failed = select.select([], [client], [client], client.gettimeout())
        if not writable and not failed:
            raise TimeoutError('Local QMP connection timed out')
        error = client.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
        if error:
            raise OSError(error, 'Cannot connect to local QMP')
        if failed:
            raise OSError('Local QMP connection unavailable')
    pid, size = ctypes.c_ulong(), ctypes.c_ulong()
    # SIO_AF_UNIX_GETPEERPID from afunix.h
    if winsock.WSAIoctl(fd, 0x58000100, None, 0, ctypes.byref(pid), 4, ctypes.byref(size), None, None):
        raise OSError(winsock.WSAGetLastError(), 'Cannot verify QMP peer')
    return pid.value


def _connect(client, path):
    if os.name == 'nt':
        return _windows_connect(client, path)
    client.connect(str(path))
    credentials = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    return struct.unpack('3i', credentials)[0]


def _timeout(deadline):
    remaining = 3 if deadline is None else min(3, deadline - time.monotonic())
    if remaining <= 0:
        raise TimeoutError('QMP query budget exhausted')
    return remaining


@contextmanager
def control(home, record, *, peer_only=False, deadline=None):
    """Verify the OS peer on the actual command stream, before sending any bytes."""
    path = endpoint(home, record['launch'])
    check_directory(path.parent)
    with socket.socket(getattr(socket, 'AF_UNIX', 1), socket.SOCK_STREAM) as client:
        client.settimeout(_timeout(deadline))
        if (_connect(client, path) != record['pid']
                or identity(record['pid']) != record['identity']):
            raise RuntimeError('QMP peer does not match the recorded QEMU process')
        if peer_only:
            # Force stop requires verified ownership even when QEMU cannot answer QMP.
            yield None
            return
        qmp = Qmp(client, deadline=deadline)
        try:
            yield qmp
        finally:
            qmp.close()


class Qmp:
    def __init__(self, endpoint, *, deadline=None):
        self.socket = (socket.create_connection(('127.0.0.1', endpoint), timeout=3)
                       if isinstance(endpoint, int) else endpoint)
        self.deadline = deadline
        self.socket.settimeout(_timeout(deadline))
        self.buffer = bytearray()
        try:
            greeting = self.read()
            if not isinstance(greeting, dict) or 'QMP' not in greeting:
                raise ValueError('Invalid QMP greeting')
            self.execute('qmp_capabilities')
        except BaseException:
            self.close()
            raise

    def read(self):
        # A frame can span many receives. Per-read inactivity timeouts alone
        # would let a fragmented reply outlive the entire snapshot budget.
        limit = 1024 * 1024
        offset = 0
        while True:
            if self.deadline is not None:
                self.socket.settimeout(_timeout(self.deadline))
            end = self.buffer.find(b'\n', offset)
            if end >= 0:
                line = self.buffer[:end]
                del self.buffer[:end + 1]
                return json.loads(line)
            offset = len(self.buffer)
            if offset >= limit:
                raise ValueError('QMP response too large')
            chunk = self.socket.recv(min(65536, limit - offset))
            if not chunk:
                raise ValueError('Incomplete QMP response')
            self.buffer.extend(chunk)

    def execute(self, command, arguments=None):
        if self.deadline is not None:
            self.socket.settimeout(_timeout(self.deadline))
        request = {'execute': command}
        if arguments is not None:
            request['arguments'] = arguments
        self.socket.sendall(json.dumps(request).encode() + b'\r\n')
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            response = self.read()
            if not isinstance(response, dict):
                raise ValueError('Invalid QMP response')
            if 'error' in response:
                error = response['error']
                kind = error.get('class', 'unknown') if isinstance(error, dict) else 'unknown'
                raise RuntimeError('QMP command failed: ' + str(kind))
            if 'return' in response:
                return response['return']
        raise TimeoutError('QMP response timed out')

    def close(self):
        self.socket.close()
