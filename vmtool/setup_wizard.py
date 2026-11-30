"""One-time setup helpers used by `vmtool setup`: write the config, make the launcher,
desktop shortcuts and the auto-start entry. No admin rights needed.

Auto-start uses the user's Startup folder (not a Windows service): classic Outlook can only
be automated from the logged-on user's own session.
"""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from vmtool import APP_NAME
from vmtool.config import Config

LAUNCHER_NAME = f"start-{APP_NAME}.cmd"
EXIT_ALREADY_RUNNING = 3


@dataclass
class Answers:
    outlook: bool = False
    sending_account: str | None = None
    shared_mailbox: str | None = None
    report_to: list[str] = field(default_factory=list)
    cc_team: bool = True
    test_mode: bool = True
    inbox: str | None = None  # None = <data_root>/inbox
    port: int | None = None  # dashboard port; None = keep current (default 8080)
    portal: str | None = None  # group dashboards folder; "" = off; None = keep current


def write_config(path: Path, a: Answers) -> Config:
    """Merge the answers into the existing config file (backed up) or a new one; return the validated config."""
    raw: dict[str, Any] = {}
    if path.is_file():
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
    paths = raw.setdefault("paths", {})
    paths.setdefault("data_root", "data")
    if a.inbox:
        paths["inbox"] = a.inbox
    mail = raw.setdefault("mail", {})
    mail["provider"] = "outlook" if a.outlook else "fake"
    mail["dry_run"] = bool(a.test_mode)
    mail["sending_account"] = a.sending_account or None
    mail["send_on_behalf_of"] = a.shared_mailbox or None
    mail["vm_team_alert"] = list(a.report_to)
    mail["cc"] = list(a.report_to) if a.cc_team else []
    raw.setdefault("watcher", {})["enabled"] = True
    if a.port:
        raw.setdefault("web", {})["port"] = int(a.port)
    if a.portal is not None:
        portal = raw.setdefault("portal", {})
        portal["enabled"] = bool(a.portal)
        portal["folder"] = a.portal or None

    cfg = Config.model_validate(raw)  # fail before writing anything invalid
    header = (f"# {APP_NAME} configuration, written by `{APP_NAME} setup`.\n"
              f"# Run `{APP_NAME} setup` again to change these answers. Every other setting and its\n"
              "# default is listed in config.example.yaml.\n")
    path.write_text(header + yaml.safe_dump(raw, sort_keys=False, allow_unicode=True), encoding="utf-8", newline="")
    from vmtool.config import load_config

    return load_config(path)


def vmtool_command() -> list[str]:
    """How to call this installation of the tool."""
    exe = Path(sys.executable).with_name(f"{APP_NAME}.exe" if os.name == "nt" else APP_NAME)
    if exe.exists():
        return [str(exe)]
    return [sys.executable, "-m", APP_NAME]


def write_launcher(project_dir: Path, config_path: Path) -> Path:
    """start-vmtool.cmd: runs `vmtool start`, restarts it if it crashes, stops if already running."""
    cmd = " ".join(f'"{c}"' for c in vmtool_command())
    text = (
        "@echo off\r\n"
        f"title {APP_NAME}\r\n"
        f'cd /d "{project_dir}"\r\n'
        ":loop\r\n"
        f'{cmd} -c "{config_path}" start\r\n'
        f"if %errorlevel%=={EXIT_ALREADY_RUNNING} goto already\r\n"
        f"echo {APP_NAME} stopped. Restarting in 30 seconds - close this window to stop it for good.\r\n"
        "timeout /t 30 /nobreak >nul\r\n"
        "goto loop\r\n"
        ":already\r\n"
        f"echo {APP_NAME} did not start - see the message above.\r\n"
        "pause\r\n"
    )
    path = project_dir / LAUNCHER_NAME
    path.write_text(text, encoding="utf-8", newline="")
    return path


def dashboard_url(cfg: Config) -> str:
    host = "127.0.0.1" if cfg.web.host in ("0.0.0.0", "::", "") else cfg.web.host
    scheme = "https" if (cfg.web.ssl_certfile and cfg.web.ssl_keyfile) else "http"
    return f"{scheme}://{host}:{cfg.web.port}/"


def _url_file(path: Path, url: str) -> Path:
    path.write_text(f"[InternetShortcut]\r\nURL={url}\r\n", encoding="utf-8", newline="")
    return path


def make_shortcuts(desktop: Path, cfg: Config, launcher: Path) -> list[Path]:
    desktop.mkdir(parents=True, exist_ok=True)
    cfg.inbox_dir.mkdir(parents=True, exist_ok=True)
    start = desktop / "Start VM tool.cmd"
    start.write_text(f'@echo off\r\nstart "{APP_NAME}" /min "{launcher}"\r\n', encoding="utf-8", newline="")
    return [
        _url_file(desktop / "VM Dashboard.url", dashboard_url(cfg)),
        _url_file(desktop / "VM Inbox (drop master sheets here).url", cfg.inbox_dir.resolve().as_uri()),
        start,
    ]


def install_autostart(startup: Path, launcher: Path) -> Path:
    startup.mkdir(parents=True, exist_ok=True)
    path = startup / f"{APP_NAME}.cmd"
    path.write_text(f'@echo off\r\nstart "{APP_NAME}" /min "{launcher}"\r\n', encoding="utf-8", newline="")
    return path


def remove_autostart(startup: Path) -> bool:
    path = startup / f"{APP_NAME}.cmd"
    if path.exists():
        path.unlink()
        return True
    return False


def desktop_dir() -> Path:
    """The real Desktop folder (handles OneDrive redirection on Windows)."""
    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as k:
                return Path(os.path.expandvars(winreg.QueryValueEx(k, "Desktop")[0]))
        except OSError:
            pass
    return Path.home() / "Desktop"


def startup_dir() -> Path:
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def outlook_accounts() -> list[str] | None:
    """Mail accounts set up in classic Outlook (read from the registry - Outlook is not started).

    None = cannot tell (not Windows); [] = classic Outlook is not set up for mail on this PC.
    """
    from vmtool.mail.outlook import classic_outlook_accounts

    return classic_outlook_accounts()
