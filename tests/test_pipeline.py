from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook
from typer.testing import CliRunner

from vmtool.cli.main import app
from vmtool.config import DEFAULT_COLUMNS, Config
from vmtool.core import errors
from vmtool.core.findings import analyze
from vmtool.core.pipeline import (EXIT_BUSY, EXIT_ERROR, EXIT_HARD_STOP, EXIT_OK, RunOptions, run_pipeline,
                                  validate_file)
from vmtool.core.lock import run_lock
from vmtool.core.sheet import read_master
from vmtool.devtools import synthetic
from vmtool.store import repo
from vmtool.store.db import make_session_factory
from vmtool.store.models import Cycle, Finding

FIXTURES = Path(__file__).parent / "fixtures"
SEV_ORDER = {"Critical": 0, "High": 1, "Medium": 2, "Low": 3}


def _read_xlsx(path: Path) -> tuple[list[str], list[tuple]]:
    wb = load_workbook(path)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    return list(rows[0]), rows[1:]


# --- sample -----------------------------------------------------------------

def test_sample_run_produces_group_folders(cfg: Config, sample_file: Path):
    res = run_pipeline(sample_file, cfg, RunOptions())
    assert res.exit_code == EXIT_OK, res.message
    d = res.cycle_dir
    assert (d / "run_report.xlsx").is_file() and (d / "run_report.html").is_file()
    assert (d / "held_rows.xlsx").is_file()
    assert (cfg.archive_dir / res.cycle_id / sample_file.name).read_bytes() == sample_file.read_bytes()

    lines = {g.name: g for g in res.report.groups}
    # Resolved / Risk Accepted only: Database Services has nothing to email, so no file.
    assert lines["Database Services"].file is None
    assert lines["Database Services"].emailable == 0
    web = lines["Web Hosting"]
    assert web.emailable == 2 and web.recipients == ["nour.hamdan@example.com", "samir.daher@example.com"]
    # Linux Platform: one open (In Progress), one Resolved -> only the open one in the file.
    lnx_file = d / lines["Linux Platform"].file
    headers, rows = _read_xlsx(lnx_file)
    assert headers == [h for k, h in DEFAULT_COLUMNS.items() if k != "support_group_mail"]
    assert len(rows) == 1 and rows[0][headers.index("Asset")] == "PRD-LNX-014"
    assert lnx_file.name == f"linux-platform_{res.cycle_id}.xlsx"


def test_group_file_format_and_sort(cfg: Config, messy_file: Path):
    res = run_pipeline(messy_file, cfg)
    assert res.exit_code == EXIT_OK, res.message
    line = next(g for g in res.report.groups if g.name == "Windows Server Team")
    path = res.cycle_dir / line.file
    ws = load_workbook(path).active
    assert ws.freeze_panes == "A2"
    assert ws.auto_filter.ref and ws.auto_filter.ref.startswith("A1:")
    assert ws["A1"].font.bold
    headers, rows = _read_xlsx(path)
    si, qi, st = headers.index("Severity (QDS)"), headers.index("Worst QDS"), headers.index("Status")
    keys = [(SEV_ORDER[r[si]], -r[qi]) for r in rows]
    assert keys == sorted(keys)
    assert {r[st] for r in rows} <= {"New", "In Progress"}
    assert len(rows) == line.emailable


# --- messy fixture ----------------------------------------------------------

def test_messy_held_rows_and_mismatches(cfg: Config, syn: synthetic.Synthetic, messy_file: Path):
    res = run_pipeline(messy_file, cfg)
    assert res.exit_code == EXIT_OK, res.message
    rep = res.report
    m = syn.manifest
    assert rep.duplicates_dropped == len(m["duplicate_of"])
    by_reason: dict[str, int] = {}
    for h in rep.held_rows:
        for r in h["reasons"].split("; "):
            by_reason[r] = by_reason.get(r, 0) + 1
    # Rows with a tier-2 suggestion wait for review and keep their original reasons.
    pending = by_reason.pop("pending review", 0)
    assert pending == sum(1 for i in rep.inferred if i["status"] == "pending") > 0
    assert by_reason == {
        "blank owner": len(m["blank_owner"]),
        "blank owner mail": len(m["blank_owner_mail"]),
        "invalid owner mail": len(m["invalid_owner_mail"]),
        "blank support group": len(m["blank_support_group"]),
    }
    # Every row with a different CMDB group is listed (incl. the "Network Ops" spelling rows).
    assert len(rep.mismatches) >= len(m["cmdb_mismatch"])
    # Case/space variant merged; abbreviation kept separate but reported.
    names = {g.name for g in rep.groups}
    assert "Network Operations" in names and "Network Ops" in names
    assert not any(n.islower() for n in names)
    assert ("Network Operations", "Network Ops") in rep.name_variants
    held_file = res.cycle_dir / "held_rows.xlsx"
    headers, rows = _read_xlsx(held_file)
    assert headers[:2] == ["Source row", "Held reason"] and len(rows) == rep.held
    # Held rows never appear in group files.
    held_assets = {(h["asset"], h["software"]) for h in rep.held_rows}
    for g in rep.groups:
        if g.file:
            hd, rr = _read_xlsx(res.cycle_dir / g.file)
            ai, si = hd.index("Asset"), hd.index("Vulnerable software / package")
            assert not ({(r[ai], r[si]) for r in rr} & held_assets)


