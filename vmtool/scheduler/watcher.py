"""Inbox watcher. Polls (works on network shares, where file events are unreliable).

A file is picked up only after its size and modification time have stayed the same for
`watcher.stable_seconds` and no Excel owner file (~$name.xlsx) exists for it. It is then
claimed by renaming it into inbox/processing/ (a rename fails on Windows while another
program still holds the file open), and run through the normal pipeline.

  completed            -> removed from processing (the pipeline keeps a byte copy in archive/<cycle>/)
  hard stop / error    -> moved to inbox/rejected/ with a .txt giving the reason
  another run active   -> moved back to the inbox and retried on a later poll
"""

from __future__ import annotations

import fnmatch
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from vmtool.config import Config
from vmtool.core.pipeline import EXIT_BUSY, RunOptions, RunResult, run_pipeline

log = logging.getLogger(__name__)


@dataclass
class WatchEvent:
    file: str
    action: str  # waiting | claimed | completed | rejected | busy | error
    detail: str = ""
    cycle_id: str | None = None


@dataclass
class _Seen:
    size: int
    mtime: float
    since: float  # clock time when this size/mtime was first seen


@dataclass
class InboxWatcher:
    cfg: Config
    clock: Callable[[], float] = time.monotonic
    runner: Callable[[Path, Config, RunOptions], RunResult] = run_pipeline
    _seen: dict[str, _Seen] = field(default_factory=dict)

    def _candidates(self) -> list[Path]:
        inbox = self.cfg.inbox_dir
        if not inbox.is_dir():
            return []
        out = []
        for p in sorted(inbox.iterdir()):
            if not p.is_file() or p.name.startswith(("~$", ".")) or p.suffix.lower() in (".tmp", ".part", ".crdownload"):
                continue
            if any(fnmatch.fnmatch(p.name.lower(), pat.lower()) for pat in self.cfg.watcher.patterns):
                out.append(p)
        return out

    def _stable(self, p: Path) -> bool:
        try:
            st = p.stat()
        except FileNotFoundError:
            self._seen.pop(p.name, None)
            return False
        now = self.clock()
        prev = self._seen.get(p.name)
        if prev is None or prev.size != st.st_size or prev.mtime != st.st_mtime:
            self._seen[p.name] = _Seen(st.st_size, st.st_mtime, now)
            return False
        if (p.parent / f"~${p.name}").exists():  # still open in Excel
            return False
        return st.st_size > 0 and now - prev.since >= self.cfg.watcher.stable_seconds

    def poll(self) -> list[WatchEvent]:
        events: list[WatchEvent] = []
        names = set()
        for p in self._candidates():
            names.add(p.name)
            if not self._stable(p):
                events.append(WatchEvent(p.name, "waiting"))
                continue
            events.append(self._process(p))
        for gone in set(self._seen) - names:
            self._seen.pop(gone, None)
        return events

    def _claim(self, p: Path) -> Path | None:
        self.cfg.processing_dir.mkdir(parents=True, exist_ok=True)
        dest = self.cfg.processing_dir / p.name
        if dest.exists():
            dest = self.cfg.processing_dir / f"{datetime.now():%Y%m%d-%H%M%S}_{p.name}"
        try:
            os.replace(p, dest)
        except PermissionError:
            return None  # still locked by the writer
        return dest

    def _process(self, p: Path) -> WatchEvent:
        claimed = self._claim(p)
        self._seen.pop(p.name, None)
        if claimed is None:
            return WatchEvent(p.name, "waiting", "file is locked")
        log.info("watcher picked up %s", p.name)
        try:
            res = self.runner(claimed, self.cfg, RunOptions(send=True))
        except Exception as e:  # noqa: BLE001 - never let one file stop the watcher
            log.exception("watcher run failed for %s", p.name)
            self._reject(claimed, p.name, f"unexpected error: {e}")
            return WatchEvent(p.name, "error", str(e))
        if res.exit_code == EXIT_BUSY:
            os.replace(claimed, self.cfg.inbox_dir / p.name)
            return WatchEvent(p.name, "busy", res.message)
        if res.status == "completed":
            claimed.unlink(missing_ok=True)
            return WatchEvent(p.name, "completed", res.message, res.cycle_id)
        self._reject(claimed, p.name, res.message, res.cycle_id)
        return WatchEvent(p.name, "rejected", res.message, res.cycle_id)

    def _reject(self, claimed: Path, name: str, reason: str, cycle_id: str | None = None) -> None:
        d = self.cfg.rejected_dir
        d.mkdir(parents=True, exist_ok=True)
        stem = f"{datetime.now():%Y%m%d-%H%M%S}_{name}"
        os.replace(claimed, d / stem)
        (d / f"{stem}.txt").write_text(
            f"file: {name}\ncycle: {cycle_id or '-'}\nreason: {reason}\n"
            "Fix the problem and copy the file back into the inbox (use the CLI with --force or "
            "--accept-anomaly if the stop was expected).\n", encoding="utf-8")
