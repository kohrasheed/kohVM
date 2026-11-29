"""Support-group dashboards: one Excel workbook per group, written into a folder the groups can open
(typically a SharePoint library synced by OneDrive, or a network share).

  <portal folder>/<Group name>/<Group name> - Dashboard.xlsx

Isolation: every number and row in a group's workbook comes from a query filtered to that group.
A group sees exactly what it is e-mailed: open, routed findings. Held rows (waiting for an owner),
owner guesses and other groups are never included. Who may open each folder is set on
SharePoint / the share (once); `portal_access.csv` (written OUTSIDE the portal folder) lists each
group's folder and owner addresses to help whoever sets those permissions.

Files keep the same name every week, so links and permissions stay valid. A group that had a folder
but has nothing this week gets an updated (empty) dashboard, so stale numbers are never shown.
"""

from __future__ import annotations

import csv
import logging
import os
import re
import shutil
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.chart import BarChart, LineChart, Reference
from openpyxl.chart.label import DataLabelList
from openpyxl.chart.series import DataPoint
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from vmtool.config import Config
from vmtool.core import stats
from vmtool.core.metrics import Metrics, is_overdue
from vmtool.core.text import norm_key
from vmtool.core.tracking import group_states
from vmtool.store import repo
from vmtool.store.db import make_session_factory
from vmtool.store.models import Cycle, Suggestion, SupportGroup
from vmtool.store.models import Finding as F

log = logging.getLogger(__name__)

SEV_COLORS = {"critical": "B3261E", "high": "B85000", "medium": "B38500", "low": "4C6A91"}
NAVY, INK, MUTED, LINE, TILE = "1F3864", "17202B", "4F5B6B", "D3DAE3", "F3F5F8"
FINDING_COLUMNS = [  # header, source (column attribute or data key), width
    ("Overdue", None, 10), ("Severity", "severity", 10), ("Worst QDS", "worst_qds", 10), ("Asset", "asset", 20),
    ("Asset type", "data:asset_type", 18), ("Environment", "environment", 13), ("Exposure", "exposure", 11),
    ("Software", "software", 34), ("Installed", "data:installed_version", 16), ("Fixed version", "data:fixed_version", 16),
    ("Fix", "data:fix", 44), ("CVE / QID", "data:vuln_ids", 28), ("Status", "status", 12),
    ("Reported by", "data:reported_by", 18), ("First found", "first_found", 12), ("Ticket", "ticket_ref", 13),
    ("Ticket state", "ticket_state", 14), ("Owner", "owner", 20),
]


def folder_name(group: str) -> str:
    """Safe for Windows, network shares and SharePoint, and stable for a given group name."""
    s = re.sub(r'[\\/:*?"<>|#%{}~&\x00-\x1f]+', " ", group)
    s = " ".join(s.split()).strip(" .")[:100]
    return s or "group"


def _clean(v: Any) -> Any:
    """Control characters (possible in CSV input) would make the workbook unwritable."""
    return ILLEGAL_CHARACTERS_RE.sub(" ", v) if isinstance(v, str) else v


def _as_text(c: Any) -> None:
    """Sheet text is data: a value starting with "=" must never run as a formula in a reader's Excel."""
    if c.data_type == "f":
        c.data_type = "s"


def portal_dir(cfg: Config) -> Path:
    return cfg.portal.folder or cfg.data_root / "portal"


def dashboard_path(cfg: Config, group: str) -> Path:
    name = folder_name(group)
    return portal_dir(cfg) / name / f"{name} - Dashboard.xlsx"


@dataclass
class PortalResult:
    written: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)

    def summary(self) -> str:
        s = f"{len(self.written)} group dashboard(s) updated"
        return s + (f", {len(self.failed)} failed" if self.failed else "")


