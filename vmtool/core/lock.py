"""Single-run lock: an exclusive lock file in the data root (works on Windows, Linux and shares).

A lock is taken over when its owner is gone: same host and the process no longer exists
(immediately), or older than `stale_hours` (for owners on other hosts, which we cannot check).
"""

from __future__ import annotations

import os
import re
import socket
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from vmtool.core.errors import LockBusy


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def owner_gone(holder: str) -> bool:
    """True if the lock text names a process on this host that no longer exists."""
    m_pid = re.search(r"pid=(\d+)", holder)
    m_host = re.search(r"host=(\S+)", holder)
    if not m_pid or not m_host or m_host.group(1) != socket.gethostname():
        return False
    return not pid_alive(int(m_pid.group(1)))


@contextmanager
def run_lock(path: Path, stale_hours: float) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = _acquire(path, stale_hours)
    try:
        os.write(fd, f"pid={os.getpid()} host={socket.gethostname()} since={time.strftime('%Y-%m-%d %H:%M:%S')}".encode())
        os.close(fd)
        yield
    finally:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def _acquire(path: Path, stale_hours: float) -> int:
    for attempt in range(2):
        try:
            return os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                age = time.time() - path.stat().st_mtime
                holder = path.read_text(errors="replace")
            except FileNotFoundError:
                continue  # released between our calls; retry
            if attempt == 0 and (age > stale_hours * 3600 or (holder and owner_gone(holder))):
                path.unlink(missing_ok=True)  # left behind by a crashed or killed run
                continue
            raise LockBusy(f"another run is in progress ({holder}); lock file: {path}")
    raise LockBusy(f"could not acquire lock {path}")
