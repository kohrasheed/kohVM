"""`vmtool setup` and `vmtool start`. Desktop/Startup folders are redirected to temp dirs."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from vmtool.cli.main import app
from vmtool.config import load_config
from vmtool.store.db import make_session_factory
from vmtool.web import auth

PW = "correct horse battery"


@pytest.fixture
def here(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("VMTOOL_CONFIG", raising=False)
    return tmp_path


def _setup(here: Path, *extra: str, input: str | None = None):
    return CliRunner().invoke(app, ["-c", str(here / "config.yaml"), "setup", "--desktop", str(here / "desk"),
                                    "--startup", str(here / "startup"), *extra], input=input)


def test_setup_non_interactive(here: Path):
    r = _setup(here, "--yes", "--no-outlook", "--report-to", "vm@example.com", "--username", "alice",
               "--password", PW, "--no-start")
    assert r.exit_code == 0, r.output
    cfg = load_config(here / "config.yaml")
    assert cfg.watcher.enabled and cfg.mail.dry_run and cfg.mail.provider == "fake"
    assert cfg.mail.vm_team_alert == ["vm@example.com"] and cfg.mail.cc == ["vm@example.com"]
    assert cfg.inbox_dir.is_dir()
    with make_session_factory(cfg)() as s:
        assert auth.authenticate(s, "alice", PW)
    desk = sorted(p.name for p in (here / "desk").iterdir())
    assert desk == ["Start VM tool.cmd", "VM Dashboard.url", "VM Inbox (drop master sheets here).url"]
    assert "URL=http://127.0.0.1:8080/" in (here / "desk" / "VM Dashboard.url").read_text()
    assert "URL=file:///" in (here / "desk" / "VM Inbox (drop master sheets here).url").read_text()
    launcher = (here / "start-vmtool.cmd").read_bytes().decode()
    assert "\r\r\n" not in launcher and " start\r\n" in launcher and str(here / "config.yaml") in launcher and "goto loop" in launcher
    assert "if %errorlevel%==3 goto already" in launcher
    assert str(here / "start-vmtool.cmd") in (here / "startup" / "vmtool.cmd").read_text()
    assert "TEST (drafts only)" in r.output


def test_setup_again_switches_to_live_and_keeps_rest(here: Path):
    _setup(here, "--yes", "--no-outlook", "--report-to", "vm@example.com", "--username", "alice", "--password", PW,
           "--no-start")
    raw = yaml.safe_load((here / "config.yaml").read_text())
    raw["sla"] = {"days": {"Critical": 3}}
    (here / "config.yaml").write_text(yaml.safe_dump(raw))
    r = _setup(here, "--yes", "--outlook", "--sending-account", "vm@corp.example", "--live", "--no-autostart",
               "--no-shortcuts", "--no-start")
    assert r.exit_code == 0, r.output
    cfg = load_config(here / "config.yaml")
    assert not cfg.mail.dry_run and cfg.mail.provider == "outlook" and cfg.mail.sending_account == "vm@corp.example"
    assert cfg.sla.days["Critical"] == 3  # untouched settings survive
    assert cfg.mail.vm_team_alert == ["vm@example.com"]  # previous answer kept as default
    assert (here / "config.yaml.bak").is_file()
    assert not (here / "startup" / "vmtool.cmd").exists()  # auto-start switched off
    assert "LIVE" in r.output


def test_setup_interactive(here: Path):
    answers = "\n".join([
        "n",                 # Outlook?
        "vm@example.com",    # VM team
        "y",                 # CC team
        "y",                 # test mode
        "",                  # inbox: default
        "",                  # group dashboards folder: off
        "bob", PW, PW,       # login
        "y",                 # shortcuts
        "n",                 # autostart
        "n",                 # start now
    ]) + "\n"
    r = _setup(here, input=answers)
    assert r.exit_code == 0, r.output
    cfg = load_config(here / "config.yaml")
    assert cfg.mail.vm_team_alert == ["vm@example.com"] and cfg.mail.dry_run
    with make_session_factory(cfg)() as s:
        assert auth.authenticate(s, "bob", PW)
    assert (here / "desk" / "VM Dashboard.url").exists() and not (here / "startup" / "vmtool.cmd").exists()


def test_setup_offers_test_mode_without_classic_outlook(here: Path, monkeypatch):
    monkeypatch.setattr("vmtool.setup_wizard.outlook_accounts", lambda: [])
    r = _setup(here, "--yes", "--report-to", "vm@example.com", "--no-shortcuts", "--no-autostart", "--no-start")
    assert r.exit_code == 0, r.output
    assert "no mail account" in r.output
    assert load_config(here / "config.yaml").mail.provider == "fake"
    # An explicit --outlook is respected (e.g. Outlook will be set up later).
    r = _setup(here, "--yes", "--outlook", "--no-shortcuts", "--no-autostart", "--no-start")
    assert load_config(here / "config.yaml").mail.provider == "outlook"


def test_setup_rejects_bad_address(here: Path):
    r = _setup(here, "--yes", "--no-outlook", "--report-to", "not-an-address", "--no-start")
    assert r.exit_code == 1 and "Not an e-mail address" in r.output
    assert not (here / "config.yaml").exists()


def test_start_runs_jobs_and_dashboard(here: Path, monkeypatch):
    _setup(here, "--yes", "--no-outlook", "--report-to", "vm@example.com", "--no-shortcuts", "--no-autostart",
           "--no-start")
    cfg = load_config(here / "config.yaml")
    state = cfg.data_root / "scheduler_state.json"
    served = {}

    def fake_run(app_, host, port, **kw):
        served.update(host=host, port=port)
        for _ in range(100):  # the background jobs tick right away
            if state.exists():
                return
            time.sleep(0.1)

    monkeypatch.setattr("uvicorn.run", fake_run)
    r = CliRunner().invoke(app, ["-c", str(here / "config.yaml"), "start"])
    assert r.exit_code == 0, r.output
    assert served == {"host": "127.0.0.1", "port": 8080}
    assert state.exists()
    assert "Dashboard:              http://127.0.0.1:8080/" in r.output and str(cfg.inbox_dir) in r.output
    assert "TEST" in r.output and "stopped" in r.output


def test_start_when_already_running(here: Path, monkeypatch):
    import socket

    with socket.socket() as so:  # a port nothing listens on, so the probe finds "another program"
        so.bind(("127.0.0.1", 0))
        port = so.getsockname()[1]
    _setup(here, "--yes", "--no-outlook", "--report-to", "vm@example.com", "--port", str(port), "--no-shortcuts",
           "--no-autostart", "--no-start")

    def busy(*a, **kw):
        raise SystemExit(1)

    monkeypatch.setattr("uvicorn.run", busy)
    r = CliRunner().invoke(app, ["-c", str(here / "config.yaml"), "start"])
    assert r.exit_code == 3 and f"Port {port} is used by another program" in r.output
    assert f"setup --port {port + 1}" in r.output


def test_port_busy_message_tells_copies_apart(here: Path):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from vmtool.cli.main import _port_busy_message
    from vmtool.config import Config, PathsConfig, WebConfig
    from vmtool.web.app import _config_id

    mine = Config(paths=PathsConfig(data_root=here / "data"))
    other = Config(paths=PathsConfig(data_root=here / "elsewhere"))
    holder = {"cfg": mine}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("X-App", "vmtool")
            self.send_header("X-Config-Id", _config_id(holder["cfg"]))
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        port = srv.server_address[1]
        mine.web, other.web = WebConfig(port=port), WebConfig(port=port)
        url = f"http://127.0.0.1:{port}/"
        assert "already running with these settings" in _port_busy_message(mine, url)
        holder["cfg"] = other
        assert "different vmtool copy" in _port_busy_message(mine, url)
    finally:
        srv.shutdown()


def test_setup_port_option(here: Path):
    r = _setup(here, "--yes", "--no-outlook", "--report-to", "vm@example.com", "--port", "8081", "--no-shortcuts",
               "--no-autostart", "--no-start")
    assert r.exit_code == 0, r.output
    assert load_config(here / "config.yaml").web.port == 8081 and "127.0.0.1:8081" in r.output
