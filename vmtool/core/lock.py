"""Single-run lock: an exclusive lock file in the data root (works on Windows, Linux and shares)."""

from __future__ import annotations

import os
import socket
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from vmtool.core.errors import LockBusy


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
            if attempt == 0 and age > stale_hours * 3600:
                path.unlink(missing_ok=True)  # stale lock from a crashed run
                continue
            raise LockBusy(f"another run is in progress ({holder}); lock file: {path}")
    raise LockBusy(f"could not acquire lock {path}")