def test_findings_stored_and_codes_stable(cfg: Config, syn: synthetic.Synthetic, tmp_path: Path):
    f1 = synthetic.write_master(tmp_path / "a.xlsx", syn.rows)
    f2 = synthetic.write_master(tmp_path / "b.xlsx", synthetic.next_cycle(syn.rows))
    r1 = run_pipeline(f1, cfg)
    r2 = run_pipeline(f2, cfg)
    assert r1.exit_code == r2.exit_code == EXIT_OK
    codes1 = {g.name: (g.code, g.slug) for g in r1.report.groups}
    codes2 = {g.name: (g.code, g.slug) for g in r2.report.groups}
    assert codes1 == codes2
    assert r2.report.diff.previous_cycle == r1.cycle_id
    assert r2.report.diff.new == 20 and r2.report.diff.fixed > 0
    with make_session_factory(cfg)() as s:
        n = len(repo.findings_for_cycle(s, r1.cycle_id))
        assert n == r1.report.rows_read - r1.report.duplicates_dropped
        assert s.get(Cycle, r1.cycle_id).status == "closed"  # closed by the next completed cycle
        assert s.get(Cycle, r2.cycle_id).status == "completed"


def test_group_filter(cfg: Config, messy_file: Path):
    res = run_pipeline(messy_file, cfg, RunOptions(groups=["WINST"]))
    assert res.exit_code == EXIT_OK
    assert [g.name for g in res.report.groups if g.file] == ["Windows Server Team"]
    bad = run_pipeline(messy_file, cfg, RunOptions(groups=["no such group"], force=True))
    assert bad.exit_code == EXIT_ERROR and "matches no support group" in bad.message


def test_optional_group_mailbox_column(cfg: Config, tmp_path: Path):
    f = synthetic.write_master(tmp_path / "mb.xlsx", synthetic.SAMPLE_ROWS, include_mailbox=True)
    res = run_pipeline(f, cfg)
    web = next(g for g in res.report.groups if g.name == "Web Hosting")
    assert "web-team@example.com" in web.recipients


# --- hard stops ---------------------------------------------------------------

def test_duplicate_file_hard_stop_and_force(cfg: Config, sample_file: Path):
    assert run_pipeline(sample_file, cfg).exit_code == EXIT_OK
    again = run_pipeline(sample_file, cfg)
    assert again.exit_code == EXIT_HARD_STOP and again.report.hard_stop_code == errors.DUPLICATE_FILE
    assert "HARD STOP" in (again.cycle_dir / "run_report.html").read_text(encoding="utf-8")
    assert not (again.cycle_dir / "groups").exists()
    assert run_pipeline(sample_file, cfg, RunOptions(force=True)).exit_code == EXIT_OK


def test_unreadable_and_missing_file(cfg: Config, tmp_path: Path):
    bad = tmp_path / "bad.xlsx"
    bad.write_bytes(b"not a workbook")
    res = run_pipeline(bad, cfg)
    assert res.exit_code == EXIT_HARD_STOP and res.report.hard_stop_code == errors.UNREADABLE
    res = run_pipeline(tmp_path / "missing.xlsx", cfg)
    assert res.exit_code == EXIT_HARD_STOP and res.report.hard_stop_code == errors.UNREADABLE


def test_missing_required_columns(cfg: Config, tmp_path: Path):
    cols = dict(DEFAULT_COLUMNS)
    cols.pop("owner_mail")
    f = synthetic.write_master(tmp_path / "nocol.xlsx", synthetic.SAMPLE_ROWS, headers=cols)
    res = run_pipeline(f, cfg)
    assert res.exit_code == EXIT_HARD_STOP and res.report.hard_stop_code == errors.MISSING_COLUMNS
    assert "Owner mail" in res.message


