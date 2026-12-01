"""Configuration: one YAML file validated with pydantic.

Every setting has a default, so a missing config file gives a working
(dry-run) setup. Sections used by later phases are defined now so the
example config is complete; they are marked with the phase that reads them.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from vmtool import APP_NAME

CONFIG_ENV_VAR = f"{APP_NAME.upper()}_CONFIG"
DEFAULT_CONFIG_NAME = "config.yaml"

# Canonical column key -> header text in the master sheet.
DEFAULT_COLUMNS: dict[str, str] = {
    "no": "#",
    "severity": "Severity (QDS)",
    "worst_qds": "Worst QDS",
    "n_critical": "Number of Critical (QDS 90-100)",
    "n_high": "Number of High (QDS 70-89)",
    "n_medium": "Number of Medium (QDS 40-69)",
    "n_low": "Number of Low (QDS 1-39)",
    "cvss": "CVSS (highest, reference only)",
    "software": "Vulnerable software / package",
    "installed_version": "Installed version(s)",
    "fixed_version": "Fixed version",
    "fix": "Fix / recommended update",
    "vuln_ids": "Vulnerability IDs (CVE / QID)",
    "status": "Status",
    "confirmed": "Confirmed or potential",
    "reported_by": "Reported by",
    "first_found": "First found",
    "last_found": "Last found",
    "exposure": "Exposure (External / Internal)",
    "asset": "Asset",
    "asset_type": "Asset type",
    "operating_system": "Operating system",
    "environment": "Environment",
    "ticket_ref": "Ticket ref (INC)",
    "ticket_state": "Ticket state",
    "support_group": "Support group",
    "owner": "Owner",
    "owner_mail": "Owner mail",
    "support_group_cmdb": "Support group (CMDB)",
    "support_group_mail": "Support group mail",
}
OPTIONAL_COLUMNS = ("support_group_mail", "operating_system")


class _Strict(BaseModel):
    # Unknown keys are errors, so a typo in the YAML does not silently fall back to a default.
    model_config = ConfigDict(extra="forbid")


class PathsConfig(_Strict):
    data_root: Path = Path("data")
    inbox: Path | None = None  # default: <data_root>/inbox


class DatabaseConfig(_Strict):
    url: str | None = None  # default: sqlite:///<data_root>/<app>.db


class ColumnsConfig(_Strict):
    mapping: dict[str, str] = Field(default_factory=lambda: dict(DEFAULT_COLUMNS))
    required: list[str] = Field(
        default_factory=lambda: [k for k in DEFAULT_COLUMNS if k not in OPTIONAL_COLUMNS]
    )

    @field_validator("mapping")
    @classmethod
    def _merge_defaults(cls, v: dict[str, str]) -> dict[str, str]:
        unknown = set(v) - set(DEFAULT_COLUMNS)
        if unknown:
            raise ValueError(f"unknown column keys: {sorted(unknown)}")
        return {**DEFAULT_COLUMNS, **{k: str(h).strip() for k, h in v.items()}}

    @model_validator(mode="after")
    def _required_known(self) -> "ColumnsConfig":
        unknown = set(self.required) - set(self.mapping)
        if unknown:
            raise ValueError(f"required lists unknown column keys: {sorted(unknown)}")
        return self


class DataConfig(_Strict):
    severities: list[str] = ["Critical", "High", "Medium", "Low"]  # also the sort order
    statuses: list[str] = ["New", "In Progress", "Resolved", "Risk Accepted"]
    email_statuses: list[str] = ["New", "In Progress"]
    group_column: Literal["support_group", "support_group_cmdb"] = "support_group"
    identity_fields: list[str] = ["asset", "software"]
    # Route group e-mail to the "Support group mail" mailbox instead of individual owners
    # (owner / owner mail then aren't needed to send). The column must be present.
    route_to_group: bool = False
    # Park findings (reassign to `park_group`, never e-mail) whose Asset type matches park_asset_types
    # (case-insensitive) or whose Operating system contains one of park_os_contains (case-insensitive).
    # For Windows 10/11 workstations: park_asset_types ["Workstation"], or park_os_contains ["windows 10", "windows 11"].
    park_asset_types: list[str] = []
    park_os_contains: list[str] = []
    park_group: str = "IT-workstation-temp"


class ValidationConfig(_Strict):
    anomaly_row_change_pct: float = 50.0
    anomaly_group_change_pct: float = 50.0
    max_held_share_pct: float = 30.0


class SlaConfig(_Strict):
    days: dict[str, int] = {"Critical": 7, "High": 30, "Medium": 60, "Low": 90}


class ScheduleConfig(_Strict):  # phase 3
    working_days: list[Literal["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]] = [
        "Sun", "Mon", "Tue", "Wed", "Thu",
    ]


class RemindersConfig(_Strict):  # phase 3
    after_working_days: int = 5  # working days since the last e-mail to the group
    max_reminders: int = 2
    escalation_cc: list[str] = []  # added to CC from reminder number `escalation_from_reminder`
    escalation_from_reminder: int = 2
    attach_group_file: bool = True
    run_at: str = "09:00"  # scheduler sends due reminders once per working day, at or after this local time

    @field_validator("run_at")
    @classmethod
    def _hhmm(cls, v: str) -> str:
        h, m = v.split(":")
        if not (0 <= int(h) < 24 and 0 <= int(m) < 60):
            raise ValueError("run_at must be HH:MM")
        return f"{int(h):02d}:{int(m):02d}"


class MailConfig(_Strict):  # phase 2
    provider: Literal["fake", "outlook"] = "fake"
    # True = drafts only. Real sending needs this set to false here; the CLI can only make it safer.
    dry_run: bool = True
    # inline = send during the run; agent = leave queued for `mail-agent` (split deployment)
    dispatch: Literal["inline", "agent"] = "inline"
    sending_account: str | None = None  # Outlook account SMTP address; None = Outlook default
    send_on_behalf_of: str | None = None  # shared mailbox address, if sending as/on behalf of it
    cc: list[str] = []
    bcc: list[str] = []
    vm_team_alert: list[str] = []  # hard-stop alerts and run reports
    vm_team_name: str = "Vulnerability Management team"
    subject_tag: str = "VM"
    subject_template: str = "{tracking} Vulnerability findings for {group}: {open} open, {critical} critical"
    template_dir: Path | None = None  # override the built-in templates (same file names)
    priority_rows: int = 15  # external/production findings listed in the body
    reply_within_working_days: int = 5
    allowed_domains: list[str] = []  # if set, any recipient outside these domains is dropped and reported
    test_redirect: str | None = None  # if set, every message goes only to this address (for test sends)
    attach_group_file: bool = True


class TrackingConfig(_Strict):  # phase 3
    scan_interval_minutes: int = 10  # used by the scheduler (phase 5)
    mailbox: str | None = None  # Outlook store display name to scan; default: sending account, else default
    ignore_senders: list[str] = []  # never count mail from these as replies
    ignore_vm_team: bool = True  # also ignore mail from sending account, cc, bcc and vm_team_alert
    max_scan_items: int = 5000  # newest inbox items examined per scan


class WatcherConfig(_Strict):  # phase 5
    enabled: bool = False  # inbox polling; `watch` still runs tracking/reminders when this is off
    poll_seconds: int = 30  # loop tick (inbox poll and schedule checks)
    stable_seconds: int = 10  # a file must keep the same size and timestamp this long before it is read
    patterns: list[str] = ["*.xlsx", "*.csv"]


class ResolutionConfig(_Strict):  # phase 6 (tier 1 is always on)
    tier2_enabled: bool = True
    tier3_enabled: bool = False  # also needs llm.enabled and llm.model
    threshold_high: float = 0.8
    threshold_medium: float = 0.5
    # false = approval mode: every inferred owner waits for review (approved mappings still apply).
    # true = "high" suggestions are applied and flagged "inferred". "low" is always held.
    auto_apply_high: bool = False
    history_cycles: int = 12  # how many past cycles tier 2 looks at
    rule_min_support: int = 3  # approvals sharing a pattern before a rule is proposed
    rule_min_precision: float = 0.9
    examples_max: int = 8  # similar resolved rows given to the LLM
    recent_decisions_max: int = 5  # recent approved/corrected cases given to the LLM


class LlmConfig(_Strict):  # phase 6
    enabled: bool = False
    base_url: str = "http://127.0.0.1:8000/v1"  # OpenAI-compatible (vLLM, Ollama /v1)
    model: str = ""
    api_key: str | None = None  # if the local server wants a token
    timeout_seconds: int = 30
    max_rows_per_run: int = 200
    # The client refuses hosts that do not resolve to loopback/private addresses unless listed here.
    allow_hosts: list[str] = []


class WebConfig(_Strict):  # phase 4
    host: str = "127.0.0.1"  # 0.0.0.0 to serve the LAN (put it behind TLS if you do)
    port: int = 8080
    session_hours: float = 12
    cookie_secure: bool = False  # true when served over HTTPS
    max_upload_mb: int = 1024  # a 1.5M-row CSV is several hundred MB
    ssl_certfile: Path | None = None  # PEM certificate; set with ssl_keyfile to serve HTTPS directly
    ssl_keyfile: Path | None = None  # PEM private key


class PortalConfig(_Strict):
    """Support-group dashboards: one workbook per group in a folder they can open (SharePoint / share)."""

    enabled: bool = False
    folder: Path | None = None  # e.g. the OneDrive-synced SharePoint library; default <data_root>/portal
    max_findings: int = 100_000  # rows in a group's Findings sheet (most urgent first)


class RunConfig(_Strict):
    stale_lock_hours: float = 6.0


class Config(_Strict):
    paths: PathsConfig = PathsConfig()
    database: DatabaseConfig = DatabaseConfig()
    columns: ColumnsConfig = ColumnsConfig()
    data: DataConfig = DataConfig()
    validation: ValidationConfig = ValidationConfig()
    sla: SlaConfig = SlaConfig()
    schedule: ScheduleConfig = ScheduleConfig()
    reminders: RemindersConfig = RemindersConfig()
    mail: MailConfig = MailConfig()
    tracking: TrackingConfig = TrackingConfig()
    watcher: WatcherConfig = WatcherConfig()
    resolution: ResolutionConfig = ResolutionConfig()
    llm: LlmConfig = LlmConfig()
    web: WebConfig = WebConfig()
    portal: PortalConfig = PortalConfig()
    run: RunConfig = RunConfig()

    # --- derived paths -------------------------------------------------
    @property
    def data_root(self) -> Path:
        return self.paths.data_root

    @property
    def inbox_dir(self) -> Path:
        return self.paths.inbox or self.data_root / "inbox"

    @property
    def processing_dir(self) -> Path:
        return self.inbox_dir / "processing"

    @property
    def rejected_dir(self) -> Path:
        return self.inbox_dir / "rejected"

    @property
    def cycles_dir(self) -> Path:
        return self.data_root / "cycles"

    @property
    def archive_dir(self) -> Path:
        return self.data_root / "archive"

    @property
    def logs_dir(self) -> Path:
        return self.data_root / "logs"

    @property
    def database_url(self) -> str:
        if self.database.url:
            return self.database.url
        return f"sqlite:///{(self.data_root / f'{APP_NAME}.db').as_posix()}"


def _resolve_paths(cfg: Config, base: Path) -> Config:
    def fix(p: Path | None) -> Path | None:
        if p is None:
            return None
        return p if p.is_absolute() else (base / p).resolve()

    cfg.paths.data_root = fix(cfg.paths.data_root)  # type: ignore[assignment]
    cfg.paths.inbox = fix(cfg.paths.inbox)
    cfg.mail.template_dir = fix(cfg.mail.template_dir)
    cfg.portal.folder = fix(cfg.portal.folder)
    cfg.web.ssl_certfile = fix(cfg.web.ssl_certfile)
    cfg.web.ssl_keyfile = fix(cfg.web.ssl_keyfile)
    return cfg


def load_config(path: Path | str | None = None) -> Config:
    """Load config from `path`, $<APP>_CONFIG, or ./config.yaml; defaults if none exists.

    Relative paths in the file are resolved against the file's directory.
    """
    explicit = path is not None or bool(os.environ.get(CONFIG_ENV_VAR))
    candidate = Path(path or os.environ.get(CONFIG_ENV_VAR) or DEFAULT_CONFIG_NAME)
    if candidate.is_file():
        raw = yaml.safe_load(candidate.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"{candidate}: top level must be a mapping")
        return _resolve_paths(Config.model_validate(raw), candidate.resolve().parent)
    if explicit:
        raise FileNotFoundError(f"config file not found: {candidate}")
    return _resolve_paths(Config(), Path.cwd())
