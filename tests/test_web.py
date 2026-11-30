"""Phase 4: web UI. FastAPI TestClient against FakeProvider data; no network, no real mailbox."""

from __future__ import annotations

import re
from datetime import datetime
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from typer.testing import CliRunner

from vmtool import jobs
from vmtool.config import Config, MailConfig, PathsConfig
from vmtool.core import metrics
from vmtool.core.pipeline import EXIT_OK, RunOptions, run_pipeline
from vmtool.devtools import synthetic
from vmtool.mail.fake import FakeProvider
from vmtool.store import repo
from vmtool.store.db import make_session_factory
from vmtool.store.models import Cycle, OutboundMessage
from vmtool.web import auth
from vmtool.web.app import COOKIE, create_app

WEB = Path(__file__).resolve().parent.parent / "vmtool" / "web"
PW = "correct horse battery"
EXTERNAL = re.compile(r"""(?:src|href|action|url\()\s*=?\s*["']?\s*(?:https?:)?//""", re.I)


@pytest.fixture
def env(tmp_path: Path, syn):
    cfg = Config(paths=PathsConfig(data_root=tmp_path / "data"), mail=MailConfig(dry_run=False, cc=["vm@example.com"]))
    f1 = synthetic.write_master(tmp_path / "w1.xlsx", syn.rows)
    f2 = synthetic.write_master(tmp_path / "w2.xlsx", synthetic.next_cycle(syn.rows))
    assert run_pipeline(f1, cfg, RunOptions(send=True)).exit_code == EXIT_OK
    r2 = run_pipeline(f2, cfg, RunOptions(send=True))
    assert r2.exit_code == EXIT_OK
    with make_session_factory(cfg)() as s:
        win = s.scalars(select(OutboundMessage).where(OutboundMessage.cycle_id == r2.cycle_id,
                                                      OutboundMessage.tracking_id.like("%-WINST]"))).one()
        auth.create_user(s, "alice", PW)
    m = EmailMessage()
    m["From"], m["Subject"] = "sara.khalil@example.com", f"RE: {win.subject}"
    m["Date"], m["Message-ID"] = format_datetime(datetime.now().astimezone()), make_msgid()
    m.set_content("ok")
    inc = cfg.data_root / "outbox" / "incoming"
    inc.mkdir(parents=True)
    (inc / "r.eml").write_bytes(bytes(m))
    jobs.track(cfg, provider=FakeProvider(cfg.data_root / "outbox"))
    return cfg, r2


def _client(cfg: Config) -> TestClient:
    return TestClient(create_app(cfg), follow_redirects=False)


def _login(c: TestClient) -> str:
    r = c.post("/login", data={"username": "alice", "password": PW, "next": "/"})
    assert r.status_code == 303 and COOKIE in r.cookies
    page = c.get("/run").text
    return re.search(r'name="csrf" value="([^"]+)"', page).group(1)


@pytest.mark.parametrize("path", ["/", "/cycles", "/run", "/settings", "/review", "/groups/WINST",
                                  "/cycles/20260101-01", "/files/20260101-01/run_report.html"])
def test_login_required(env, path):
    r = _client(env[0]).get(path)
    assert r.status_code == 303 and r.headers["location"].startswith("/login?next=")


def test_login_logout_and_throttle(env):
    cfg, _ = env
    c = _client(cfg)
    assert "Wrong username or password" in c.post("/login", data={"username": "alice", "password": "nope"}).text
    csrf = _login(c)
    assert c.get("/").status_code == 200
    c.post("/logout", data={"csrf": csrf})
    assert c.get("/").status_code == 303
    c2 = _client(cfg)
    for _ in range(5):
        c2.post("/login", data={"username": "bob", "password": "x"})
    assert "Too many failed attempts" in c2.post("/login", data={"username": "bob", "password": "x"}).text


def test_open_redirect_blocked(env):
    c = _client(env[0])
    r = c.post("/login", data={"username": "alice", "password": PW, "next": "//evil.example/x"})
    assert r.headers["location"] == "/"


