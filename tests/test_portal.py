"""Support-group dashboards: one workbook per group, each holding only that group's findings."""

from __future__ import annotations

import csv
import os
from pathlib import Path

from openpyxl import load_workbook
from sqlalchemy import select
from typer.testing import CliRunner

from tests.test_tracking import VM, _backdate, _drop, _provider
from vmtool import jobs
from vmtool.cli.main import app
from vmtool.config import Config, MailConfig, PathsConfig, PortalConfig
from vmtool.core import portal
from vmtool.core import review as rv
from vmtool.core.pipeline import EXIT_OK, RunOptions, run_pipeline
from vmtool.devtools import synthetic
from vmtool.store.db import make_session_factory
from vmtool.store.models import Cycle, Finding, OutboundMessage, Suggestion, SupportGroup


def _cfg(tmp_path: Path, **portal_opts) -> Config:
    return Config(paths=PathsConfig(data_root=tmp_path / "data"),
                  mail=MailConfig(dry_run=False, cc=[VM], vm_team_alert=[VM]),
                  portal=PortalConfig(enabled=True, folder=tmp_path / "sharepoint", **portal_opts))


def _run(cfg: Config, tmp_path: Path, rows: list[dict], name: str = "s", send: bool = True):
    f = synthetic.write_master(tmp_path / "in" / f"{name}.xlsx", rows)
    res = run_pipeline(f, cfg, RunOptions(send=send, accept_anomaly=True, force=True))
    assert res.exit_code == EXIT_OK, res.message
    return res


def _rows() -> list[dict]:
    return [dict(r) for r in synthetic.build(rows=80, seed=11, messy=False).rows]


def _open_by_group(cfg: Config, cycle_id: str) -> dict[str, list[Finding]]:
    """What each group is expected to see, straight from the database."""
    statuses = {x.casefold() for x in cfg.data.email_statuses}
    with make_session_factory(cfg)() as s:
        names = {g.key: g.name for g in s.scalars(select(SupportGroup))}
        out: dict[str, list[Finding]] = {}
        for f in s.scalars(select(Finding).where(Finding.cycle_id == cycle_id, Finding.group_key.is_not(None))):
            if f.status.strip().casefold() in statuses and not f.held_reason:
                out.setdefault(names[f.group_key], []).append(f)
    return out


def _assets(path: Path) -> list[tuple[str, str]]:
    wb = load_workbook(path, read_only=True)  # read_only keeps the file open until close(); on Windows a
    try:                                      # leaked handle blocks the next run from replacing the file
        rows = wb["Findings"].iter_rows(values_only=True)
        head = list(next(rows))
        return sorted((r[head.index("Asset")], r[head.index("Software")]) for r in rows)
    finally:
        wb.close()


def _texts(path: Path) -> str:
    wb = load_workbook(path)
    return "\n".join(str(c.value) for ws in wb.worksheets for row in ws.iter_rows() for c in row if c.value is not None)


def _status_line(cfg: Config, group: str) -> str:
    return load_workbook(portal.dashboard_path(cfg, group))["Dashboard"]["D7"].value


def test_each_group_sees_only_its_own_findings(tmp_path: Path):
    cfg = _cfg(tmp_path)
    rows = _rows()
    rows.append({**rows[0], "asset": "HELD-ASSET-1", "support_group": None, "support_group_cmdb": None,
                 "owner": None, "owner_mail": None, "status": "New"})
    res = _run(cfg, tmp_path, rows)
    assert "dashboard(s) updated" in res.message
    expected = _open_by_group(cfg, res.cycle_id)
    assert len(expected) >= 3
    for group, findings in expected.items():
        path = portal.dashboard_path(cfg, group)
        assert _assets(path) == sorted((f.asset, f.software) for f in findings), group
        ws = load_workbook(path)["Dashboard"]
        assert ws["B5"].value == len(findings)  # "Open findings" tile
        assert ws["D5"].value == sum(f.severity == "Critical" for f in findings)
        text = _texts(path)
        assert "HELD-ASSET-1" not in text
        for other, theirs in expected.items():
            if other == group:
                continue
            assert f"{other}:" not in text and other not in text, (group, other)
            for f in theirs:
                if f.owner_emails:
                    assert f.owner_emails not in text
    # nothing else is in the shared folder, and the access list is kept outside it
    shared = sorted(p.relative_to(cfg.portal.folder).as_posix() for p in cfg.portal.folder.rglob("*") if p.is_file())
    assert shared == sorted(f"{portal.folder_name(g)}/{portal.folder_name(g)} - Dashboard.xlsx" for g in expected)
    access = list(csv.reader((cfg.data_root / "portal_access.csv").open(encoding="utf-8-sig", newline="")))
    assert sorted(r[0] for r in access[1:]) == sorted(expected)
    assert all("@" in r[2] for r in access[1:])


def test_off_by_default(tmp_path: Path):
    cfg = Config(paths=PathsConfig(data_root=tmp_path / "data"))
    res = _run(cfg, tmp_path, _rows())
    assert "dashboard" not in res.message and not (cfg.data_root / "portal").exists()


def test_folder_names_are_safe():
    assert portal.folder_name('A/B: "core" <net>?') == "A B core net"
    assert portal.folder_name("..") == "group"
    assert "\\" not in portal.folder_name("..\\..\\evil") and not portal.folder_name("..\\..\\evil").startswith(".")