def test_headers_trimmed(cfg: Config, tmp_path: Path):
    cols = {k: f"  {h} " for k, h in DEFAULT_COLUMNS.items()}
    f = synthetic.write_master(tmp_path / "pad.xlsx", synthetic.SAMPLE_ROWS, headers=cols)
    assert run_pipeline(f, cfg).exit_code == EXIT_OK


def test_too_many_held(cfg: Config, tmp_path: Path):
    rows = [dict(r) for r in synthetic.SAMPLE_ROWS]
    for r in rows[:3]:
        r["owner_mail"] = None  # 3/7 = 43% > 30%
    f = synthetic.write_master(tmp_path / "held.xlsx", rows)
    res = run_pipeline(f, cfg)
    assert res.exit_code == EXIT_HARD_STOP and res.report.hard_stop_code == errors.TOO_MANY_HELD


def test_anomaly_hard_stop_and_accept(cfg: Config, syn: synthetic.Synthetic, tmp_path: Path):
    assert run_pipeline(synthetic.write_master(tmp_path / "full.xlsx", syn.rows), cfg).exit_code == EXIT_OK
    small = synthetic.write_master(tmp_path / "small.xlsx", syn.rows[:100])
    res = run_pipeline(small, cfg)
    assert res.exit_code == EXIT_HARD_STOP and res.report.hard_stop_code == errors.ANOMALY
    ok = run_pipeline(small, cfg, RunOptions(accept_anomaly=True))
    assert ok.exit_code == EXIT_OK and any("[accepted]" in a for a in ok.report.anomalies)


def test_first_cycle_skips_anomaly(cfg: Config, syn: synthetic.Synthetic, tmp_path: Path):
    f = synthetic.write_master(tmp_path / "small.xlsx", syn.rows[:50])
    assert run_pipeline(f, cfg).exit_code == EXIT_OK


def test_lock_busy(cfg: Config, sample_file: Path):
    from vmtool import APP_NAME

    with run_lock(cfg.data_root / f"{APP_NAME}.lock", 6):
        assert run_pipeline(sample_file, cfg).exit_code == EXIT_BUSY


def test_interrupted_cycle_is_recovered(cfg: Config, sample_file: Path):
    from vmtool.store import repo as r

    with make_session_factory(cfg)() as s:
        s.add(Cycle(id="20260101-01", created_at=r.now(), status="running", source_filename="x.xlsx",
                    file_hash="abc", dry_run=True, options={}, summary={}))
        s.commit()
    assert run_pipeline(sample_file, cfg).exit_code == EXIT_OK
    with make_session_factory(cfg)() as s:
        c = s.get(Cycle, "20260101-01")
        assert c.status == "error" and "interrupted" in c.summary["errors"][0]


def test_validate_writes_nothing(cfg: Config, messy_file: Path):
    res = validate_file(messy_file, cfg)
    assert res.exit_code == EXIT_OK and res.analysis.held
    assert not cfg.cycles_dir.exists()


def test_date_cells_and_extra_columns(cfg: Config, tmp_path: Path):
    """Real exports may store dates as date cells and carry extra columns; both must survive the split."""
    from datetime import date

    wb = Workbook()
    ws = wb.active
    headers = [h for k, h in DEFAULT_COLUMNS.items() if k != "support_group_mail"] + ["Extra note"]
    ws.append(headers)
    for i, r in enumerate(synthetic.SAMPLE_ROWS, 1):
        vals = {**r, "no": i, "first_found": date.fromisoformat(r["first_found"])}
        ws.append([vals.get(k) for k in DEFAULT_COLUMNS if k != "support_group_mail"] + [f"note {i}"])
    f = tmp_path / "dates.xlsx"
    wb.save(f)
    res = run_pipeline(f, cfg)
    assert res.exit_code == EXIT_OK and not res.report.warnings
    line = next(g for g in res.report.groups if g.name == "Web Hosting")
    hd, rows = _read_xlsx(res.cycle_dir / line.file)
    assert hd[-1] == "Extra note"
    assert all(r[hd.index("First found")].year == 2026 for r in rows)


# --- CLI ------------------------------------------------------------------------

def _cli(cfg_path: Path, *args: str):
    return CliRunner().invoke(app, ["-c", str(cfg_path), *args])


@pytest.fixture
def cfg_file(tmp_path: Path) -> Path:
    p = tmp_path / "config.yaml"
    p.write_text("paths:\n  data_root: data\n", encoding="utf-8")
    return p


