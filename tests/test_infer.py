"""Phase 6: owner inference (tier 2 rules/history, tier 3 LLM), review queue, learning, accuracy, replay.

No real LLM: a fake client object, and a throwaway local HTTP server for the HTTP client test."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from openpyxl import load_workbook
from sqlalchemy import func, select

from vmtool.config import Config, LlmConfig, PathsConfig, ResolutionConfig
from vmtool.core import review as rv
from vmtool.core.infer import asset_patterns
from vmtool.core.pipeline import EXIT_OK, RunOptions, run_pipeline, validate_file
from vmtool.core.replay import replay
from vmtool.devtools import synthetic
from vmtool.llm.client import LlmClient, LlmError
from vmtool.store.db import make_session_factory
from vmtool.store.models import Finding, MappingEntry, PatternRule, Suggestion

import random


def _cfg(tmp_path: Path, **res) -> Config:
    return Config(paths=PathsConfig(data_root=tmp_path / "data"), resolution=ResolutionConfig(**res))


def _base() -> list[dict]:
    return [dict(r) for r in synthetic.build(rows=60, seed=3, messy=False).rows]


def _new(group: str, n: int, **over) -> dict:
    g = next(x for x in synthetic.GROUPS if x[0] == group)
    r = synthetic.clean_row(random.Random(n), g, 900 + n, synthetic.SOFTWARE[n % len(synthetic.SOFTWARE)])
    r["status"] = "New"
    r.update(over)
    return r


def _run(cfg: Config, tmp_path: Path, rows: list[dict], name: str):
    # force: two sheets written from the same rows within one second are byte-identical (same hash).
    res = run_pipeline(synthetic.write_master(tmp_path / f"{name}.xlsx", rows), cfg,
                       RunOptions(accept_anomaly=True, force=True))
    assert res.exit_code == EXIT_OK, res.message
    return res


def _suggestions(cfg: Config, cycle_id: str) -> dict[str, Suggestion]:
    with make_session_factory(cfg)() as s:
        return {sg.features.get("asset"): sg for sg in s.scalars(select(Suggestion).where(
            Suggestion.cycle_id == cycle_id, Suggestion.kind == "owner"))}


@pytest.fixture
def two_cycles(tmp_path: Path):
    """Cycle 1 clean; cycle 2 with rows that tier 2 can resolve from different evidence."""
    cfg = _cfg(tmp_path)
    base = _base()
    r1 = _run(cfg, tmp_path, base, "c1")
    rows = [dict(r) for r in base]
    hist = rows[0]
    hist["owner"], hist["owner_mail"] = None, None  # same asset known from cycle 1
    lnx_owner = next(r for r in base if r["support_group"] == "Linux Platform")
    rows += [
        _new("Linux Platform", 1, owner=lnx_owner["owner"], owner_mail=None),  # owner's address known elsewhere
        _new("Linux Platform", 2, support_group=None, support_group_cmdb="Linux Platform",
             owner=lnx_owner["owner"], owner_mail=lnx_owner["owner_mail"]),  # group from CMDB
        _new("Middleware", 3, owner=None, owner_mail=None),  # group has exactly one owner
        _new("Web Hosting", 4, support_group=None, support_group_cmdb=None, owner=None, owner_mail=None),  # nothing
    ]
    r2 = _run(cfg, tmp_path, rows, "c2")
    return cfg, r1, r2, rows


# --- tier 2 -----------------------------------------------------------------------------

def test_tier2_suggestions_with_confidence_and_reason(two_cycles):
    cfg, r1, r2, rows = two_cycles
    sg = _suggestions(cfg, r2.cycle_id)
    h = sg[rows[0]["asset"]]
    assert h.source == "history" and h.level == "high" and "same asset was with" in h.reason
    assert h.suggested["owner_mail"] == synthetic.email_for(h.suggested["owner"])
    assert sg[rows[60]["asset"]].source == "owner_email" and sg[rows[60]["asset"]].confidence == 0.9
    c = sg[rows[61]["asset"]]
    assert c.source == "cmdb" and c.suggested["group"] == "Linux Platform" and c.level == "high"
    m = sg[rows[62]["asset"]]
    assert m.source == "group_owner" and m.suggested["owner"] == "Ziad Kanaan" and m.level == "medium"
    assert rows[63]["asset"] not in sg  # no evidence at all: just held, nothing queued
    assert {x.status for x in sg.values()} == {"pending"}  # approval mode: nothing applied
    assert r2.report.pending_review >= 4
    # Pending rows are held and not e-mailed.
    with make_session_factory(cfg)() as s:
        f = s.get(Finding, h.finding_id)
        assert f.held_reason.startswith("pending review") and not f.emailable


def test_auto_apply_high_flags_inferred(tmp_path: Path):
    cfg = _cfg(tmp_path, auto_apply_high=True)
    base = _base()
    _run(cfg, tmp_path, base, "c1")
    rows = [dict(r) for r in base]
    rows[0]["owner"], rows[0]["owner_mail"] = None, None
    rows.append(_new("Middleware", 3, owner=None, owner_mail=None))  # medium: stays pending
    r2 = _run(cfg, tmp_path, rows, "c2")
    inferred = {i["asset"]: i for i in r2.report.inferred}
    assert inferred[rows[0]["asset"]]["status"] == "auto_applied"
    assert inferred[rows[-1]["asset"]]["status"] == "pending"
    with make_session_factory(cfg)() as s:
        f = s.scalars(select(Finding).where(Finding.cycle_id == r2.cycle_id, Finding.asset == rows[0]["asset"])).one()
        assert f.resolution_tier == "tier2" and f.held_reason is None
    # The group file carries the filled-in owner.
    line = next(g for g in r2.report.groups if g.name == rows[0]["support_group"])
    if rows[0]["status"] in ("New", "In Progress"):
        ws = load_workbook(r2.cycle_dir / line.file).active
        hdr = [c.value for c in ws[1]]
        hit = [r for r in ws.iter_rows(min_row=2, values_only=True) if r[hdr.index("Asset")] == rows[0]["asset"]]
        assert hit and hit[0][hdr.index("Owner")] and "@" in hit[0][hdr.index("Owner mail")]
    assert "Inferred owners" in load_workbook(r2.cycle_dir / "run_report.xlsx", read_only=True).sheetnames


def test_pipeline_unchanged_with_llm_off_or_unreachable(tmp_path: Path, syn):
    off = _cfg(tmp_path / "a")
    r_off = run_pipeline(synthetic.write_master(tmp_path / "m.xlsx", syn.rows), off)
    on = Config(paths=PathsConfig(data_root=tmp_path / "b" / "data"), resolution=ResolutionConfig(tier3_enabled=True),
                llm=LlmConfig(enabled=True, model="x", base_url="http://127.0.0.1:9/v1", timeout_seconds=2))
    r_on = run_pipeline(synthetic.write_master(tmp_path / "m2.xlsx", syn.rows), on)
    assert r_off.exit_code == r_on.exit_code == EXIT_OK
    assert r_off.report.held == r_on.report.held and r_off.report.emailable == r_on.report.emailable
    assert any("LLM unavailable" in e for e in r_on.report.errors)


def test_validate_counts_inference_without_writing(tmp_path: Path, syn):
    cfg = _cfg(tmp_path)
    res = validate_file(synthetic.write_master(tmp_path / "m.xlsx", syn.rows), cfg)
    assert res.exit_code == EXIT_OK
    assert any("pending review" in f.held_reasons for f in res.analysis.held)
    with make_session_factory(cfg)() as s:
        assert s.scalar(select(func.count(Suggestion.id))) == 0


# --- review and learning ---------------------------------------------------------------------

def test_approve_feeds_mapping_and_next_cycle_resolves(two_cycles, tmp_path: Path):
    cfg, r1, r2, rows = two_cycles
    sg = _suggestions(cfg, r2.cycle_id)
    target = sg[rows[61]["asset"]]  # CMDB suggestion, status New -> e-mailable after approval
    with make_session_factory(cfg)() as s:
        d = rv.approve(s, cfg, target.id, "alice")
        assert "file rebuilt" in d.note
        m = s.scalars(select(MappingEntry).where(MappingEntry.kind == "asset", MappingEntry.active.is_(True))).one()
        assert m.value["group"] == "Linux Platform" and m.created_by == "alice"
        f = s.get(Finding, target.finding_id)
        assert f.held_reason is None and f.emailable and f.resolution_tier == "tier2"
    grp_file = r2.cycle_dir / "groups" / "linux-platform" / f"linux-platform_{r2.cycle_id}.xlsx"
    ws = load_workbook(grp_file).active
    hdr = [c.value for c in ws[1]]
    row = [r for r in ws.iter_rows(min_row=2, values_only=True) if r[hdr.index("Asset")] == rows[61]["asset"]]
    assert row and row[0][hdr.index("Support group")] == "Linux Platform"
    # Next cycle: same blank group resolves from the approved mapping, applied even in approval mode.
    r3 = _run(cfg, tmp_path, rows, "c3")
    s3 = _suggestions(cfg, r3.cycle_id)[rows[61]["asset"]]
    assert s3.status == "auto_applied" and s3.source == "mapping"


def test_reject_is_remembered_and_correct_is_learned(two_cycles, tmp_path: Path):
    cfg, r1, r2, rows = two_cycles
    sg = _suggestions(cfg, r2.cycle_id)
    with make_session_factory(cfg)() as s:
        rv.reject(s, sg[rows[0]["asset"]].id, "alice", "not theirs any more")
        rv.correct(s, cfg, sg[rows[62]["asset"]].id, "alice", "Middleware", "Nadia Odeh", "nadia.odeh@example.com")
        with pytest.raises(rv.ReviewError):
            rv.correct(s, cfg, sg[rows[60]["asset"]].id, "alice", "Linux Platform", "X", "not-an-email")
    r3 = _run(cfg, tmp_path, rows, "c3")
    s3 = _suggestions(cfg, r3.cycle_id)
    assert rows[0]["asset"] not in s3 or s3[rows[0]["asset"]].source != "history"
    m = s3[rows[62]["asset"]]
    assert m.status == "auto_applied" and m.suggested["owner"] == "Nadia Odeh"


def test_alias_suggestion_and_approval(tmp_path: Path):
    cfg = _cfg(tmp_path)
    base = _base()
    _run(cfg, tmp_path, base, "c1")
    rows = [dict(r) for r in base]
    for r in rows:
        if r["support_group"] == "Network Operations":
            r["support_group"] = "Network Ops"
            break
    r2 = _run(cfg, tmp_path, rows, "c2")
    with make_session_factory(cfg)() as s:
        al = s.scalars(select(Suggestion).where(Suggestion.kind == "alias")).one()
        assert al.suggested == {"variant": "Network Ops", "group": "Network Operations"}
        assert "alias" in rv.approve(s, cfg, al.id, "alice").note
    r3 = _run(cfg, tmp_path, rows, "c3")
    assert "Network Ops" not in {g.name for g in r3.report.groups}
    assert any("renamed by approved group aliases" in a for a in r3.report.anomalies)


def test_rule_proposed_from_approvals_then_used(tmp_path: Path):
    cfg = _cfg(tmp_path)
    base = _base()
    _run(cfg, tmp_path, base, "c1")
    sec = next(r for r in base if r["support_group"] == "Security Engineering")
    extra = [_new("Security Engineering", 10 + i, asset=f"PRD-ZZZ-00{i}", support_group=None,
                  support_group_cmdb="Security Engineering", owner=sec["owner"], owner_mail=sec["owner_mail"])
             for i in range(1, 4)]
    r2 = _run(cfg, tmp_path, base + extra, "c2")
    sg = _suggestions(cfg, r2.cycle_id)
    with make_session_factory(cfg)() as s:
        notes = [rv.approve(s, cfg, sg[f"PRD-ZZZ-00{i}"].id, "alice").note for i in range(1, 4)]
        assert "pattern rule" in notes[-1]
        rule = s.scalars(select(PatternRule).where(PatternRule.pattern == "*-ZZZ-*")).one()
        assert rule.status == "proposed" and rule.support == 3 and rule.group == "Security Engineering"
        assert not s.scalars(select(PatternRule).where(PatternRule.pattern == "PRD-*-*")).first()  # contradicted
        rv.decide_rule(s, rule.id, True, "alice")
    new = _new("Security Engineering", 20, asset="DR-ZZZ-009", support_group=None, support_group_cmdb=None,
               owner=sec["owner"], owner_mail=sec["owner_mail"])
    r3 = _run(cfg, tmp_path, base + extra + [new], "c3")
    s3 = _suggestions(cfg, r3.cycle_id)["DR-ZZZ-009"]
    assert s3.source == "rule" and s3.suggested["group"] == "Security Engineering" and "*-ZZZ-*" in s3.reason


def test_outcome_misrouted_switches_off_mapping(two_cycles):
    cfg, r1, r2, rows = two_cycles
    sid = _suggestions(cfg, r2.cycle_id)[rows[61]["asset"]].id
    with make_session_factory(cfg)() as s:
        rv.approve(s, cfg, sid, "alice")
        with pytest.raises(rv.ReviewError):
            rv.set_outcome(s, sid, "maybe", "alice")
        assert "switched off" in rv.set_outcome(s, sid, "misrouted", "alice").note
        assert not s.scalars(select(MappingEntry).where(MappingEntry.suggestion_id == sid,
                                                        MappingEntry.active.is_(True))).all()


def test_accuracy_report(two_cycles):
    cfg, r1, r2, rows = two_cycles
    sg = _suggestions(cfg, r2.cycle_id)
    with make_session_factory(cfg)() as s:
        rv.approve(s, cfg, sg[rows[0]["asset"]].id, "a")
        rv.reject(s, sg[rows[60]["asset"]].id, "a")
        acc = rv.accuracy(s, r2.cycle_id)
    tiers = {r["key"]: r for r in acc["by_tier"]}
    assert tiers["tier 2"]["approved"] == 1 and tiers["tier 2"]["rejected"] == 1
    assert tiers["tier 2"]["approval_rate"] == 0.5
    assert {r["key"] for r in acc["by_level"]} <= {"high", "medium", "low"}


def test_replay_changes_nothing_live(two_cycles):
    cfg, r1, r2, rows = two_cycles
    with make_session_factory(cfg)() as s:
        rv.approve(s, cfg, _suggestions(cfg, r2.cycle_id)[rows[0]["asset"]].id, "a")
        before = s.scalar(select(func.count(Suggestion.id))), s.scalar(select(func.count(MappingEntry.id)))
        alt = cfg.model_copy(deep=True)
        alt.resolution.auto_apply_high = True
        res = replay(s, alt, r2.cycle_id)
        after = s.scalar(select(func.count(Suggestion.id))), s.scalar(select(func.count(MappingEntry.id)))
    assert before == after
    assert res.summary["would_auto_apply"] >= 2  # history + cmdb are high
    # The approved history suggestion is re-proposed (mapping created later is not used) and matches the human.
    hist = next(r for r in res.rows if r.asset == rows[0]["asset"])
    assert hist.replay_source == "history" and hist.verdict == "right"


# --- tier 3 ---------------------------------------------------------------------------------

class FakeLlm:
    model = "fake-model"

    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def complete_json(self, messages, schema, name):
        self.calls.append(json.loads(messages[1]["content"].split("\n", 1)[1]))
        return self.reply(self.calls[-1]) if callable(self.reply) else self.reply


def _llm_cfg(tmp_path: Path) -> Config:
    return Config(paths=PathsConfig(data_root=tmp_path / "data"), resolution=ResolutionConfig(tier3_enabled=True),
                  llm=LlmConfig(enabled=True, model="fake-model"))


def test_tier3_valid_suggestion(tmp_path: Path, monkeypatch):
    cfg = _llm_cfg(tmp_path)
    base = _base()
    web = [r for r in base if r["support_group"] == "Web Hosting"][0]
    row = _new("Web Hosting", 4, asset="PRD-WEB-950", support_group=None, support_group_cmdb=None, owner=None,
               owner_mail=None)
    fake = FakeLlm({"support_group": "Web Hosting", "owner": web["owner"], "reason": "WEB in the asset name",
                    "model_confidence": 0.9})
    monkeypatch.setattr("vmtool.core.pipeline.make_llm", lambda c: fake)
    r = _run(cfg, tmp_path, base + [row], "c1")
    payload = fake.calls[0]
    assert payload["finding"]["asset"] == "PRD-WEB-950"
    assert all(set(g) == {"support_group", "owners"} for g in payload["known_groups"])
    assert payload["similar_resolved_assets"]  # examples were given
    sg = _suggestions(cfg, r.cycle_id)["PRD-WEB-950"]
    assert sg.tier == 3 and sg.source == "llm" and sg.model == "fake-model" and sg.prompt_version == "owner-v1"
    assert sg.suggested["owner_mail"] == web["owner_mail"] and sg.status == "pending"
    # Tool-computed confidence: evidence from similar *-WEB-* assets + model figure, not the model alone.
    assert 0.5 < sg.confidence <= 0.8 + 1e-9 and "evidence" in sg.reason


def test_tier3_invented_names_are_rejected(tmp_path: Path, monkeypatch):
    cfg = _llm_cfg(tmp_path)
    base = _base()
    row = _new("Web Hosting", 4, asset="PRD-QQQ-951", support_group=None, support_group_cmdb=None, owner=None,
               owner_mail=None)
    fake = FakeLlm({"support_group": "Imaginary Team", "owner": "Nobody", "reason": "x", "model_confidence": 1})
    monkeypatch.setattr("vmtool.core.pipeline.make_llm", lambda c: fake)
    r = _run(cfg, tmp_path, base + [row], "c1")
    sg = _suggestions(cfg, r.cycle_id)["PRD-QQQ-951"]
    assert sg.status == "invalid" and "not in the known list" in sg.reason
    assert any(h["asset"] == "PRD-QQQ-951" for h in r.report.held_rows)


class _Handler(BaseHTTPRequestHandler):
    bodies: list = []
    mode = "ok"

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _Handler.bodies.append(body)
        if _Handler.mode == "no_schema" and body["response_format"]["type"] == "json_schema":
            self.send_response(400)
            self.end_headers()
            return
        content = '```json\n{"support_group": "A", "owner": "B", "reason": "r", "model_confidence": 0.5}\n```'
        out = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


@pytest.fixture
def local_llm():
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    _Handler.bodies.clear()
    yield f"http://127.0.0.1:{srv.server_address[1]}/v1"
    srv.shutdown()


def test_http_client_schema_and_fallback(local_llm):
    c = LlmClient(LlmConfig(enabled=True, model="m", base_url=local_llm))
    out = c.complete_json([{"role": "user", "content": "x"}], {"type": "object"}, "t")
    assert out["support_group"] == "A"
    b = _Handler.bodies[0]
    assert b["model"] == "m" and b["temperature"] == 0 and b["response_format"]["type"] == "json_schema"
    _Handler.mode = "no_schema"
    try:
        assert c.complete_json([{"role": "user", "content": "x"}], {"type": "object"}, "t")["owner"] == "B"
        assert _Handler.bodies[-1]["response_format"] == {"type": "json_object"}
    finally:
        _Handler.mode = "ok"


def test_client_refuses_public_host_and_times_out():
    with pytest.raises(LlmError, match="refusing"):
        LlmClient(LlmConfig(enabled=True, model="m", base_url="http://8.8.8.8/v1")).complete_json([], {}, "t")
    with pytest.raises(LlmError, match="unreachable"):
        LlmClient(LlmConfig(enabled=True, model="m", base_url="http://127.0.0.1:9/v1", timeout_seconds=1)
                  ).complete_json([], {}, "t")


def test_asset_patterns():
    assert asset_patterns("PRD-SEC-001") == ["PRD-*-*", "*-SEC-*"]
    assert asset_patterns("hostname") == []


# --- web + CLI ----------------------------------------------------------------------------

def test_web_review_approve(two_cycles):
    import re

    from fastapi.testclient import TestClient

    from vmtool.web import auth
    from vmtool.web.app import create_app

    cfg, r1, r2, rows = two_cycles
    with make_session_factory(cfg)() as s:
        auth.create_user(s, "alice", "correct horse battery")
    c = TestClient(create_app(cfg), follow_redirects=False)
    c.post("/login", data={"username": "alice", "password": "correct horse battery"})
    page = c.get("/review").text
    assert "Waiting for review" in page and rows[61]["asset"] in page and "Support group (CMDB) column" in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    sid = _suggestions(cfg, r2.cycle_id)[rows[61]["asset"]].id
    assert c.post(f"/review/{sid}/approve", data={}).status_code == 303  # no CSRF -> back to login
    r = c.post(f"/review/{sid}/approve", data={"csrf": csrf})
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    assert _suggestions(cfg, r2.cycle_id)[rows[61]["asset"]].status == "approved"
    assert "alice" in c.get("/review").text  # recent decisions


def test_cli_review_and_replay(two_cycles, tmp_path: Path):
    from typer.testing import CliRunner

    from vmtool.cli.main import app

    cfg, r1, r2, rows = two_cycles
    p = tmp_path / "c.yaml"
    p.write_text(f"paths:\n  data_root: '{cfg.data_root.as_posix()}'\n", encoding="utf-8")
    run = lambda *a: CliRunner().invoke(app, ["-c", str(p), *a])  # noqa: E731
    out = run("review", "list").output
    assert "history" in out and "cmdb" in out
    sid = _suggestions(cfg, r2.cycle_id)[rows[0]["asset"]].id
    assert run("review", "approve", str(sid)).exit_code == 0
    assert run("review", "approve", str(sid)).exit_code == 1  # already decided
    assert "approval rate" in run("review", "accuracy").output
    r = run("replay", "--cycle", r2.cycle_id, "--auto-apply-high")
    assert r.exit_code == 0 and "would_auto_apply" in r.output and "report:" in r.output