def write_dashboards(s: Session, cfg: Config, cycle_id: str, group_keys: list[str] | None = None) -> PortalResult:
    """Write (or refresh) dashboards for a completed run. `group_keys` limits it to some groups."""
    res = PortalResult()
    cyc = s.get(Cycle, cycle_id)
    if cyc is None or cyc.status not in ("completed", "closed"):
        return res
    numbers = stats.metrics_all(s, cfg, cycle_id, cyc.created_at.date(), only=(F.emailable.is_(True),))
    groups = {g.key: g for g in s.scalars(select(SupportGroup))}
    in_cycle = [k for k in numbers if k != stats.ALL and k in groups]
    if group_keys is None:  # all groups in this run, plus earlier ones that still have a dashboard
        stale = [k for k, g in groups.items() if k not in in_cycle and dashboard_path(cfg, g.name).exists()]
        keys = in_cycle + stale
    else:
        keys = [k for k in group_keys if k in groups]
    states = {st.group_key: st for st in group_states(s, cfg, cycle_id)}
    trend = _trend(s, cyc)
    changes = _week_changes(s, cfg, cyc)
    owners_by_key: dict[str, list[str]] = {}
    for key in keys:
        g = groups[key]
        try:
            m = numbers.get(key) or Metrics(by_severity={x: 0 for x in cfg.data.severities})
            owners_by_key[key] = _write_one(s, cfg, cyc, g, m, changes.get(key, {}), states.get(key), trend)
            res.written.append(g.name)
        except PermissionError as e:  # e.g. someone has the file open, or OneDrive is holding it
            res.failed[g.name] = f"file is in use: {e.filename or e}"
        except Exception as e:  # noqa: BLE001 - one group must not stop the others
            log.exception("dashboard for %s failed", g.name)
            res.failed[g.name] = f"{type(e).__name__}: {e}"
    if group_keys is None:
        _write_access_list(cfg, [(groups[k].name, owners_by_key.get(k, [])) for k in keys if k in owners_by_key])
    repo.add_event(s, cycle_id, "portal_updated", level="warn" if res.failed else "info",
                   written=len(res.written), failed=res.failed)
    s.commit()
    return res


def refresh(s: Session, cfg: Config, cycle_id: str, group_keys: list[str] | None = None) -> PortalResult | None:
    """Automatic update after something changed. Does nothing when the feature is off or the run is no
    longer the current one (an old run must never overwrite newer numbers), and never raises: a
    dashboard problem must not fail a run, a reply scan or an approval."""
    if not cfg.portal.enabled:
        return None
    try:
        cyc = s.get(Cycle, cycle_id)
        if cyc is None or cyc.status != "completed":
            return None
        res = write_dashboards(s, cfg, cycle_id, group_keys)
        for name, why in res.failed.items():
            log.warning("dashboard for %s not updated: %s", name, why)
        return res
    except Exception as e:  # noqa: BLE001
        s.rollback()
        log.exception("could not update the group dashboards for %s", cycle_id)
        repo.add_event(s, cycle_id, "portal_failed", level="error", error=f"{type(e).__name__}: {e}")
        s.commit()
        return None


def refresh_for_suggestion(cfg: Config, suggestion_id: int) -> PortalResult | None:
    """After an owner was approved or corrected: update that group's dashboard (own database session,
    so the web page can do it after answering)."""
    if not cfg.portal.enabled:
        return None
    with make_session_factory(cfg)() as s:
        sg = s.get(Suggestion, suggestion_id)
        if sg is None or sg.kind != "owner" or sg.status not in ("approved", "corrected") or not sg.finding_id:
            return None
        f = s.get(F, sg.finding_id)
        if f is None or not f.group_key:
            return None
        return refresh(s, cfg, sg.cycle_id, [f.group_key])


def _write_access_list(cfg: Config, rows: list[tuple[str, list[str]]]) -> None:
    path = cfg.data_root / "portal_access.csv"  # deliberately not inside the shared folder
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["Support group", "Folder (give access to this group only)", "Owner e-mail addresses"])
        for name, owners in sorted(rows):
            w.writerow([name, str(dashboard_path(cfg, name).parent), "; ".join(owners)])


def _week_changes(s: Session, cfg: Config, cyc: Cycle) -> dict[str, Counter]:
    """New and fixed since the previous run, per group, counting only that group's routed findings."""

    def routed(cycle_id: str):
        return s.execute(select(F.identity_key, F.group_key).where(F.cycle_id == cycle_id, F.emailable.is_(True)))

    prev_id = stats.previous_cycle_id(s, cyc)
    cur_open, cur_status = stats._open_ids(s, cfg, cyc.id)
    prev_open = stats._open_ids(s, cfg, prev_id)[0] if prev_id else {}
    out: dict[str, Counter] = {}
    for ident, gk in routed(cyc.id):
        if ident not in prev_open:
            out.setdefault(gk, Counter())["new"] += 1
    if prev_id:
        for ident, gk in routed(prev_id):
            if ident not in cur_open and (ident not in cur_status or "resolved" in cur_status[ident]):
                out.setdefault(gk, Counter())["fixed"] += 1
    return out


