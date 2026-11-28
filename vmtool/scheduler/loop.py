"""The `watch` loop: inbox polling + scheduled track and remind jobs.

Every tick (watcher.poll_seconds):
  - poll the inbox (if watcher.enabled)
  - track replies every tracking.scan_interval_minutes, while an open cycle has sent mail
  - send due reminders once per working day, at or after reminders.run_at
State (last runs, last error, heartbeat) goes to <data_root>/scheduler_state.json for the web UI.
Jobs that find another run holding the lock are simply retried on a later tick.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import select

from vmtool import APP_NAME
from vmtool.config import Config
from vmtool.core.errors import LockBusy
from vmtool.core.lock import run_lock
from vmtool.core.tracking import DAY_NAMES
from vmtool.mail import MailProvider
from vmtool.scheduler.watcher import InboxWatcher, WatchEvent
from vmtool.store.db import make_session_factory
from vmtool.store.models import Cycle, OutboundMessage

log = logging.getLogger(__name__)


def state_path(cfg: Config) -> Path:
    return cfg.data_root / "scheduler_state.json"


def read_state(cfg: Config) -> dict[str, Any]:
    try:
        return json.loads(state_path(cfg).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


@dataclass
class Scheduler:
    cfg: Config
    now: Callable[[], datetime] = datetime.now
    provider: MailProvider | None = None
    watcher: InboxWatcher | None = None
    state: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.state = read_state(self.cfg)
        if self.watcher is None:
            self.watcher = InboxWatcher(self.cfg)
        self._Session = make_session_factory(self.cfg)

    # --- persistence -------------------------------------------------------------
    def _save(self) -> None:
        self.state["heartbeat"] = self.now().isoformat(timespec="seconds")
        self.state["pid"] = os.getpid()
        self.state["host"] = socket.gethostname()
        p = state_path(self.cfg)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2, default=str), encoding="utf-8")
        os.replace(tmp, p)

    def _error(self, where: str, e: BaseException) -> None:
        log.exception("scheduler %s failed", where)
        self.state["last_error"] = {"at": self.now().isoformat(timespec="seconds"), "where": where,
                                    "error": f"{type(e).__name__}: {e}"}

    # --- schedule decisions --------------------------------------------------------
    def _has_open_sent(self) -> bool:
        with self._Session() as s:
            q = (select(OutboundMessage.id).join(Cycle, Cycle.id == OutboundMessage.cycle_id)
                 .where(Cycle.status == "completed", OutboundMessage.status == "sent").limit(1))
            return s.scalars(q).first() is not None

    def track_due(self) -> bool:
        last = self.state.get("last_track")
        if last and self.now() - datetime.fromisoformat(last) < timedelta(minutes=self.cfg.tracking.scan_interval_minutes):
            return False
        return self._has_open_sent()

    def remind_due(self) -> bool:
        now = self.now()
        if self.cfg.reminders.max_reminders <= 0:
            return False
        if DAY_NAMES[now.weekday()] not in self.cfg.schedule.working_days:
            return False
        if now.strftime("%H:%M") < self.cfg.reminders.run_at:
            return False
        if self.state.get("last_remind_date") == now.date().isoformat():
            return False
        return self._has_open_sent()

    # --- one tick ----------------------------------------------------------------
    def tick(self) -> dict[str, Any]:
        from vmtool import jobs

        out: dict[str, Any] = {"events": [], "tracked": False, "reminded": False}
        if self.cfg.watcher.enabled:
            try:
                events: list[WatchEvent] = self.watcher.poll()
                out["events"] = events
                self.state["last_poll"] = self.now().isoformat(timespec="seconds")
                for ev in events:
                    if ev.action != "waiting":
                        self.state["last_file"] = {"at": self.state["last_poll"], "file": ev.file,
                                                   "action": ev.action, "cycle": ev.cycle_id, "detail": ev.detail}
            except Exception as e:  # noqa: BLE001
                self._error("inbox poll", e)
        if self.track_due():
            try:
                r = jobs.track(self.cfg, provider=self.provider)
                self.state["last_track"] = self.now().isoformat(timespec="seconds")
                self.state["last_track_new"] = r.scan.new
                out["tracked"] = True
            except LockBusy:
                pass
            except Exception as e:  # noqa: BLE001
                self.state["last_track"] = self.now().isoformat(timespec="seconds")  # back off one interval
                self._error("track", e)
        if self.remind_due():
            try:
                r = jobs.remind(self.cfg, provider=self.provider, today=self.now().date())
                self.state["last_remind_date"] = self.now().date().isoformat()
                self.state["last_remind"] = {"at": self.now().isoformat(timespec="seconds"),
                                             "queued": sum(1 for o in r.reminders if o.status == "queued"),
                                             "failed": len(r.errors)}
                out["reminded"] = True
            except LockBusy:
                pass
            except Exception as e:  # noqa: BLE001
                self.state["last_remind_date"] = self.now().date().isoformat()  # do not retry all day
                self._error("remind", e)
        self._save()
        return out

    def run_forever(self, sleep: Callable[[float], None] = time.sleep,
                    echo: Callable[[str], None] = print) -> None:
        # Single watcher per data folder. The lock is touched every tick, so a killed watcher's lock
        # goes stale after ~10 ticks (min 10 minutes) and the next start takes it over.
        lock = self.cfg.data_root / f"{APP_NAME}-watch.lock"
        stale_h = max(600, 10 * self.cfg.watcher.poll_seconds) / 3600
        with run_lock(lock, stale_hours=stale_h):
            echo(f"{APP_NAME} watch: inbox {'on' if self.cfg.watcher.enabled else 'off'} ({self.cfg.inbox_dir}), "
                 f"tracking every {self.cfg.tracking.scan_interval_minutes} min, reminders at "
                 f"{self.cfg.reminders.run_at} on {', '.join(self.cfg.schedule.working_days)}. Ctrl+C to stop.")
            while True:
                try:
                    os.utime(lock)
                except OSError:
                    pass
                out = self.tick()
                for ev in out["events"]:
                    if ev.action != "waiting":
                        echo(f"{self.now():%Y-%m-%d %H:%M:%S} {ev.file}: {ev.action} {ev.detail}".rstrip())
                if out["tracked"]:
                    echo(f"{self.now():%Y-%m-%d %H:%M:%S} tracked replies: {self.state.get('last_track_new') or 'nothing new'}")
                if out["reminded"]:
                    echo(f"{self.now():%Y-%m-%d %H:%M:%S} reminders: {self.state.get('last_remind')}")
                sleep(self.cfg.watcher.poll_seconds)
