"""Turn sheet rows into findings: identity, duplicates, data warnings, group mismatches.

Pure functions, no I/O. `analyze` is shared by `validate` and the full pipeline.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from vmtool.config import Config
from vmtool.core.resolve import resolve_owners
from vmtool.core.sheet import DATE_KEYS, Row, Sheet
from vmtool.core.text import norm_key, squash


@dataclass
class Finding:
    row: Row
    identity_key: str
    group_name: str | None  # as written in the chosen group column (whitespace squashed)
    group_key: str | None  # normalized; merges case/spacing variants
    owner: str | None
    owner_emails: list[str] = field(default_factory=list)
    held_reasons: list[str] = field(default_factory=list)
    resolution_tier: str | None = None
    emailable: bool = False

    @property
    def f(self) -> dict[str, Any]:
        return self.row.fields

    @property
    def row_number(self) -> int:
        return self.row.row_number

    @property
    def held(self) -> bool:
        return bool(self.held_reasons)


@dataclass
class Mismatch:
    row_number: int
    asset: Any
    support_group: str
    support_group_cmdb: str


@dataclass
class Analysis:
    sheet: Sheet
    findings: list[Finding]
    duplicates: list[tuple[int, int]]  # (row dropped, kept row it duplicates)
    warnings: list[tuple[int, str]]  # (row, message)
    mismatches: list[Mismatch]

    @property
    def rows_read(self) -> int:
        return len(self.sheet.rows)

    @property
    def held(self) -> list[Finding]:
        return [f for f in self.findings if f.held]

    @property
    def ready(self) -> list[Finding]:
        return [f for f in self.findings if not f.held]

    @property
    def emailable(self) -> list[Finding]:
        return [f for f in self.findings if f.emailable]

    @property
    def group_keys(self) -> set[str]:
        return {f.group_key for f in self.ready if f.group_key}

    @property
    def held_share_pct(self) -> float:
        return 100.0 * len(self.held) / len(self.findings) if self.findings else 0.0


def _signature(row: Row) -> bytes:
    # Exact duplicate = every mapped value equal except the finding number. A 16-byte digest per row,
    # not a copy of all values: at 1.5M rows that is the difference between megabytes and gigabytes.
    parts = "".join(f"{k}{norm_key(v)}" for k, v in sorted(row.fields.items()) if k != "no")
    return hashlib.blake2b(parts.encode(), digest_size=16).digest()


def _row_warnings(row: Row, cfg: Config) -> list[str]:
    f = row.fields
    out: list[str] = []
    sev_known = {norm_key(s) for s in cfg.data.severities}
    if f.get("severity") is None:
        out.append("blank severity")
    elif norm_key(f["severity"]) not in sev_known:
        out.append(f"unknown severity '{f['severity']}'")
    status_known = {norm_key(s) for s in cfg.data.statuses}
    if f.get("status") is None:
        out.append("blank status (not emailed)")
    elif norm_key(f["status"]) not in status_known:
        out.append(f"unknown status '{f['status']}' (not emailed)")
    for key in DATE_KEYS:
        v = f.get(key)
        if v is not None and not isinstance(v, date):
            out.append(f"{cfg.columns.mapping[key]} not a date: '{v}'")
    q = f.get("worst_qds")
    if q is not None and to_int(q) is None:
        out.append(f"Worst QDS not a number: '{q}'")
    if f.get("asset") is None:
        out.append("blank asset (cycle comparison unreliable)")
    return out


def to_int(v: Any) -> int | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        fv = float(v)
    except (TypeError, ValueError):
        return None
    return int(fv) if fv.is_integer() else None


def identity_key(row: Row, cfg: Config) -> str:
    return "|".join(norm_key(row.fields.get(k)) for k in cfg.data.identity_fields)


def build_finding(row: Row, cfg: Config) -> Finding:
    g = row.fields.get(cfg.data.group_column)
    group_name = squash(str(g)) if g is not None else None
    owner = row.fields.get("owner")
    return Finding(
        row=row,
        identity_key=identity_key(row, cfg),
        group_name=group_name,
        group_key=norm_key(group_name) or None,
        owner=squash(str(owner)) if owner is not None else None,
    )


def analyze(sheet: Sheet, cfg: Config) -> Analysis:
    findings: list[Finding] = []
    duplicates: list[tuple[int, int]] = []
    warnings: list[tuple[int, str]] = []
    mismatches: list[Mismatch] = []
    seen: dict[bytes, int] = {}

    for row in sheet.rows:
        sig = _signature(row)
        if sig in seen:
            duplicates.append((row.row_number, seen[sig]))
            continue
        seen[sig] = row.row_number
        warnings.extend((row.row_number, w) for w in _row_warnings(row, cfg))
        findings.append(build_finding(row, cfg))

        sg, cmdb = row.fields.get("support_group"), row.fields.get("support_group_cmdb")
        if sg is not None and cmdb is not None and norm_key(sg) != norm_key(cmdb):
            mismatches.append(Mismatch(row.row_number, row.fields.get("asset"), squash(str(sg)), squash(str(cmdb))))

    resolve_owners(findings, cfg)

    email_statuses = {norm_key(s) for s in cfg.data.email_statuses}
    for f in findings:
        f.emailable = not f.held and norm_key(f.f.get("status")) in email_statuses

    _park_findings(findings, cfg)
    return Analysis(sheet, findings, duplicates, warnings, mismatches)


def _park_findings(findings: list[Finding], cfg: Config) -> None:
    """Reassign matching findings (e.g. Windows 10/11 workstations) to the park group and never e-mail
    them. Runs last so it overrides owner resolution and the emailable flag."""
    types = {norm_key(t) for t in cfg.data.park_asset_types}
    os_subs = [s.casefold() for s in cfg.data.park_os_contains]
    if not types and not os_subs:
        return
    gkey = norm_key(cfg.data.park_group) or None
    for f in findings:
        os_val = str(f.f.get("operating_system") or "").casefold()
        if (types and norm_key(f.f.get("asset_type")) in types) or (os_subs and any(s in os_val for s in os_subs)):
            f.group_name, f.group_key = cfg.data.park_group, gkey
            f.owner_emails = []
            f.resolution_tier = None
            f.held_reasons = ["parked (workstation)"]
            f.emailable = False