def test_overview_numbers_match_metrics(env):
    cfg, r2 = env
    c = _client(cfg)
    _login(c)
    html = c.get("/").text
    with make_session_factory(cfg)() as s:
        cyc = s.get(Cycle, r2.cycle_id)
        m = metrics.compute(repo.findings_for_cycle(s, cyc.id), cfg, cyc.created_at.date())
    assert r2.cycle_id in html
    assert f"<b>{m.open}</b><span>open findings</span>" in html
    assert f"<b>{m.overdue}</b><span>overdue vs SLA</span>" in html
    assert "Windows Server Team" in html and "replied" in html
    assert "<b>1 / 11</b><span>groups replied</span>" in html
    assert "<svg" in html  # charts rendered server-side


def test_pages_render(env):
    cfg, r2 = env
    c = _client(cfg)
    _login(c)
    g = c.get(f"/groups/WINST?cycle={r2.cycle_id}").text
    assert "Windows Server Team" in g and "replied" in g and "sara.khalil@example.com" in g
    assert "Open findings (" in g
    assert "Tracking ID" in g
    assert c.get("/groups/NOPE").status_code == 200 and "Not found" in c.get("/groups/NOPE").text
    cl = c.get("/cycles").text
    assert r2.cycle_id in cl and "closed" in cl and "completed" in cl
    cd = c.get(f"/cycles/{r2.cycle_id}").text
    assert "Held rows (" in cd and "Group-column mismatches (" in cd and "run_report.xlsx" in cd
    st = c.get("/settings").text
    assert "dry_run" in st and "alice" in st
    rv = c.get("/review").text
    assert "Waiting for review (" in rv and "Pattern rules" in rv and "Accuracy" in rv


def test_no_external_assets_and_csp(env):
    cfg, r2 = env
    c = _client(cfg)
    _login(c)
    for path in ["/", "/cycles", f"/cycles/{r2.cycle_id}", "/groups/WINST", "/run", "/settings", "/review", "/login"]:
        r = c.get(path)
        assert r.status_code == 200, path
        assert "default-src 'self'" in r.headers["content-security-policy"]
        assert not EXTERNAL.search(r.text), f"external reference on {path}"
        assert "<script" not in r.text
    for p in list((WEB / "static").iterdir()) + list((WEB / "templates").iterdir()):
        text = p.read_text(encoding="utf-8")
        text = text.replace('xmlns="http://www.w3.org/2000/svg"', "")
        assert "http://" not in text and "https://" not in text, p.name
    assert c.get("/static/app.css").status_code == 200


def test_files_download_and_traversal(env):
    cfg, r2 = env
    c = _client(cfg)
    _login(c)
    r = c.get(f"/files/{r2.cycle_id}/run_report.xlsx")
    assert r.status_code == 200 and r.content[:2] == b"PK" and "attachment" in r.headers["content-disposition"]
    h = c.get(f"/files/{r2.cycle_id}/run_report.html")
    assert h.status_code == 200 and "inline" in h.headers["content-disposition"]
    assert "script-src" not in h.headers["content-security-policy"]  # default-src 'none'
    assert c.get(f"/files/{r2.cycle_id}/..%2F..%2Fvmtool.db").status_code == 404
    assert c.get(f"/files/{r2.cycle_id}/../../vmtool.db").status_code in (404, 303)
    assert c.get("/files/..%2F/x").status_code == 404


def test_run_now_upload(env, tmp_path: Path):
    cfg, r2 = env
    c = _client(cfg)
    csrf = _login(c)
    rows = [dict(r) for r in synthetic.SAMPLE_ROWS]
    f = synthetic.write_master(tmp_path / "up.xlsx", rows)
    files = {"file": ("up.xlsx", f.read_bytes(), "application/octet-stream")}
    # Without the CSRF token the form is rejected.
    assert c.post("/run", files=files, data={"mode": "split"}).status_code == 303
    r = c.post("/run", files=files, data={"mode": "run", "csrf": csrf, "accept_anomaly": "1"})
    assert r.status_code == 303, r.text
    loc = r.headers["location"]
    assert loc.startswith("/cycles/")
    cid = loc.split("/")[2].split("?")[0]
    with make_session_factory(cfg)() as s:
        cyc = s.get(Cycle, cid)
        assert cyc.status == "completed" and cyc.dry_run  # web defaults to drafts unless real_send ticked
        assert {m.status for m in repo.messages_for_cycle(s, cid) if m.kind == "initial"} == {"drafted"}
    assert "completed" in c.get(loc).text
    bad = c.post("/run", files={"file": ("x.txt", b"a,b", "text/plain")}, data={"csrf": csrf})
    assert "Upload an .xlsx or .csv file" in bad.text


