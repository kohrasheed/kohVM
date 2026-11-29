"""Database-side dashboard totals must equal the original Python calculation, exactly."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from sqlalchemy import select

from vmtool.config import Config, PathsConfig
from vmtool.core import metrics, stats
from vmtool.core.pipeline import EXIT_OK, RunOptions, run_pipeline
from vmtool.devtools import synthetic
from vmtool.store import repo
from vmtool.store.db import make_session_factory
from vmtool.store.models import Cycle, Finding


def _two_runs(tmp_path: Path, syn):
    cfg = Config(paths=PathsConfig(data_root=tmp_path / "data"))
    f1 = synthetic.write_master(tmp_path / "a.xlsx", syn.rows)
    f2 = synthetic.write_master(tmp_path / "b.xlsx", synthetic.next_cycle(syn.rows))
    r1, r2 = run_pipeline(f1, cfg), run_pipeline(f2, cfg)
    assert r1.exit_code == r2.exit_code == EXIT_OK
    return cfg, r1, r2


def test_sql_metrics_equal_python_metrics(tmp_path: Path, syn):
    cfg, r1, r2 = _two_runs(tmp_path, syn)
    with make_session_factory(cfg)() as s:
        for cid in (r1.cycle_id, r2.cycle_id):
            cyc = s.get(Cycle, cid)
            as_of = cyc.created_at.date()
            rows = repo.findings_for_cycle(s, cid)
            assert vars(stats.metrics(s, cfg, cid, as_of)) == vars(metrics.compute(rows, cfg, as_of))
            keys = {f.group_key for f in rows if f.group_key}
            lines = stats.group_lines(s, cfg, cid, as_of)
            assert set(lines) == keys
            for key in keys:
                grp = [f for f in rows if f.group_key == key]
                py = metrics.compute(grp, cfg, as_of)
                assert vars(stats.metrics(s, cfg, cid, as_of, key)) == vars(py)
                assert lines[key] == {"open": py.open, "critical": py.by_severity.get("Critical", 0),
                                      "high": py.by_severity.get("High", 0), "overdue": py.overdue,
                                      "external": py.exposure.get("External", 0), "no_ticket": py.no_ticket}


def test_snapshot_matches_run_report_and_trend(tmp_path: Path, syn):
    cfg, r1, r2 = _two_runs(tmp_path, syn)
    with make_session_factory(cfg)() as s:
        cyc = s.get(Cycle, r2.cycle_id)
        snap = cyc.summary["snapshot"]  # stored at the end of the run
        assert snap["diff"]["overall"] == {**vars(r2.report.diff)}
        prev = repo.findings_for_cycle(s, r1.cycle_id)
        cur = repo.findings_for_cycle(s, r2.cycle_id)
        assert snap["diff"]["overall"] == vars(metrics.diff(prev, cur, cfg, r1.cycle_id))
        m = metrics.compute(cur, cfg, cyc.created_at.date())
        assert {k: v for k, v in snap["open_by_sev"]["__all__"].items()} == {k: v for k, v in m.by_severity.items() if v}
        total_by_group = sum(sum(v.values()) for k, v in snap["open_by_sev"].items() if k != "__all__")
        assert total_by_group == sum(1 for f in cur if f.group_key and metrics.is_open(f, cfg))


def test_snapshot_rebuilt_after_approval(tmp_path: Path, syn):
    from vmtool.core import review as rv
    from vmtool.store.models import Suggestion

    cfg, r1, r2 = _two_runs(tmp_path, syn)
    with make_session_factory(cfg)() as s:
        sg = s.scalars(select(Suggestion).where(Suggestion.cycle_id == r2.cycle_id, Suggestion.status == "pending",
                                                Suggestion.kind == "owner")).first()
        rv.approve(s, cfg, sg.id, "alice")
        cyc = s.get(Cycle, r2.cycle_id)
        assert "snapshot" not in cyc.summary  # invalidated by the decision
        snap = stats.get_snapshot(s, cfg, cyc)  # recomputed on next view, and stored
        assert "snapshot" in s.get(Cycle, r2.cycle_id).summary and snap["v"] == stats.SNAPSHOT_VERSION
        # The stored totals reflect the approval: equal to a fresh calculation from the rows.
        rows = repo.findings_for_cycle(s, r2.cycle_id)
        assert vars(stats.snap_metrics(snap)) == vars(metrics.compute(rows, cfg, cyc.created_at.date()))


def test_stored_snapshot_equals_python_for_every_group(tmp_path: Path, syn):
    cfg, r1, r2 = _two_runs(tmp_path, syn)
    with make_session_factory(cfg)() as s:
        cyc = s.get(Cycle, r2.cycle_id)
        snap = cyc.summary["snapshot"]  # as stored at the end of the run (JSON round trip)
        as_of = cyc.created_at.date()
        rows = repo.findings_for_cycle(s, cyc.id)
        assert vars(stats.snap_metrics(snap)) == vars(metrics.compute(rows, cfg, as_of))
        for key in {f.group_key for f in rows if f.group_key}:
            grp = [f for f in rows if f.group_key == key]
            assert vars(stats.snap_metrics(snap, key)) == vars(metrics.compute(grp, cfg, as_of))
        mism = [f for f in rows if (f.data or {}).get("support_group") and (f.data or {}).get("support_group_cmdb")
                and f.data["support_group"].strip().lower() != f.data["support_group_cmdb"].strip().lower()]
        assert snap["mismatches"] == len(mism)


def test_old_database_is_upgraded_in_place(tmp_path: Path, sample_file: Path):
    """A database from before these columns existed gets them added and filled from the stored data."""
    cfg = Config(paths=PathsConfig(data_root=tmp_path / "data"))
    assert run_pipeline(sample_file, cfg).exit_code == EXIT_OK
    db = cfg.data_root / "vmtool.db"
    from vmtool.store import db as dbmod

    dbmod._ENGINES.clear()
    con = sqlite3.connect(db)
    for col in ("n_critical", "n_high", "n_medium", "n_low", "sheet_group", "cmdb_group"):
        con.execute(f"ALTER TABLE findings DROP COLUMN {col}")
    con.execute("DROP INDEX ix_findings_cycle_group")
    con.execute("DELETE FROM app_meta")
    con.commit()
    con.close()
    with make_session_factory(cfg)() as s:  # reconnecting runs the upgrade
        rows = list(s.scalars(select(Finding)))
        assert rows and all(f.sheet_group == f.data.get("support_group") for f in rows)
        assert sum(f.n_critical or 0 for f in rows) == sum(int(f.data.get("n_critical") or 0) for f in rows)
    idx = {r[1] for r in sqlite3.connect(db).execute("PRAGMA index_list('findings')")}
    assert "ix_findings_cycle_group" in idx


def test_group_page_is_paged_and_filtered(tmp_path: Path, syn):
    import re

    from fastapi.testclient import TestClient

    from vmtool.web import auth
    from vmtool.web.app import PAGE_SIZE, create_app

    big = [dict(r, support_group="Network Operations", support_group_cmdb="Network Operations", status="New")
           for r in syn.rows if r.get("owner_mail") and r.get("owner")]
    big = [dict(r, owner="Omar Haddad", owner_mail="omar.haddad@example.com") for r in big]
    cfg = Config(paths=PathsConfig(data_root=tmp_path / "data"))
    assert run_pipeline(synthetic.write_master(tmp_path / "net.xlsx", big), cfg).exit_code == EXIT_OK
    with make_session_factory(cfg)() as s:
        auth.create_user(s, "alice", "correct horse battery")
        total = len(list(s.scalars(select(Finding.id).where(Finding.group_key == "network operations"))))
    assert total > PAGE_SIZE
    c = TestClient(create_app(cfg))
    c.post("/login", data={"username": "alice", "password": "correct horse battery"})
    p1 = c.get("/groups/NETO").text
    assert f"Open findings ({total})" in p1 and "Page 1 of" in p1 and p1.count('<tr class="') + p1.count("<tr>") >= PAGE_SIZE
    assert "Next" in p1
    p2 = c.get("/groups/NETO?page=2").text
    assert "Page 2 of" in p2 and "Previous" in p2
    crit = c.get("/groups/NETO?show=critical").text
    n = int(re.search(r"Open findings \((\d+) · Critical\)", crit).group(1))
    assert 0 < n < total
