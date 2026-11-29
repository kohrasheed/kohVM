"""CSV input and the fixes found while preparing a 1.5M-row stress test."""

from __future__ import annotations

import csv
from pathlib import Path

from openpyxl import load_workbook

from vmtool.config import DEFAULT_COLUMNS, Config, PathsConfig, WatcherConfig
from vmtool.core import errors
from vmtool.core.consolidate import similar_names
from vmtool.core.pipeline import EXIT_HARD_STOP, EXIT_OK, RunOptions, run_pipeline
from vmtool.devtools import synthetic
from vmtool.scheduler.watcher import InboxWatcher


def write_csv(path: Path, rows: list[dict], delimiter: str = ",", encoding: str = "utf-8") -> Path:
    cols = {k: v for k, v in DEFAULT_COLUMNS.items() if k != "support_group_mail"}
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding=encoding, newline="") as fh:
        w = csv.writer(fh, delimiter=delimiter)
        w.writerow(cols.values())
        for n, r in enumerate(rows, 1):
            w.writerow(["" if v is None else v for v in ({**r, "no": n}.get(k) for k in cols)])
    return path


def test_csv_gives_the_same_result_as_xlsx(tmp_path: Path, syn):
    cfg_x = Config(paths=PathsConfig(data_root=tmp_path / "x"))
    cfg_c = Config(paths=PathsConfig(data_root=tmp_path / "c"))
    rx = run_pipeline(synthetic.write_master(tmp_path / "m.xlsx", syn.rows), cfg_x)
    rc = run_pipeline(write_csv(tmp_path / "m.csv", syn.rows), cfg_c)
    assert rx.exit_code == rc.exit_code == EXIT_OK, rc.message
    for field in ("rows_read", "duplicates_dropped", "held", "emailable", "by_severity", "by_status"):
        assert getattr(rx.report, field) == getattr(rc.report, field), field
    assert [(g.name, g.emailable, g.recipients) for g in rx.report.groups] == \
           [(g.name, g.emailable, g.recipients) for g in rc.report.groups]
    line = next(g for g in rc.report.groups if g.file)
    ws = load_workbook(rc.cycle_dir / line.file).active
    hdr = [c.value for c in ws[1]]
    first = [c.value for c in ws[2]]
    assert isinstance(first[hdr.index("Worst QDS")], int)  # numbers stay numbers in the group file
    assert first[hdr.index("First found")].year == 2026  # dates stay dates


def test_semicolon_bom_and_bad_csv(tmp_path: Path):
    cfg = Config(paths=PathsConfig(data_root=tmp_path / "d"))
    f = write_csv(tmp_path / "s.csv", synthetic.SAMPLE_ROWS, delimiter=";", encoding="utf-8-sig")
    assert run_pipeline(f, cfg).exit_code == EXIT_OK
    bad = tmp_path / "bad.csv"
    bad.write_text("just,some,words\n1,2,3\n", encoding="utf-8")
    res = run_pipeline(bad, cfg)
    assert res.exit_code == EXIT_HARD_STOP and res.report.hard_stop_code == errors.MISSING_COLUMNS


def test_watcher_picks_up_csv(tmp_path: Path):
    cfg = Config(paths=PathsConfig(data_root=tmp_path / "d"), watcher=WatcherConfig(enabled=True, stable_seconds=0))
    write_csv(cfg.inbox_dir / "week.csv", synthetic.SAMPLE_ROWS)
    clock = [0.0]
    w = InboxWatcher(cfg, clock=lambda: clock[0])
    w.poll()
    clock[0] += 1
    assert [e.action for e in w.poll()] == ["completed"]


def test_sibling_group_names_are_not_variants():
    names = ["Network Operations North", "Network Operations South", "Network Operations East",
             "Network Operations West", "Cloud Platform APAC", "Cloud Platform EMEA", "Network Ops",
             "Network Operations", "Databse Services", "Database Services"]
    pairs = {frozenset(p) for p in similar_names(names)}
    assert frozenset({"Network Ops", "Network Operations"}) in pairs
    assert frozenset({"Databse Services", "Database Services"}) in pairs  # real typo still caught
    assert len(pairs) == 2, pairs


def test_review_queue_is_paged(tmp_path: Path, syn):
    from fastapi.testclient import TestClient
    from sqlalchemy import select

    from vmtool.core import review as rv
    from vmtool.store.db import make_session_factory
    from vmtool.store.models import Suggestion
    from vmtool.web import auth
    from vmtool.web.app import PAGE_SIZE, create_app

    cfg = Config(paths=PathsConfig(data_root=tmp_path / "d"))
    assert run_pipeline(write_csv(tmp_path / "m.csv", syn.rows), cfg, RunOptions()).exit_code == EXIT_OK
    with make_session_factory(cfg)() as s:
        proto = s.scalars(select(Suggestion).where(Suggestion.kind == "owner")).first()
        for _ in range(PAGE_SIZE + 20):
            s.add(Suggestion(cycle_id=proto.cycle_id, kind="owner", tier=2, source="history", features=proto.features,
                             suggested=proto.suggested, confidence=0.9, level="high", reason="r", status="pending",
                             created_at=proto.created_at))
        s.commit()
        total = rv.pending_count(s)
        auth.create_user(s, "alice", "correct horse battery")
    c = TestClient(create_app(cfg))
    c.post("/login", data={"username": "alice", "password": "correct horse battery"})
    p1 = c.get("/review").text
    assert f"Waiting for review ({total})" in p1 and "Page 1 of 2" in p1 and p1.count('class="sugg ') == PAGE_SIZE
    assert c.get("/review?page=2").text.count('class="sugg ') == total - PAGE_SIZE