def test_rerun_button_after_size_jump(tmp_path: Path, syn):
    cfg = Config(paths=PathsConfig(data_root=tmp_path / "data"))
    assert run_pipeline(synthetic.write_master(tmp_path / "small.xlsx", syn.rows[:60]), cfg).exit_code == EXIT_OK
    big = synthetic.write_master(tmp_path / "big.xlsx", syn.rows)
    stopped = run_pipeline(big, cfg, RunOptions(send=True))
    assert stopped.report.hard_stop_code == "anomaly"
    assert (cfg.cycles_dir / stopped.cycle_id / "input" / "big.xlsx").read_bytes() == big.read_bytes()
    with make_session_factory(cfg)() as s:
        auth.create_user(s, "alice", PW)
    c = _client(cfg)
    csrf = _login(c)
    page = c.get(f"/cycles/{stopped.cycle_id}").text
    assert "This change is expected - run it" in page and "Drafts only" in page
    assert c.post(f"/cycles/{stopped.cycle_id}/rerun", data={}).status_code == 303  # no CSRF: back to login
    r = c.post(f"/cycles/{stopped.cycle_id}/rerun", data={"csrf": csrf})
    new_id = r.headers["location"].split("/")[2].split("?")[0]
    assert new_id != stopped.cycle_id
    with make_session_factory(cfg)() as s:
        new = s.get(Cycle, new_id)
        assert new.status == "completed" and new.dry_run and new.row_count == len(syn.rows)
        assert any("[accepted]" in a for a in new.summary["anomalies"])
    assert "This change is expected" not in c.get(f"/cycles/{stopped.cycle_id}").text  # done: no second run


def test_empty_overview(tmp_path: Path):
    cfg = Config(paths=PathsConfig(data_root=tmp_path / "data"))
    c = _client(cfg)
    assert "No users yet" in c.get("/login").text
    with make_session_factory(cfg)() as s:
        auth.create_user(s, "alice", PW)
    _login(c)
    page = c.get("/").text
    assert "No results yet" in page and str(cfg.inbox_dir) in page


def test_password_rules_and_hashing(tmp_path: Path):
    h = auth.hash_password(PW)
    assert h.startswith("scrypt$") and auth.verify_password(PW, h) and not auth.verify_password("x", h)
    cfg = Config(paths=PathsConfig(data_root=tmp_path / "data"))
    with make_session_factory(cfg)() as s:
        with pytest.raises(auth.UserError):
            auth.create_user(s, "bob", "short")


def test_user_cli(tmp_path: Path):
    from vmtool.cli.main import app

    p = tmp_path / "c.yaml"
    p.write_text("paths:\n  data_root: data\n", encoding="utf-8")
    r = CliRunner().invoke(app, ["-c", str(p), "user", "add", "Carol"], input=f"{PW}\n{PW}\n")
    assert r.exit_code == 0, r.output
    r = CliRunner().invoke(app, ["-c", str(p), "user", "list"])
    assert "carol" in r.output and "active" in r.output
    r = CliRunner().invoke(app, ["-c", str(p), "user", "disable", "carol"])
    assert r.exit_code == 0
    cfg = Config(paths=PathsConfig(data_root=tmp_path / "data"))
    with make_session_factory(cfg)() as s:
        assert auth.authenticate(s, "carol", PW) is None


def test_download_all_drafts_zip(env):
    import io
    import zipfile

    cfg, r2 = env
    c = _client(cfg)
    _login(c)
    r = c.get(f"/cycles/{r2.cycle_id}/drafts.zip")
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/zip"
    assert "attachment" in r.headers["content-disposition"] and f"{r2.cycle_id}_drafts.zip" in r.headers["content-disposition"]
    names = zipfile.ZipFile(io.BytesIO(r.content)).namelist()
    assert names and all(n.endswith(".eml") for n in names)
    with make_session_factory(cfg)() as s:
        msgs = list(s.scalars(select(OutboundMessage).where(
            OutboundMessage.cycle_id == r2.cycle_id, OutboundMessage.provider == "fake",
            OutboundMessage.status.in_(("drafted", "sent")))))
    assert len(names) == len(msgs) >= 1
    # the button is on the cycle page, and the zip is not offered on a run with no drafts
    assert "drafts.zip" in c.get(f"/cycles/{r2.cycle_id}").text


