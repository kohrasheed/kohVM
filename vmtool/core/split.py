"""Write per-group findings workbooks (and the held-rows workbook)."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any, Sequence

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from vmtool.config import Config
from vmtool.core.findings import Finding, to_int
from vmtool.core.text import norm_key

HEADER_FONT = Font(bold=True, color="FFFFFF")
HEADER_FILL = PatternFill("solid", fgColor="1F3864")


def sort_findings(findings: Sequence[Finding], cfg: Config) -> list[Finding]:
    order = {norm_key(s): i for i, s in enumerate(cfg.data.severities)}

    def key(f: Finding) -> tuple:
        qds = to_int(f.f.get("worst_qds"))
        return (order.get(norm_key(f.f.get("severity")), len(order)), -(qds if qds is not None else -1), f.row_number)

    return sorted(findings, key=key)


def write_table(path: Path, headers: list[str], rows: list[list[Any]], sheet_title: str = "Findings") -> None:
    """Header row styled, auto-filter, frozen header, sensible widths, ISO dates."""
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_title[:31]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = HEADER_FONT
        cell.fill = HEADER_FILL
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    widths = [len(str(h)) for h in headers]
    for r in rows:
        ws.append(r)
        for i, v in enumerate(r):
            widths[i] = max(widths[i], len(_display(v)))
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            if isinstance(cell.value, (date, datetime)):
                cell.number_format = "yyyy-mm-dd"
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = min(max(w + 2, 8), 50)
    ws.freeze_panes = "A2"
    if headers:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(len(rows) + 1, 1)}"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    wb.save(tmp)
    tmp.replace(path)  # atomic-ish: no half-written file left under the final name


def _display(v: Any) -> str:
    if isinstance(v, (date, datetime)):
        return "yyyy-mm-dd"
    return "" if v is None else str(v)


def write_group_file(path: Path, headers: list[str], findings: Sequence[Finding], cfg: Config) -> None:
    write_table(path, headers, [list(f.row.values) for f in sort_findings(findings, cfg)])


def write_held_file(path: Path, headers: list[str], held: Sequence[Finding]) -> None:
    rows = [[f.row_number, "; ".join(f.held_reasons), *f.row.values] for f in held]
    write_table(path, ["Source row", "Held reason", *headers], rows, sheet_title="Held rows")