def _trend(s: Session, upto: Cycle, n: int = 12) -> list[tuple[str, dict[str, int]]]:
    q = (select(Cycle).where(Cycle.status.in_(("completed", "closed")), Cycle.created_at <= upto.created_at)
         .order_by(Cycle.created_at.desc(), Cycle.id.desc()).limit(n))
    cycles = list(reversed(list(s.scalars(q))))
    counts = {(c, g): n_ for c, g, n_ in s.execute(
        select(F.cycle_id, F.group_key, func.count())
        .where(F.cycle_id.in_([c.id for c in cycles]), F.emailable.is_(True)).group_by(F.cycle_id, F.group_key))}
    groups = {g for _, g in counts}
    return [(c.created_at.strftime("%d %b"), {g: counts.get((c.id, g), 0) for g in groups}) for c in cycles]


def _status_text(cfg: Config, st: Any, open_count: int) -> tuple[str, str]:
    if not open_count:
        return "No open findings this week.", "0B6E67"
    if st is None or st.state == "not mailed":
        return "Not e-mailed yet.", MUTED
    if st.state == "draft only":
        return "Prepared but not sent yet (test mode).", "8A5300"
    if st.replied_at:
        return f"Replied {st.replied_at:%d %b}. Thank you.", "0B6E67"
    text = f"Sent {st.sent_at:%d %b}, waiting for your reply." if st.sent_at else "Waiting for your reply."
    if st.reminders_sent:
        text += f" {st.reminders_sent} reminder(s) sent."
    if st.next_reminder_due:
        text += f" Next reminder {st.next_reminder_due:%d %b}."
    if st.state.startswith("no reply"):
        return text + " No more reminders: please reply.", "B3261E"
    return text, "8A5300"