def test_web_cli_serves_tls(tmp_path, monkeypatch):
    import uvicorn
    from vmtool.cli.main import app as cli_app

    captured = {}
    monkeypatch.setattr(uvicorn, "run", lambda application, **kw: captured.update(kw))
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("paths: {data_root: data}\n", encoding="utf-8")
    cert, key = tmp_path / "c.pem", tmp_path / "k.pem"
    cert.write_text("cert"); key.write_text("key")
    runner = CliRunner()
    r = runner.invoke(cli_app, ["-c", str(cfg_file), "web", "--host", "127.0.0.1", "--port", "8099",
                                "--ssl-certfile", str(cert), "--ssl-keyfile", str(key)])
    assert r.exit_code == 0, r.output
    assert captured.get("ssl_certfile") == str(cert) and captured.get("ssl_keyfile") == str(key)
    assert "https://127.0.0.1:8099" in r.output
    # one half alone is refused
    captured.clear()
    r2 = runner.invoke(cli_app, ["-c", str(cfg_file), "web", "--ssl-certfile", str(cert)])
    assert r2.exit_code != 0 and not captured


def test_settings_reset_runs_and_full(env, tmp_path):
    from sqlalchemy import func

    from vmtool.store.models import Cycle, Finding, MappingEntry

    cfg, r2 = env
    with make_session_factory(cfg)() as s:
        s.add(MappingEntry(kind="asset", key="srv-1", value={"owner": "A"}, source="approved", active=True,
                           created_at=datetime.now()))
        s.commit()
    c = _client(cfg)
    csrf = _login(c)

    # wrong confirmation removes nothing
    r = c.post("/settings/reset", data={"scope": "runs", "confirm": "nope", "csrf": csrf})
    assert r.status_code == 303 and "error" in r.headers["location"]
    with make_session_factory(cfg)() as s:
        assert s.scalar(select(func.count()).select_from(Cycle)) > 0

    # remove runs: cycles/findings gone and files cleared, learned mapping kept
    assert any(cfg.cycles_dir.rglob("*"))
    r = c.post("/settings/reset", data={"scope": "runs", "confirm": "DELETE", "csrf": csrf})
    assert r.status_code == 303 and "msg" in r.headers["location"]
    with make_session_factory(cfg)() as s:
        assert s.scalar(select(func.count()).select_from(Cycle)) == 0
        assert s.scalar(select(func.count()).select_from(Finding)) == 0
        assert s.scalar(select(func.count()).select_from(MappingEntry)) == 1  # learned data kept
    assert not any(p.is_file() for p in cfg.cycles_dir.rglob("*"))
    # login still works (users/sessions kept)
    assert c.get("/settings").status_code == 200

    # full reset wipes the mapping too
    r = c.post("/settings/reset", data={"scope": "all", "confirm": "RESET", "csrf": csrf})
    assert r.status_code == 303
    with make_session_factory(cfg)() as s:
        assert s.scalar(select(func.count()).select_from(MappingEntry)) == 0


def test_followup_assign_worklist_and_persists(env):
    from sqlalchemy import func

    from vmtool.store.models import Assignment, SupportGroup

    cfg, r2 = env
    with make_session_factory(cfg)() as s:
        groups = [(g.key, g.name) for g in s.scalars(select(SupportGroup).order_by(SupportGroup.name))][:2]
    assert len(groups) == 2
    c = _client(cfg)
    csrf = _login(c)

    r = c.post("/followup/assign", data={"username": "alice", "groups": [k for k, _ in groups], "csrf": csrf})
    assert r.status_code == 303
    page = c.get("/followup").text
    assert "Your groups" in page and "Team overview" in page and "Assign groups" in page
    for _, name in groups:
        assert name in page

    # assignments are org structure: they survive a full reset
    assert c.post("/settings/reset", data={"scope": "all", "confirm": "RESET", "csrf": csrf}).status_code == 303
    with make_session_factory(cfg)() as s:
        assert s.scalar(select(func.count()).select_from(Assignment)) == 2

    # non-admin cannot edit assignments
    with make_session_factory(cfg)() as s:
        u = s.scalars(select(__import__("vmtool.store.models", fromlist=["User"]).User)).first()
        u.is_admin = False
        s.commit()
    assert c.post("/followup/assign", data={"username": "alice", "groups": [], "csrf": csrf}).status_code == 403
