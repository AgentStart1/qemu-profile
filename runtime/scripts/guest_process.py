"""Spawn work QEMU without a pipe, console or foreground process group dependency."""
import os
import subprocess


def _job_limits():
    import ctypes
    from ctypes import wintypes

    class BasicLimit(ctypes.Structure):
        _fields_ = [('process_time', ctypes.c_int64), ('job_time', ctypes.c_int64),
                    ('flags', wintypes.DWORD), ('min_size', ctypes.c_size_t), ('max_size', ctypes.c_size_t),
                    ('active', wintypes.DWORD), ('affinity', ctypes.c_size_t),
                    ('priority', wintypes.DWORD), ('scheduling', wintypes.DWORD)]

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    member = wintypes.BOOL()
    if not kernel.IsProcessInJob(ctypes.c_void_p(-1), None, ctypes.byref(member)):
        raise ctypes.WinError(ctypes.get_last_error())
    if not member.value:
        return 0
    limits = BasicLimit()
    if not kernel.QueryInformationJobObject(None, 2, ctypes.byref(limits), ctypes.sizeof(limits), None):
        raise ctypes.WinError(ctypes.get_last_error())
    return limits.flags


def _breakaway(limits):
    kill_on_close, silent, allowed = 0x2000, 0x1000, 0x800
    if limits & silent or not limits & kill_on_close:
        return False
    if not limits & allowed:
        raise RuntimeError('This Windows job terminates child processes on exit. Use an independent terminal')
    return True


def spawn(command, log, environment):
    flags = 0
    if os.name == 'nt':
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        if _breakaway(_job_limits()):
            flags |= subprocess.CREATE_BREAKAWAY_FROM_JOB
    return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=environment,
                            close_fds=True, start_new_session=os.name != 'nt', creationflags=flags)