def _write_one(s: Session, cfg: Config, cyc: Cycle, g: SupportGroup, m: Metrics, diff: dict, st: Any,
               trend: list[tuple[str, dict]]) -> list[str]:
    as_of = cyc.created_at.date()
    mine = [F.cycle_id == cyc.id, F.group_key == g.key]
    op = F.emailable.is_(True)  # open and routed: what this group is e-mailed
    owners = sorted({o for o in s.scalars(select(F.owner).where(*mine, op, F.owner.is_not(None)).distinct())})
    emails = sorted({a for v in s.scalars(select(F.owner_emails).where(*mine, op, F.owner_emails.is_not(None)).distinct())
                     for a in v.split("; ") if a})

    wb = Workbook()
    ws = wb.active
    ws.title = "Dashboard"
    data = wb.create_sheet("Chart data")
    ws.sheet_view.showGridLines = False
    for col, width in enumerate([2] + [15] * 12, start=1):
        ws.column_dimensions[get_column_letter(col)].width = width

    def cell(ref: str, value: Any, size=11, bold=False, color=INK, fill=None, align="left", wrap=False):
        c = ws[ref]
        c.value = _clean(value)
        _as_text(c)
        c.font = Font(name="Segoe UI", size=size, bold=bold, color=color)
        c.alignment = Alignment(horizontal=align, vertical="center", wrap_text=wrap)
        if fill:
            c.fill = PatternFill("solid", fgColor=fill)
        return c

    ws.row_dimensions[1].height = 34
    for col in range(2, 14):
        ws.cell(1, col).fill = PatternFill("solid", fgColor=NAVY)
        ws.cell(2, col).fill = PatternFill("solid", fgColor=NAVY)
    cell("B1", f"{g.name}: vulnerability dashboard", 18, True, "FFFFFF", NAVY)
    who = ", ".join(owners[:6]) + (f" +{len(owners) - 6} more" if len(owners) > 6 else "")
    cell("B2", f"Data as of {as_of:%d %b %Y}  ·  Owners: {who or '-'}  ·  Your findings only", 10, False, "D9E2F3", NAVY)

    tiles = [("Open findings", m.open, NAVY), ("Critical open", m.by_severity.get("Critical", 0), SEV_COLORS["critical"]),
             ("Overdue (past deadline)", m.overdue, SEV_COLORS["critical"]), ("Without ticket", m.no_ticket, "8A5300"),
             ("New since last week", diff.get("new", 0), "8A5300"), ("Fixed since last week", diff.get("fixed", 0), "0B6E67")]
    ws.row_dimensions[4].height, ws.row_dimensions[5].height = 30, 36
    for i, (label, value, color) in enumerate(tiles):
        col = 2 + i * 2
        a, b = get_column_letter(col), get_column_letter(col + 1)
        ws.merge_cells(f"{a}4:{b}4")
        ws.merge_cells(f"{a}5:{b}5")
        cell(f"{a}4", label, 9, True, MUTED, TILE, "center", True)
        cell(f"{a}5", value, 22, True, color, TILE, "center").number_format = "#,##0"
        for cc in (col, col + 1):
            ws.cell(4, cc).border = Border(top=Side("medium", color))
            ws.cell(5, cc).border = Border(bottom=Side("thin", LINE))
    status, color = _status_text(cfg, st, m.open)
    cell("B7", "This week's e-mail:", 10, True, MUTED)
    cell("D7", status, 10, False, color)

    # chart data (hidden sheet) and charts
    next_row = [1]

    def table(header: list[str], items: list[tuple]) -> tuple[int, int]:
        top = next_row[0]
        for j, h in enumerate(header):
            data.cell(top, 1 + j, h).font = Font(bold=True)
        for i, item in enumerate(items):
            for j, v in enumerate(item):
                _as_text(data.cell(top + 1 + i, 1 + j, _clean(v)))
        next_row[0] = top + len(items) + 2
        return top, top + max(len(items), 1)

    def bar(anchor: str, title: str, rows: tuple[int, int], n_series=1, colors=(NAVY,), horizontal=False, stacked=False):
        ch = BarChart()
        ch.title, ch.width, ch.height = title, 12.6, 6.4
        ch.type = "bar" if horizontal else "col"
        if stacked:
            ch.grouping, ch.overlap = "stacked", 100
        ch.add_data(Reference(data, min_col=2, max_col=1 + n_series, min_row=rows[0], max_row=rows[1]), titles_from_data=True)
        ch.set_categories(Reference(data, min_col=1, min_row=rows[0] + 1, max_row=rows[1]))
        ch.y_axis.majorGridlines = None
        ch.x_axis.delete = ch.y_axis.delete = False
        if horizontal:
            ch.x_axis.scaling.orientation = "maxMin"
        if n_series == 1:
            ch.legend = None
            serie = ch.series[0]
            serie.graphicalProperties.solidFill = colors[0]
            if len(colors) > 1:
                for idx, c in enumerate(colors):
                    pt = DataPoint(idx=idx)
                    pt.graphicalProperties.solidFill = c
                    serie.dPt.append(pt)
            serie.dLbls = DataLabelList(showVal=True, showSerName=False, showCatName=False, showLegendKey=False,
                                        showPercent=False)
        else:
            for serie, c in zip(ch.series, colors):
                serie.graphicalProperties.solidFill = c
        ws.add_chart(ch, anchor)

    sevs = cfg.data.severities
    sev_colors = [SEV_COLORS.get(norm_key(x), NAVY) for x in sevs]
    bar("B9", "Open findings by severity", table(["Severity", "Open"], [(x, m.by_severity.get(x, 0)) for x in sevs]),
        colors=sev_colors)
    bar("H9", "Against deadline", table(["Severity", "Overdue", "Within deadline"],
        [(x, m.overdue_by_severity.get(x, 0), m.by_severity.get(x, 0) - m.overdue_by_severity.get(x, 0)) for x in sevs]),
        n_series=2, colors=[SEV_COLORS["critical"], "A3ADBA"], stacked=True)
    env = list(m.by_environment.items())[:8] or [("-", 0)]
    bar("B23", "Open findings by environment", table(["Environment", "Open"], env))
    software = s.execute(select(F.software, func.count()).where(*mine, op).group_by(F.software)
                         .order_by(func.count().desc()).limit(8)).all() or [("-", 0)]
    bar("H23", "Software with most open findings", table(["Software", "Open"], [tuple(r) for r in software]),
        horizontal=True)
    if len(trend) >= 2:
        points = [(label, by_group.get(g.key, 0)) for label, by_group in trend]
        line_title = "Open findings per weekly run"
    else:  # first run: show when today's open findings were first seen
        by_day = dict(s.execute(select(F.first_found, func.count()).where(*mine, op, F.first_found.is_not(None))
                                .group_by(F.first_found)).all())
        weeks = [as_of - timedelta(days=7 * k) for k in range(11, -1, -1)]
        points = [(w.strftime("%d %b"), sum(n for d, n in by_day.items() if w - timedelta(days=7) < d <= w))
                  for w in weeks]
        line_title = "Open findings first found each week (12 weeks)"
    rows = table(["Week", "Findings"], points)
    line = LineChart()
    line.title, line.width, line.height = line_title, 25.6, 6
    line.add_data(Reference(data, min_col=2, min_row=rows[0], max_row=rows[1]), titles_from_data=True)
    line.set_categories(Reference(data, min_col=1, min_row=rows[0] + 1, max_row=rows[1]))
    line.series[0].graphicalProperties.line.solidFill = NAVY
    line.series[0].graphicalProperties.line.width = 28000
    line.legend = None
    line.x_axis.delete = line.y_axis.delete = False
    ws.add_chart(line, "B37")

    # findings sheet: overdue first, then severity and score
    rank = case(*[(func.lower(func.trim(F.severity)) == norm_key(x), i) for i, x in enumerate(sevs)], else_=99)
    late_first = case((stats._overdue(cfg, as_of), 0), else_=1)
    limit = cfg.portal.max_findings
    findings = s.scalars(select(F).where(*mine, op).order_by(late_first, rank, F.worst_qds.desc(), F.asset)
                         .limit(limit).execution_options(yield_per=2000))
    fs = wb.create_sheet("Findings", 1)
    fs.append([h for h, _, _ in FINDING_COLUMNS])
    for c in fs[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor=NAVY)
    priority: list[tuple] = []
    n_rows = 1
    for f in findings:
        late = is_overdue(f, cfg, as_of)
        extra = f.data or {}
        values = ["overdue" if late else ""]
        for _, src, _ in FINDING_COLUMNS[1:]:
            values.append(extra.get(src[5:]) if src.startswith("data:") else getattr(f, src))
        fs.append([_clean(v) for v in values])
        n_rows += 1
        for j, v in enumerate(values, start=1):
            if isinstance(v, str) and v.startswith("="):
                _as_text(fs.cell(n_rows, j))
        if late and len(priority) < 15:
            priority.append((f.severity, f.asset, f.software, extra.get("fixed_version"), f.exposure,
                             (as_of - f.first_found).days if f.first_found else None, f.ticket_ref or "none"))
    last = get_column_letter(len(FINDING_COLUMNS))
    if n_rows > 1:  # one rule for the whole range: far smaller and faster than filling every cell
        fs.conditional_formatting.add(f"A2:{last}{n_rows}", FormulaRule(
            formula=['$A2="overdue"'], fill=PatternFill("solid", fgColor="FBE5E3", bgColor="FBE5E3")))
    for i, (_, _, width) in enumerate(FINDING_COLUMNS, start=1):
        fs.column_dimensions[get_column_letter(i)].width = width
    date_col = get_column_letter([h for h, _, _ in FINDING_COLUMNS].index("First found") + 1)
    for c in fs[date_col][1:]:
        c.number_format = "yyyy-mm-dd"
    fs.freeze_panes = "E2"
    fs.auto_filter.ref = f"A1:{last}{n_rows}"

    top = 50
    cell(f"B{top}", "Fix first: overdue, most severe", 13, True, NAVY)
    spans = [("Severity", "B", "B"), ("Asset", "C", "D"), ("Software", "E", "G"), ("Fixed version", "H", "I"),
             ("Exposure", "J", "J"), ("Age (days)", "K", "K"), ("Ticket", "L", "M")]
    for name, a, b in spans:
        if a != b:
            ws.merge_cells(f"{a}{top + 1}:{b}{top + 1}")
        cell(f"{a}{top + 1}", name, 9, True, "FFFFFF", NAVY)
    for i, values in enumerate(priority):
        row = top + 2 + i
        for (name, a, b), v in zip(spans, values):
            if a != b:
                ws.merge_cells(f"{a}{row}:{b}{row}")
            color = SEV_COLORS.get(norm_key(v), INK) if name == "Severity" else INK
            cell(f"{a}{row}", v, 10, name == "Severity", color).border = Border(bottom=Side("thin", LINE))
    if not priority:
        cell(f"B{top + 2}", "Nothing overdue. Well done.", 10, False, "0B6E67")
    if m.open > limit:
        cell("B8", f"The Findings sheet lists the {limit:,} most urgent of {m.open:,} open findings; "
                   "the full list is in the file attached to this week's e-mail.", 9, False, "8A5300")

    data.sheet_state = "hidden"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    _save_into_portal(cfg, wb, dashboard_path(cfg, g.name))
    return emails


def _save_into_portal(cfg: Config, wb: Workbook, target: Path) -> None:
    """Build outside the synced folder, then move into place, so OneDrive never syncs a half-written file."""
    tmp_dir = cfg.data_root / "portal_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp = tmp_dir / f"{uuid.uuid4().hex}.xlsx"
    try:
        wb.save(tmp)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(tmp, target)
        except OSError as e:
            if isinstance(e, PermissionError):
                raise
            shutil.move(str(tmp), str(target))  # different drive (e.g. a network share)
    finally:
        if tmp.exists():
            tmp.unlink()
