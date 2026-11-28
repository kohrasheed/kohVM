"""Track and remind jobs: what the CLI runs now and the scheduler (phase 5) will run on a timer.

Both take the run lock, so they never overlap with a pipeline run.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from vmtool import APP_NAME
from vmtool.config import Config
from vmtool.core.lock import run_lock
from vmtool.core.outbound import QueueOutcome
from vmtool.core.tracking import ScanResult, queue_reminders, scan, tracked_cycles, write_tracking_report
from vmtool.mail import MailProvider, get_provider
from vmtool.mail.dispatch import dispatch
from vmtool.store.db import make_session_factory


@dataclass
class JobResult:
    scan: ScanResult
    reminders: list[QueueOutcome] = field(default_factory=list)
    final_status: dict[int, str] = field(default_factory=dict)  # outbound id -> status after dispatch
    errors: dict[int, str] = field(default_factory=dict)


def _lock(cfg: Config):
    return run_lock(cfg.data_root / f"{APP_NAME}.lock", cfg.run.stale_lock_hours)


def track(cfg: Config, cycle_id: str | None = None, provider: MailProvider | None = None) -> JobResult:
    provider = provider or get_provider(cfg)
    with _lock(cfg), make_session_factory(cfg)() as s:
        res = scan(s, cfg, provider, cycle_id)
        for c in tracked_cycles(s, cycle_id):
            write_tracking_report(s, cfg, c.id)
        return JobResult(scan=res)


def remind(cfg: Config, dry_run: bool | None = None, cycle_id: str | None = None,
           provider: MailProvider | None = None, today: date | None = None) -> JobResult:
    """Scan first (a reply that just arrived must stop its reminder), then queue and send reminders."""
    dry = cfg.mail.dry_run if dry_run is None else dry_run
    provider = provider or get_provider(cfg)
    with _lock(cfg), make_session_factory(cfg)() as s:
        res = JobResult(scan=scan(s, cfg, provider, cycle_id))
        res.reminders = queue_reminders(s, cfg, dry, cycle_id, today)
        if cfg.mail.dispatch == "inline":
            ids = [o.message_id for o in res.reminders if o.message_id]
            for m in dispatch(s, cfg, provider, ids=ids):
                res.final_status[m.id] = m.status
                if m.error:
                    res.errors[m.id] = m.error
        for c in tracked_cycles(s, cycle_id):
            write_tracking_report(s, cfg, c.id)
        return res