def test_cli_exit_codes(cfg_file: Path, sample_file: Path, tmp_path: Path):
    r = _cli(cfg_file, "validate", str(sample_file))
    assert r.exit_code == EXIT_OK, r.output
    r = _cli(cfg_file, "run", "--dry-run", str(sample_file))
    assert r.exit_code == EXIT_OK, r.output
    assert "drafted" in r.output
    r = _cli(cfg_file, "split", str(sample_file))
    assert r.exit_code == EXIT_HARD_STOP and "duplicate_file" in r.output
    r = _cli(cfg_file, "validate", str(sample_file))
    assert r.exit_code == EXIT_HARD_STOP
    r = _cli(cfg_file, "status")
    assert r.exit_code == EXIT_OK and "hard_stop" in r.output and "completed" in r.output
    bad = tmp_path / "bad.xlsx"
    bad.write_bytes(b"x")
    assert _cli(cfg_file, "run", str(bad)).exit_code == EXIT_HARD_STOP


# --- the user's 60-row test sheet, if present in the repo root -------------------

TEST_60 = Path(__file__).parent.parent / "VM_master_test_60rows.xlsx"


@pytest.mark.skipif(not TEST_60.exists(), reason="VM_master_test_60rows.xlsx not present")
def test_user_60_row_sheet(cfg: Config):
    res = run_pipeline(TEST_60, cfg, RunOptions(send=True))
    assert res.exit_code == EXIT_OK, res.message
    rep = res.report
    assert (rep.rows_read, rep.duplicates_dropped, rep.held, rep.emailable) == (61, 1, 4, 41)
    assert len(rep.groups) == 6 and len(rep.mismatches) == 2
    assert sum(1 for s in rep.sends if s["status"] == "drafted") == sum(1 for g in rep.groups if g.emailable)


# --- the user's real sample, if dropped into tests/fixtures ---------------------

REAL_SAMPLE = FIXTURES / "VM_master_sample.xlsx"


@pytest.mark.skipif(not REAL_SAMPLE.exists(), reason="VM_master_sample.xlsx not provided")
def test_real_sample(cfg: Config):
    sheet = read_master(REAL_SAMPLE.read_bytes(), cfg)
    a = analyze(sheet, cfg)
    assert a.rows_read == 7
    res = run_pipeline(REAL_SAMPLE, cfg)
    assert res.exit_code == EXIT_OK, res.message


def test_park_workstations_reassigned_and_not_emailed(tmp_path: Path, cfg: Config):
    cfg.data.park_asset_types = ["Workstation"]
    cfg.data.park_os_contains = ["windows 10"]
    base = synthetic.SAMPLE_ROWS[0]
    rows = [
        dict(base),  # a Web server with a real owner: stays normal, emailable
        {**base, "asset": "WS-001", "asset_type": "Workstation", "operating_system": "Windows 11 Pro",
         "support_group": "End User Computing", "status": "New"},
        {**base, "asset": "SRV-OLD", "asset_type": "Server", "operating_system": "Windows 10 Enterprise",
         "support_group": "Server Ops", "status": "New"},
    ]
    f = synthetic.write_master(tmp_path / "m.xlsx", rows)
    a = analyze(read_master(f.read_bytes(), cfg), cfg)
    by_asset = {x.f.get("asset"): x for x in a.findings}
    for asset in ("WS-001", "SRV-OLD"):  # parked by asset type and by OS match
        p = by_asset[asset]
        assert p.group_name == "IT-workstation-temp" and not p.emailable
        assert p.held_reasons == ["parked (workstation)"]
    assert by_asset[base["asset"]].emailable and by_asset[base["asset"]].group_name != "IT-workstation-temp"


def test_route_to_group_uses_group_mailbox(tmp_path: Path, cfg: Config):
    cfg.data.route_to_group = True
    base = synthetic.SAMPLE_ROWS[0]
    rows = [
        {**base, "owner": None, "owner_mail": None, "support_group": "Web Hosting",
         "support_group_mail": "web-team@example.com", "status": "New"},
        {**base, "asset": "NOMAIL-1", "owner": None, "owner_mail": None, "support_group": "No Mailbox Group",
         "support_group_mail": None, "status": "New"},
    ]
    f = synthetic.write_master(tmp_path / "m.xlsx", rows, include_mailbox=True)
    a = analyze(read_master(f.read_bytes(), cfg), cfg)
    by_asset = {x.f.get("asset"): x for x in a.findings}
    routed = by_asset[base["asset"]]
    assert routed.emailable and routed.owner_emails == ["web-team@example.com"] and not routed.held
    held = by_asset["NOMAIL-1"]  # no group mailbox -> held, not emailed
    assert not held.emailable and "blank support group mail" in held.held_reasons
