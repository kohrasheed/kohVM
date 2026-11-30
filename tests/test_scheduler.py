"""Phase 5: inbox watcher and scheduler. Fake clocks, FakeProvider; nothing sleeps for real."""

from __future__ import annotations

import shutil
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from vmtool import APP_NAME
from vmtool.config import Config, MailConfig, PathsConfig, RemindersConfig, TrackingConfig, WatcherConfig
from vmtool.core.lock import run_lock
from vmtool.devtools import synthetic
from vmtool.mail.fake import FakeProvider
from vmtool.scheduler.loop import Scheduler, read_state
from vmtool.scheduler.watcher import InboxWatcher
from vmtool.store.db import make_session_factory
from vmtool.store.models import Cycle, OutboundMessage


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _cfg(tmp_path: Path, **mail) -> Config:
    return Config(paths=PathsConfig(data_root=tmp_path / "data"), watcher=WatcherConfig(enabled=True, stable_seconds=10),
                  mail=MailConfig(vm_team_alert=["vm@example.com"], **mail))


def _drop(cfg: Config, name: str = "master.xlsx", rows=None) -> Path:
    cfg.inbox_dir.mkdir(parents=True, exist_ok=True)
    return synthetic.write_master(cfg.inbox_dir / name, rows or synthetic.SAMPLE_ROWS)


def _settle(w: InboxWatcher, clock: Clock):
    first = w.poll()
    clock.t += 11
    return first, w.poll()


def test_drop_file_gives_full_dry_run(tmp_path: Path):
    cfg = _cfg(tmp_path)
    clock = Clock()
    w = InboxWatcher(cfg, clock=clock)
    _drop(cfg)
    first, second = _settle(w, clock)
    assert [e.action for e in first] == ["waiting"]
    assert [e.action for e in second] == ["completed"]
    cid = second[0].cycle_id
    assert not list(cfg.inbox_dir.glob("*.xlsx")) and not list(cfg.processing_dir.iterdir())
    assert (cfg.archive_dir / cid / "master.xlsx").is_file()
    with make_session_factory(cfg)() as s:
        assert s.get(Cycle, cid).status == "completed"
        msgs = s.scalars(select(OutboundMessage).where(OutboundMessage.cycle_id == cid)).all()
        assert msgs and {m.status for m in msgs} == {"drafted"}  # dry run: drafts only
        assert {m.kind for m in msgs} == {"initial", "run_report"}
    out = cfg.data_root / "outbox"
    assert not (out / "sent").exists() and len(list((out / "drafts").glob("*.eml"))) == len(msgs)


def test_waits_while_file_changes_or_open_in_excel(tmp_path: Path):
    cfg = _cfg(tmp_path)
    clock = Clock()
    w = InboxWatcher(cfg, clock=clock)
    p = _drop(cfg)
    w.poll()
    clock.t += 11
    with p.open("ab") as fh:
        fh.write(b"\0")  # still being copied
    assert [e.action for e in w.poll()] == ["waiting"]
    (cfg.inbox_dir / f"~${p.name}").write_bytes(b"x")  # Excel owner file
    clock.t += 11
    assert [e.action for e in w.poll()] == ["waiting"]
    clock.t += 11
    assert [e.action for e in w.poll()] == ["waiting"]


def test_ignores_temp_and_other_files(tmp_path: Path):
    cfg = _cfg(tmp_path)
    cfg.inbox_dir.mkdir(parents=True)
    for n in ("~$x.xlsx", "x.xlsx.tmp", "notes.txt", ".hidden.xlsx", "~$x.csv"):
        (cfg.inbox_dir / n).write_bytes(b"x")
    assert InboxWatcher(cfg, clock=Clock()).poll() == []


def test_hard_stop_file_is_rejected_with_reason(tmp_path: Path):
    cfg = _cfg(tmp_path)
    clock = Clock()
    w = InboxWatcher(cfg, clock=clock)
    cfg.inbox_dir.mkdir(parents=True)
    (cfg.inbox_dir / "broken.xlsx").write_bytes(b"not a workbook")
    _, second = _settle(w, clock)
    assert second[0].action == "rejected" and "unreadable" in second[0].detail
    rejected = list(cfg.rejected_dir.iterdir())
    assert len(rejected) == 2
    txt = next(p for p in rejected if p.suffix == ".txt").read_text()
    assert "HARD STOP (unreadable)" in txt
    # VM team alert drafted, no group mail.
    drafts = list((cfg.data_root / "outbox" / "drafts").glob("*.eml"))
    assert len(drafts) == 1 and "ALERT" in drafts[0].name


def test_same_file_twice_is_rejected_as_duplicate(tmp_path: Path):
    cfg = _cfg(tmp_path)
    clock = Clock()
    w = InboxWatcher(cfg, clock=clock)
    src = _drop(cfg)
    keep = tmp_path / "copy.xlsx"
    shutil.copy(src, keep)
    _settle(w, clock)
    shutil.copy(keep, cfg.inbox_dir / "master.xlsx")
    _, second = _settle(w, clock)
    assert second[0].action == "rejected" and "duplicate_file" in second[0].detail


def test_busy_puts_file_back(tmp_path: Path):
    cfg = _cfg(tmp_path)
    clock = Clock()
    w = InboxWatcher(cfg, clock=clock)
    _drop(cfg)
    with run_lock(cfg.data_root / f"{APP_NAME}.lock", 6):
        _, second = _settle(w, clock)
    assert second[0].action == "busy"
    assert (cfg.inbox_dir / "master.xlsx").is_file()
    clock.t += 11
    w.poll()
    clock.t += 11
    assert [e.action for e in w.poll()] == ["completed"]


