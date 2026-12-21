"""Native process identity and signalling, shared by QEMU and gvproxy."""
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from typing import Callable
import ctypes
import math
import os
from pathlib import Path
import re
import signal
import socket
import struct
import subprocess
import shutil
import time

TIMEOUT = 2


def _check_pid(pid):
    if type(pid) is not int or not 0 < pid < 2**32:
        raise ValueError("Invalid native process ID")


@contextmanager
def _windows_process(pid, *, terminate=False):
    """Pin one process object. Only a missing PID is equivalent to an exited process."""
    _check_pid(pid)  # Reject truncation to a different DWORD before opening a handle.
    from ctypes import wintypes as win
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = win.HANDLE
    kernel.OpenProcess.argtypes = [win.DWORD, win.BOOL, win.DWORD]
    kernel.CloseHandle.argtypes = [win.HANDLE]
    kernel.WaitForSingleObject.argtypes = [win.HANDLE, win.DWORD]
    kernel.WaitForSingleObject.restype = win.DWORD
    kernel.QueryFullProcessImageNameW.argtypes = [win.HANDLE, win.DWORD, win.LPWSTR, ctypes.POINTER(win.DWORD)]
    kernel.GetProcessTimes.argtypes = [win.HANDLE] + [ctypes.POINTER(win.FILETIME)] * 4
    kernel.TerminateProcess.argtypes = [win.HANDLE, win.UINT]
    access = 0x1000 | 0x100000  # PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE
    handle = kernel.OpenProcess(access | (1 if terminate else 0), False, pid)
    if not handle:
        error = ctypes.get_last_error()
        if error != 87:  # ERROR_INVALID_PARAMETER for a PID that no longer exists
            raise OSError(error, "Cannot open native process")
    try:
        yield kernel, handle
    finally:
        if handle:
            kernel.CloseHandle(handle)


def _windows_exited(kernel, handle, seconds=0):
    # ExitProcess publishes the exit code before signalling the process object.
    # During that interval QEMU may still own its TCP monitor.
    if not handle:
        return True
    # A non-positive profile timeout means a single probe. Never wrap a
    # negative millisecond count into an unsigned Windows timeout.
    seconds = max(0, seconds)
    deadline = time.monotonic() + seconds
    remaining = seconds
    while True:
        # Bound each native wait so Python can deliver cancellation on the main thread.
        result = kernel.WaitForSingleObject(handle, min(250, math.ceil(remaining * 1000)))
        if result == 0:  # WAIT_OBJECT_0
            return True
        if result != 258:  # WAIT_TIMEOUT
            raise OSError(ctypes.get_last_error(), "Cannot confirm native process exit")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False


def _windows_start(kernel, handle):
    from ctypes import wintypes as win
    if _windows_exited(kernel, handle):
        return None
    creation, end, cpu, user = (win.FILETIME() for _ in range(4))
    if not kernel.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(end),
                                  ctypes.byref(cpu), ctypes.byref(user)):
        error = ctypes.get_last_error()
        if _windows_exited(kernel, handle):
            return None
        raise OSError(error, "Cannot verify native process start time")
    return (creation.dwHighDateTime << 32) | creation.dwLowDateTime


def _windows_identity(kernel, handle):
    from ctypes import wintypes as win
    creation = _windows_start(kernel, handle)
    if creation is None:
        return None
    size = win.DWORD(32768)
    name = ctypes.create_unicode_buffer(size.value)
    if not kernel.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size)):
        error = ctypes.get_last_error()
        if _windows_exited(kernel, handle):
            return None
        raise OSError(error, "Cannot verify native executable")
    return [os.path.normcase(name.value), creation]


def identity(pid):
    if os.name == "nt":
        with _windows_process(pid) as (kernel, handle):
            return _windows_identity(kernel, handle)
    _check_pid(pid)
    try:
        stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        if stat[0] == "Z":
            return None
        return [os.path.realpath(f"/proc/{pid}/exe"), stat[19]]
    except FileNotFoundError:
        return None


def process_start(pid):
    """Check retirement only. A matching start time alone never authorizes signalling."""
    if os.name == "nt":
        # Executable lookup may already fail while the process is still exiting.
        with _windows_process(pid) as (kernel, handle):
            return _windows_start(kernel, handle)
    current = identity(pid)
    return current[1] if current else None


@dataclass(frozen=True)
class ProcessTarget:
    """Bound operations valid only while process_target holds the native reference."""
    wait: Callable[[float], bool]
    terminate: Callable[[], None] | None = None
    kill: Callable[[], None] | None = None


def _wait_posix(record, seconds):
    deadline = time.monotonic() + seconds
    while process_start(record["pid"]) == record["identity"][1]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(.1, remaining))
    return True


@contextmanager
def process_target(record, *, force=False):
    """Pin the original process before dispatch. Never signal via a bare PID."""
    pid = record["pid"]
    if os.name == "nt":
        with _windows_process(pid, terminate=force) as (kernel, handle):
            current = _windows_identity(kernel, handle)
            if current is None:
                yield None
                return
            if current != record["identity"]:
                raise RuntimeError("Process identity changed before shutdown")

            def request():
                if not kernel.TerminateProcess(handle, 1):
                    raise OSError(ctypes.get_last_error(), "Cannot terminate owned process")

            yield ProcessTarget(partial(_windows_exited, kernel, handle), request if force else None)
        return

    _check_pid(pid)
    wait = partial(_wait_posix, record)
    if not force:
        yield ProcessTarget(wait)
        return
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        yield None
        return
    try:
        def request(number):
            current = identity(pid)
            if current is None:
                return
            if current != record["identity"]:
                raise RuntimeError("Process identity changed; refusing to signal another process")
            try:
                signal.pidfd_send_signal(fd, number)
            except ProcessLookupError:
                # The target can exit between the identity check and the syscall.
                if identity(pid) is not None:
                    raise

        yield ProcessTarget(wait, partial(request, signal.SIGTERM), partial(request, signal.SIGKILL))
    finally:
        os.close(fd)