def test_sheet_text_never_becomes_a_formula(tmp_path: Path):
    cfg = _cfg(tmp_path)
    rows = _rows()
    rows[0].update(software='=HYPERLINK("http://example.invalid","x")', status="New")
    res = _run(cfg, tmp_path, rows, send=False)
    for group in _open_by_group(cfg, res.cycle_id):
        wb = load_workbook(portal.dashboard_path(cfg, group))
        assert not [c.coordinate for ws in wb.worksheets for row in ws.iter_rows() for c in row if c.data_type == "f"]


def test_reply_and_reminder_refresh_the_status(tmp_path: Path):
    cfg = _cfg(tmp_path)
    _run(cfg, tmp_path, synthetic.SAMPLE_ROWS)
    with make_session_factory(cfg)() as s:
        msgs = {m.group_key: m for m in s.scalars(select(OutboundMessage).where(OutboundMessage.kind == "initial"))}
        names = {g.key: g.name for g in s.scalars(select(SupportGroup))}
    first, second = list(msgs)[:2]
    assert "waiting for your reply" in _status_line(cfg, names[first])

    untouched = portal.dashboard_path(cfg, names[second]).stat().st_mtime_ns
    _drop(cfg, "RE: " + msgs[first].subject, msgs[first].to_addrs[0])
    jobs.track(cfg, provider=_provider(cfg))
    assert _status_line(cfg, names[first]).startswith("Replied")
    assert portal.dashboard_path(cfg, names[second]).stat().st_mtime_ns == untouched  # only that group rewritten

    _backdate(cfg, [m.id for m in msgs.values()], 14)
    jobs.remind(cfg, provider=_provider(cfg))
    assert "1 reminder(s) sent" in _status_line(cfg, names[second])
    assert _status_line(cfg, names[first]).startswith("Replied")


def test_approving_an_owner_updates_that_group_only(tmp_path: Path):
    cfg = _cfg(tmp_path)
    rows = _rows()
    _run(cfg, tmp_path, rows, "c1", send=False)
    rows[0].update(owner=None, owner_mail=None, status="New")  # same asset as last week: a guess to approve
    res = _run(cfg, tmp_path, rows, "c2", send=False)
    group = rows[0]["support_group"]
    path = portal.dashboard_path(cfg, group)
    assert (rows[0]["asset"], rows[0]["software"]) not in _assets(path)
    others = {p: p.stat().st_mtime_ns for p in cfg.portal.folder.rglob("*.xlsx") if p != path}
    with make_session_factory(cfg)() as s:
        sid = next(sg.id for sg in s.scalars(select(Suggestion).where(Suggestion.cycle_id == res.cycle_id))
                   if sg.features.get("asset") == rows[0]["asset"])
        rv.approve(s, cfg, sid, "alice")
    out = portal.refresh_for_suggestion(cfg, sid)
    assert out and out.written == [group]
    assert (rows[0]["asset"], rows[0]["software"]) in _assets(path)
    assert {p: p.stat().st_mtime_ns for p in others} == others


def test_older_run_never_overwrites_newer_numbers(tmp_path: Path):
    cfg = _cfg(tmp_path)
    r1 = _run(cfg, tmp_path, _rows(), "c1", send=False)
    _run(cfg, tmp_path, _rows()[:60], "c2", send=False)
    with make_session_factory(cfg)() as s:
        assert s.get(Cycle, r1.cycle_id).status == "closed"
        assert portal.refresh(s, cfg, r1.cycle_id) is None


def test_group_with_nothing_this_week_is_emptied(tmp_path: Path):
    cfg = _cfg(tmp_path)
    rows = _rows()
    gone = rows[0]["support_group"]
    _run(cfg, tmp_path, rows, "c1", send=False)
    assert _assets(portal.dashboard_path(cfg, gone))
    _run(cfg, tmp_path, [r for r in rows if r["support_group"] != gone], "c2", send=False)
    path = portal.dashboard_path(cfg, gone)
    assert _assets(path) == []
    ws = load_workbook(path)["Dashboard"]
    assert ws["B5"].value == 0 and "No open findings" in ws["D7"].value


def test_open_file_does_not_fail_the_run(tmp_path: Path, monkeypatch):
    cfg = _cfg(tmp_path)
    rows = _rows()
    _run(cfg, tmp_path, rows, "c1", send=False)
    locked = portal.dashboard_path(cfg, rows[0]["support_group"])
    real = os.replace

    def replace(src, dst):
        if Path(dst) == locked:
            raise PermissionError(13, "in use", str(dst))
        return real(src, dst)

    monkeypatch.setattr(portal.os, "replace", replace)
    res = _run(cfg, tmp_path, rows, "c2", send=False)
    assert res.status == "completed" and "1 failed" in res.message
    assert not list((cfg.data_root / "portal_tmp").glob("*.xlsx"))


def test_cli_portal(tmp_path: Path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("paths: {data_root: data}\n", encoding="utf-8")
    from vmtool.config import load_config

    cfg = load_config(cfg_file)
    res = _run(cfg, tmp_path, synthetic.SAMPLE_ROWS, send=False)
    r = CliRunner().invoke(app, ["-c", str(cfg_file), "portal", "--group", "Web Hosting"])
    assert r.exit_code == 0, r.output
    assert res.cycle_id in r.output and "1 group dashboard(s) updated" in r.output and "automatic updates are off" in r.output
    assert portal.dashboard_path(cfg, "Web Hosting").is_file()
    assert CliRunner().invoke(app, ["-c", str(cfg_file), "portal", "--group", "nope"]).exit_code != 0
