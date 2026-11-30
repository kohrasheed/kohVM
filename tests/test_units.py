from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from vmtool.config import DEFAULT_COLUMNS, Config, load_config
from vmtool.core.consolidate import similar_names
from vmtool.core.errors import LockBusy
from vmtool.core.lock import run_lock
from vmtool.core.text import make_code, norm_key, parse_emails, slugify

ROOT = Path(__file__).parent.parent


def test_example_config_loads_and_matches_defaults():
    cfg = load_config(ROOT / "config.example.yaml")
    assert cfg.mail.dry_run is True
    assert cfg.data.email_statuses == ["New", "In Progress"]
    assert cfg.columns.mapping == DEFAULT_COLUMNS
    assert cfg.data_root.is_absolute()


def test_config_rejects_typos(tmp_path: Path):
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump({"mail": {"dryrun": False}}))
    with pytest.raises(Exception):
        load_config(p)


def test_partial_column_mapping_merges(tmp_path: Path):
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump({"columns": {"mapping": {"asset": "Host name"}}}))
    cfg = load_config(p)
    assert cfg.columns.mapping["asset"] == "Host name"
    assert cfg.columns.mapping["owner"] == "Owner"


def test_missing_explicit_config_is_error(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "nope.yaml")


@pytest.mark.parametrize("value,valid,invalid", [
    ("first.last@example.com", ["first.last@example.com"], []),
    ("First.Last@Example.com; b@example.org", ["first.last@example.com", "b@example.org"], []),
    ("first.last@", [], ["first.last@"]),
    ("first last@example.com", [], ["first last@example.com"]),
    ("first.last.example.com", [], ["first.last.example.com"]),
    (None, [], []),
])
def test_parse_emails(value, valid, invalid):
    assert parse_emails(value) == (valid, invalid)


def test_slug_and_code():
    assert slugify("Storage & Backup / EMEA") == "storage-backup-emea"
    assert slugify("CON") == "con-group"
    assert slugify("***") == "group"
    assert make_code("Network Operations") == "NETO"
    assert make_code("Windows Server Team") == "WINST"
    assert norm_key("  network   OPERATIONS ") == "network operations"


def test_similar_names():
    pairs = similar_names(["Network Ops", "Network Operations", "Web Hosting", "Windows Server Team"])
    assert pairs == [("Network Operations", "Network Ops")]


def test_lock_blocks_second_holder(tmp_path: Path):
    p = tmp_path / "x.lock"
    with run_lock(p, stale_hours=6):
        with pytest.raises(LockBusy):
            with run_lock(p, stale_hours=6):
                pass
    assert not p.exists()


def test_stale_lock_is_taken_over(tmp_path: Path):
    import os, time

    p = tmp_path / "x.lock"
    p.write_text("pid=1")
    old = time.time() - 10 * 3600
    os.utime(p, (old, old))
    with run_lock(p, stale_hours=6):
        assert "pid=" in p.read_text()


def test_lock_of_dead_process_is_taken_over_at_once(tmp_path: Path):
    import socket
    import subprocess
    import sys

    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()  # a pid that has exited
    lock = tmp_path / "x.lock"
    lock.write_text(f"pid={p.pid} host={socket.gethostname()} since=now")
    with run_lock(lock, stale_hours=6):  # fresh file, but its owner is gone
        pass
    lock.write_text(f"pid={p.pid} host=some-other-host since=now")
    with pytest.raises(LockBusy):  # cannot check other hosts: wait for the age limit
        with run_lock(lock, stale_hours=6):
            pass


def test_outlook_without_mail_account_fails_fast(monkeypatch):
    from vmtool.mail import outlook
    from vmtool.mail.base import MailError, OutgoingMessage

    monkeypatch.setattr(outlook, "classic_outlook_accounts", lambda: [])
    calls = []
    real = outlook._default_dispatch

    def counting():
        calls.append(1)
        return real()

    p = outlook.OutlookComProvider(dispatch=counting)
    msg = OutgoingMessage(to=["a@example.com"], subject="s", html_body="b")
    for _ in range(3):
        with pytest.raises(MailError, match="no mail account"):
            p.create_draft(msg)
    assert len(calls) == 1  # no relaunch per message


def test_defaults_without_file(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("VMTOOL_CONFIG", raising=False)
    cfg = load_config()
    assert isinstance(cfg, Config) and cfg.data_root == tmp_path / "data"


def test_sqlite_busy_timeout_lets_writers_wait(tmp_path: Path):
    from sqlalchemy import text

    from vmtool.store.db import make_engine

    cfg = Config.model_validate({"paths": {"data_root": str(tmp_path / "data")}})
    with make_engine(cfg).connect() as conn:
        assert conn.execute(text("PRAGMA journal_mode")).scalar().lower() == "wal"
        assert conn.execute(text("PRAGMA busy_timeout")).scalar() == 30000