def terminate(record, timeout=10):
    """Synchronous termination for callers that do not manage a separate wait phase."""
    with process_target(record, force=True) as target:
        if target is None:
            return
        target.terminate()
        if not target.wait(timeout):
            if target.kill is None:
                raise RuntimeError("Owned process did not exit; retaining ownership state")
            target.kill()


def write_record(path, record):
    """Replace a complete ownership record atomically."""
    import json
    import tempfile
    descriptor, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as output:
            json.dump(record, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _windows_listeners():
    """Snapshot IPv4 TCP listeners without starting a shell under a guest lock."""
    table = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    table.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong), ctypes.c_int,
                      ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong)
    table.restype = ctypes.c_ulong
    size = ctypes.c_ulong(65536)
    for _ in range(3):  # The table can grow between the size query and the copy.
        data = ctypes.create_string_buffer(size.value)
        status = table(data, ctypes.byref(size), False, socket.AF_INET, 3, 0)  # TCP_TABLE_OWNER_PID_LISTENER
        if status != 122:  # ERROR_INSUFFICIENT_BUFFER
            break
    if status:
        raise OSError(status, "Cannot inspect native TCP listeners")
    count, = struct.unpack_from("=I", data)
    row = struct.Struct("=I4sI4sII")  # MIB_TCPROW_OWNER_PID
    for i in range(count):
        _, address, port, _, _, pid = row.unpack_from(data, 4 + i * row.size)
        yield socket.inet_ntoa(address), socket.ntohs(port & 0xffff), pid


def _linux_listeners(table="tcp"):
    for row in Path("/proc/net", table).read_text().splitlines()[1:]:
        fields = row.split()
        if fields[3] == "0A":  # TCP_LISTEN
            address, port = fields[1].split(":")
            yield address, int(port, 16), fields[9]


def listener_pids(port, *, deadline=None):
    """Return listener PIDs, an empty set if none, or None if inspection failed.

    The snapshot cannot authorize signalling a process or reclaiming a port.
    """
    try:
        if os.name == "nt":
            return {pid for address, local, pid in _windows_listeners()
                    if local == port and address in ("127.0.0.1", "0.0.0.0")}
        # Minimal Linux guests may not ship iproute2. Use the kernel table to
        # distinguish an empty listener set from missing owner information.
        if not any(local == port and address in ("0100007F", "00000000")
                   for address, local, _ in _linux_listeners()):
            try:
                if any(local == port for _, local, _ in _linux_listeners("tcp6")):
                    return None  # A dual-stack listener can occupy the IPv4 port.
            except FileNotFoundError:
                pass  # IPv6 disabled
            return set()
        timeout = TIMEOUT if deadline is None else min(TIMEOUT, deadline - time.monotonic())
        if timeout <= 0:
            return None
        result = subprocess.run(["ss", "-Hlnpt4", f"sport = :{int(port)}"],
                                check=True, capture_output=True, timeout=timeout)
        owners = set()
        for line in result.stdout.splitlines():
            fields = line.split()
            if len(fields) > 3 and fields[3] in (f"127.0.0.1:{port}".encode(), f"0.0.0.0:{port}".encode()):
                matches = re.findall(rb"\bpid=(\d+),fd=", line)
                if not matches:
                    return None
                owners.update(map(int, matches))
        return owners or None
    except (OSError, subprocess.SubprocessError, ValueError, IndexError, struct.error):
        return None


def owns_listeners(pid, ports):
    """Prove readiness belongs to the launched process, not a racing port owner."""
    if os.name == "nt":
        found = {port for address, port, owner in _windows_listeners()
                 if owner == pid and address == "127.0.0.1"}
        return set(ports).issubset(found)
    sockets = set()
    for entry in Path(f"/proc/{pid}/fd").iterdir():
        try:
            link = os.readlink(entry)
        except FileNotFoundError:
            continue
        if link.startswith("socket:["):
            sockets.add(link[8:-1])
    found = {port for address, port, inode in _linux_listeners()
             if address == "0100007F" and inode in sockets}
    return set(ports).issubset(found)


def windows_pid(pid, strict=False):
    """Translate a Git Bash/MSYS PID before verifying its native executable."""
    try:
        ps = os.environ.get("QEMU_MSYS_PS_BIN") or shutil.which("ps")
        if not ps:
            bash = shutil.which("bash")
            candidate = Path(bash).resolve().parent.parent / "usr/bin/ps.exe" if bash else None
            ps = str(candidate) if candidate and candidate.is_file() else "ps"
        result = subprocess.run([ps, "-W"], capture_output=True, text=True,
                                timeout=TIMEOUT, check=True)
        for line in result.stdout.splitlines():
            fields = line.split()
            if len(fields) >= 4 and fields[0] == str(pid) and fields[3].isdecimal():
                return int(fields[3])
    except (OSError, subprocess.SubprocessError):
        if strict:
            raise
    return pid
