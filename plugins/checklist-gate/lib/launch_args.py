"""The launch arguments of the Claude Code process that runs this hook."""

import os
import subprocess
import sys
from typing import List, Optional

# Design value: how far up the process tree to look for the session's process.
_MAX_ANCESTORS = 8
_PS_TIMEOUT_SECONDS = 5


def _parent_of(pid: int) -> Optional[int]:
    result = subprocess.run(
        ['ps', '-o', 'ppid=', '-p', str(pid)],
        capture_output=True, text=True, timeout=_PS_TIMEOUT_SECONDS,
    )
    try:
        return int(result.stdout.strip())
    except ValueError:
        return None


def _ancestors() -> List[int]:
    pids: List[int] = []
    pid: Optional[int] = os.getppid()
    while pid is not None and pid > 1 and len(pids) < _MAX_ANCESTORS:
        pids.append(pid)
        pid = _parent_of(pid)
    return pids


def _argv_linux(pid: int) -> Optional[List[str]]:
    with open(f'/proc/{pid}/cmdline', 'rb') as f:
        data = f.read()
    if not data:
        return None
    return [part.decode('utf-8', 'replace') for part in data.rstrip(b'\0').split(b'\0')]


def _argv_macos(pid: int) -> Optional[List[str]]:
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2, pid
    size = ctypes.c_size_t(0)
    if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0:
        return None
    buf = ctypes.create_string_buffer(size.value)
    if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
        return None
    data = buf.raw[:size.value]
    argc = int.from_bytes(data[:4], sys.byteorder)
    rest = data[4:]
    end = rest.find(b'\0')
    if argc <= 0 or end < 0:
        return None
    rest = rest[end:].lstrip(b'\0')
    parts = rest.split(b'\0')
    if len(parts) < argc:
        return None
    return [part.decode('utf-8', 'replace') for part in parts[:argc]]


def _argv(pid: int) -> Optional[List[str]]:
    """The process's argument elements with their boundaries kept, or None."""
    try:
        return _argv_linux(pid) if sys.platform.startswith('linux') else _argv_macos(pid)
    except (OSError, ValueError):
        return None


def session_launch_args(session_pid: Optional[int]) -> Optional[List[str]]:
    """The session process's arguments without argv[0], or None when it cannot be determined.

    session_pid is the pid of the session's entry; None falls back to the nearest ancestor
    whose argv[0] is named claude."""
    ancestors = _ancestors()
    if session_pid is not None:
        if session_pid not in ancestors:
            return None
        argv = _argv(session_pid)
    else:
        argv = None
        for pid in ancestors:
            candidate = _argv(pid)
            if candidate and os.path.basename(candidate[0]) == 'claude':
                argv = candidate
                break
    return argv[1:] if argv else None
