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


def test_defaults_without_file(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("VMTOOL_CONFIG", raising=False)
    cfg = load_config()
    assert isinstance(cfg, Config) and cfg.data_root == tmp_path / "data"