# --- scheduler ------------------------------------------------------------------------

def _sent_cycle(tmp_path: Path, **extra) -> Config:
    cfg = Config(paths=PathsConfig(data_root=tmp_path / "data"), mail=MailConfig(dry_run=False),
                 watcher=WatcherConfig(enabled=False), tracking=TrackingConfig(scan_interval_minutes=10),
                 reminders=RemindersConfig(run_at="09:00"), **extra)
    from vmtool.core.pipeline import RunOptions, run_pipeline

    f = synthetic.write_master(tmp_path / "s.xlsx", synthetic.SAMPLE_ROWS)
    assert run_pipeline(f, cfg, RunOptions(send=True)).status == "completed"
    return cfg


def test_track_interval_and_daily_reminders(tmp_path: Path):
    cfg = _sent_cycle(tmp_path)
    # Pin the initial send date so the working-day gap to the simulated reminder date never depends
    # on when the test runs (the pipeline stamps the send with the real clock).
    with make_session_factory(cfg)() as s:
        for m in s.scalars(select(OutboundMessage).where(OutboundMessage.kind == "initial")):
            m.processed_at = datetime(2026, 11, 25, 9, 0)
        s.commit()
    now = [datetime(2026, 12, 6, 8, 0)]  # Sunday (working day), before 09:00
    sch = Scheduler(cfg, now=lambda: now[0], provider=FakeProvider(cfg.data_root / "outbox"))
    out = sch.tick()
    assert out["tracked"] and not out["reminded"]
    now[0] += timedelta(minutes=5)
    assert not sch.tick()["tracked"]  # interval not reached
    now[0] += timedelta(minutes=6)
    assert sch.tick()["tracked"]
    now[0] = datetime(2026, 12, 6, 9, 30)
    assert sch.tick()["reminded"]
    assert not sch.tick()["reminded"]  # once per day
    now[0] = datetime(2026, 12, 11, 10, 0)  # Friday: not a working day
    assert not sch.tick()["reminded"]
    st = read_state(cfg)
    assert st["last_remind_date"] == "2026-12-06" and "heartbeat" in st
    # Reminders really went out: the simulated date is 8 days (5+ working days) after the send.
    with make_session_factory(cfg)() as s:
        rems = s.scalars(select(OutboundMessage).where(OutboundMessage.kind == "reminder")).all()
        assert rems and {m.status for m in rems} == {"sent"} and {m.reminder_no for m in rems} == {1}


def test_reminders_sent_when_due(tmp_path: Path):
    cfg = _sent_cycle(tmp_path)
    with make_session_factory(cfg)() as s:
        for m in s.scalars(select(OutboundMessage).where(OutboundMessage.kind == "initial")):
            m.processed_at -= timedelta(days=20)
        s.commit()
    when = datetime.now().replace(hour=10, minute=0)
    while when.strftime("%a") not in cfg.schedule.working_days:
        when += timedelta(days=1)
    sch = Scheduler(cfg, now=lambda: when, provider=FakeProvider(cfg.data_root / "outbox"))
    out = sch.tick()
    assert out["reminded"] and read_state(cfg)["last_remind"]["queued"] > 0


def test_no_jobs_without_open_sent_mail(tmp_path: Path):
    cfg = Config(paths=PathsConfig(data_root=tmp_path / "data"), watcher=WatcherConfig(enabled=False))
    sch = Scheduler(cfg, now=lambda: datetime(2026, 12, 6, 10, 0))
    out = sch.tick()
    assert not out["tracked"] and not out["reminded"] and out["events"] == []


def test_watcher_disabled_leaves_inbox_alone(tmp_path: Path):
    cfg = Config(paths=PathsConfig(data_root=tmp_path / "data"), watcher=WatcherConfig(enabled=False))
    _drop(cfg)
    Scheduler(cfg).tick()
    assert (cfg.inbox_dir / "master.xlsx").is_file()


def test_run_forever_single_instance(tmp_path: Path):
    from vmtool.core.errors import LockBusy

    cfg = _cfg(tmp_path)
    ticks = []

    class Stop(Exception):
        pass

    def sleep(_):
        ticks.append(1)
        if len(ticks) >= 2:
            raise Stop

    with run_lock(cfg.data_root / f"{APP_NAME}-watch.lock", 1):
        with pytest.raises(LockBusy):
            Scheduler(cfg).run_forever(sleep=sleep, echo=lambda _: None)
    with pytest.raises(Stop):
        Scheduler(cfg).run_forever(sleep=sleep, echo=lambda _: None)
    assert len(ticks) == 2 and not (cfg.data_root / f"{APP_NAME}-watch.lock").exists()


def test_settings_page_shows_scheduler(tmp_path: Path):
    from fastapi.testclient import TestClient

    from vmtool.web import auth
    from vmtool.web.app import create_app

    cfg = _cfg(tmp_path)
    Scheduler(cfg).tick()
    with make_session_factory(cfg)() as s:
        auth.create_user(s, "alice", "correct horse battery")
    c = TestClient(create_app(cfg))
    c.post("/login", data={"username": "alice", "password": "correct horse battery"})
    html = c.get("/settings").text
    assert "Scheduler" in html and "running" in html
