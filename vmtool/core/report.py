"""Run report: built once per run, saved as .xlsx and .html in the cycle folder."""

from __future__ import annotations

import html
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.styles import Font

from vmtool import APP_NAME
from vmtool.core.consolidate import Group
from vmtool.core.findings import Analysis
from vmtool.core.split import write_table


@dataclass
class GroupLine:
    name: str
    code: str
    slug: str
    resolved: int
    emailable: int
    by_severity: dict[str, int]
    owners: int
    recipients: list[str]
    file: str | None  # relative to cycle folder
    selected: bool
    note: str = ""


@dataclass
class CycleDiff:
    previous_cycle: str | None
    new: int = 0
    carried_over: int = 0
    fixed: int = 0


@dataclass
class RunReport:
    cycle_id: str
    status: str  # completed | hard_stop | error
    source_file: str
    file_hash: str
    started: str
    finished: str = ""
    dry_run: bool = True
    options: dict[str, Any] = field(default_factory=dict)
    hard_stop_code: str | None = None
    hard_stop_reason: str | None = None
    rows_read: int = 0
    duplicates_dropped: int = 0
    held: int = 0
    resolved: int = 0
    emailable: int = 0
    by_status: dict[str, int] = field(default_factory=dict)
    by_severity: dict[str, int] = field(default_factory=dict)
    by_tier: dict[str, int] = field(default_factory=dict)
    groups: list[GroupLine] = field(default_factory=list)
    held_rows: list[dict[str, Any]] = field(default_factory=list)
    mismatches: list[dict[str, Any]] = field(default_factory=list)
    name_variants: list[tuple[str, str]] = field(default_factory=list)
    warnings: list[tuple[int, str]] = field(default_factory=list)
    duplicates: list[tuple[int, int]] = field(default_factory=list)
    inferred: list[dict[str, Any]] = field(default_factory=list)  # tier 2/3 suggestions (applied or pending)
    pending_review: int = 0
    anomalies: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    send: str = ""
    sends: list[dict[str, Any]] = field(default_factory=list)  # group, code, status, recipients, note
    diff: CycleDiff | None = None

    # ------------------------------------------------------------------
    def fill_from(self, a: Analysis, groups: list[Group], selected: set[str] | None) -> None:
        self.rows_read = a.rows_read
        self.duplicates_dropped = len(a.duplicates)
        self.duplicates = a.duplicates
        self.held = len(a.held)
        self.resolved = len(a.ready)
        self.emailable = len(a.emailable)
        self.by_status = dict(Counter(str(f.f.get("status") or "(blank)") for f in a.findings))
        self.by_severity = dict(Counter(str(f.f.get("severity") or "(blank)") for f in a.findings))
        self.by_tier = dict(Counter(f.resolution_tier or "held" for f in a.findings))
        self.warnings = a.warnings
        self.mismatches = [
            {"row": m.row_number, "asset": m.asset, "support_group": m.support_group, "cmdb": m.support_group_cmdb}
            for m in a.mismatches
        ]
        self.held_rows = [
            {
                "row": f.row_number,
                "no": f.f.get("no"),
                "asset": f.f.get("asset"),
                "software": f.f.get("software"),
                "status": f.f.get("status"),
                "support_group": f.group_name,
                "owner": f.owner,
                "owner_mail": f.f.get("owner_mail"),
                "reasons": "; ".join(f.held_reasons),
            }
            for f in a.held
        ]
        for g in groups:
            sel = selected is None or g.key in selected
            note = []
            if not g.emailable:
                note.append("nothing to email (no open findings)")
            elif not sel:
                note.append("not selected (--group)")
            if g.invalid_mailboxes:
                note.append("invalid group mailbox ignored")
            if len(g.spellings) > 1:
                note.append("merged spellings: " + " | ".join(g.spellings))
            self.groups.append(
                GroupLine(
                    name=g.name,
                    code=g.code,
                    slug=g.slug,
                    resolved=len(g.findings),
                    emailable=len(g.emailable),
                    by_severity=dict(Counter(str(f.f.get("severity") or "(blank)") for f in g.emailable)),
                    owners=len(g.owners),
                    recipients=g.recipients,
                    file=None,
                    selected=sel,
                    note="; ".join(note),
                )
            )

    def summary(self) -> dict[str, Any]:
        """Compact JSON-safe summary stored on the cycle (no finding rows)."""
        return {
            "status": self.status,
            "rows_read": self.rows_read,
            "duplicates_dropped": self.duplicates_dropped,
            "held": self.held,
            "resolved": self.resolved,
            "emailable": self.emailable,
            "by_status": self.by_status,
            "by_severity": self.by_severity,
            "by_tier": self.by_tier,
            "groups": [{"name": g.name, "code": g.code, "emailable": g.emailable, "file": g.file} for g in self.groups],
            "mismatches": len(self.mismatches),
            "inferred_applied": sum(1 for i in self.inferred if i["status"] == "auto_applied"),
            "pending_review": self.pending_review,
            "name_variants": [list(p) for p in self.name_variants],
            "warnings": len(self.warnings),
            "anomalies": self.anomalies,
            "errors": self.errors,
            "send": self.send,
            "sends": self.sends,
            "diff": vars(self.diff) if self.diff else None,
            "hard_stop": {"code": self.hard_stop_code, "reason": self.hard_stop_reason} if self.hard_stop_code else None,
        }

    def summary_pairs(self) -> list[tuple[str, Any]]:
        pairs: list[tuple[str, Any]] = [
            ("Cycle", self.cycle_id),
            ("Status", self.status),
            ("Source file", self.source_file),
            ("SHA-256", self.file_hash),
            ("Started", self.started),
            ("Finished", self.finished),
            ("Dry run", "yes" if self.dry_run else "no"),
            ("Options", ", ".join(f"{k}={v}" for k, v in self.options.items() if v) or "-"),
        ]
        if self.hard_stop_code:
            pairs += [("HARD STOP", self.hard_stop_code), ("Reason", self.hard_stop_reason)]
        pairs += [
            ("Rows read", self.rows_read),
            ("Exact duplicates dropped", self.duplicates_dropped),
            ("Held rows", self.held),
            ("Resolved rows", self.resolved),
            ("Rows to email (open statuses)", self.emailable),
            ("Groups", len(self.groups)),
            ("Groups with something to email", sum(1 for g in self.groups if g.emailable)),
            ("Group-column mismatches", len(self.mismatches)),
            ("Possible group-name variants", len(self.name_variants)),
            ("Data warnings", len(self.warnings)),
            ("Inferred owners applied", sum(1 for i in self.inferred if i["status"] == "auto_applied")),
            ("Waiting for review", self.pending_review),
            ("Send", self.send or "-"),
        ]
        for k, v in sorted(self.by_status.items()):
            pairs.append((f"Status: {k}", v))
        for k, v in sorted(self.by_severity.items()):
            pairs.append((f"Severity: {k}", v))
        for k, v in sorted(self.by_tier.items()):
            pairs.append((f"Resolution: {k}", v))
        if self.diff:
            pairs += [
                ("Compared with cycle", self.diff.previous_cycle or "(first cycle)"),
                ("New open findings", self.diff.new),
                ("Carried over", self.diff.carried_over),
                ("Fixed since previous", self.diff.fixed),
            ]
        pairs += [(f"Anomaly", a) for a in self.anomalies]
        pairs += [(f"Error", e) for e in self.errors]
        return pairs

    # --- writers --------------------------------------------------------
    def _tables(self) -> list[tuple[str, list[str], list[list[Any]]]]:
        return [
            (
                "Groups",
                ["Group", "Code", "Folder", "Resolved", "To email", "Critical", "High", "Medium", "Low",
                 "Owners", "Recipients", "File", "Note"],
                [
                    [g.name, g.code, g.slug, g.resolved, g.emailable,
                     *(g.by_severity.get(s, 0) for s in ("Critical", "High", "Medium", "Low")),
                     g.owners, "; ".join(g.recipients), g.file or "", g.note]
                    for g in self.groups
                ],
            ),
            (
                "E-mails",
                ["Group", "Code", "Status", "Tracking ID", "Recipients", "Note"],
                [[m["group"], m["code"], m["status"], m.get("tracking_id", ""), m["recipients"], m["note"]]
                 for m in self.sends],
            ),
            (
                "Held rows",
                ["Row", "#", "Asset", "Software", "Status", "Support group", "Owner", "Owner mail", "Reasons"],
                [[h["row"], h["no"], h["asset"], h["software"], h["status"], h["support_group"], h["owner"],
                  h["owner_mail"], h["reasons"]] for h in self.held_rows],
            ),
            (
                "Inferred owners",
                ["Row", "Asset", "Group", "Owner", "Owner mail", "Status", "Confidence", "Level", "Tier", "Source",
                 "Reason"],
                [[i["row"], i["asset"], i["group"], i["owner"], i["owner_mail"],
                  "applied (inferred)" if i["status"] == "auto_applied" else "waiting for review",
                  i["confidence"], i["level"], i["tier"], i["source"], i["reason"]] for i in self.inferred],
            ),
            (
                "Group mismatches",
                ["Row", "Asset", "Support group", "Support group (CMDB)"],
                [[m["row"], m["asset"], m["support_group"], m["cmdb"]] for m in self.mismatches],
            ),
            ("Name variants", ["Name A", "Name B"], [list(p) for p in self.name_variants]),
            ("Warnings", ["Row", "Warning"], [list(w) for w in self.warnings]),
            ("Duplicates", ["Dropped row", "Duplicate of row"], [list(d) for d in self.duplicates]),
        ]

    def write_xlsx(self, path: Path) -> None:
        write_table(path, ["Item", "Value"], [[k, _cell(v)] for k, v in self.summary_pairs()], "Summary")
        wb = load_workbook(path)
        for title, headers, rows in self._tables():
            ws = wb.create_sheet(title[:31])
            ws.append(headers)
            for r in rows:
                ws.append([_cell(v) for v in r])
            ws.freeze_panes = "A2"
            for c in ws[1]:
                c.font = Font(bold=True)
        wb.save(path)

    def write_html(self, path: Path) -> None:
        e = lambda v: html.escape("" if v is None else str(v))  # noqa: E731
        parts = [
            "<!doctype html><html><head><meta charset='utf-8'>",
            f"<title>{e(APP_NAME)} run report {e(self.cycle_id)}</title>",
            "<style>body{font:14px system-ui,Segoe UI,sans-serif;margin:24px;color:#1b1b1b}"
            "table{border-collapse:collapse;margin:8px 0 24px}td,th{border:1px solid #ccc;padding:4px 8px;"
            "text-align:left;vertical-align:top}th{background:#1f3864;color:#fff}"
            ".stop{background:#fde2e1;border:1px solid #c00;padding:12px;margin-bottom:16px}"
            "h2{margin-top:28px}</style></head><body>",
            f"<h1>Run report {e(self.cycle_id)}</h1>",
        ]
        if self.hard_stop_code:
            parts.append(f"<div class='stop'><b>HARD STOP ({e(self.hard_stop_code)}):</b> {e(self.hard_stop_reason)}"
                         "<br>Nothing was sent.</div>")
        parts.append("<table>")
        parts += [f"<tr><th>{e(k)}</th><td>{e(v)}</td></tr>" for k, v in self.summary_pairs()]
        parts.append("</table>")
        for title, headers, rows in self._tables():
            parts.append(f"<h2>{e(title)} ({len(rows)})</h2>")
            if not rows:
                parts.append("<p>None.</p>")
                continue
            parts.append("<table><tr>" + "".join(f"<th>{e(h)}</th>" for h in headers) + "</tr>")
            parts += ["<tr>" + "".join(f"<td>{e(v)}</td>" for v in r) + "</tr>" for r in rows]
            parts.append("</table>")
        parts.append("</body></html>")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(parts), encoding="utf-8")


def _cell(v: Any) -> Any:
    if v is None or isinstance(v, (int, float, str)):
        return v
    return str(v)
