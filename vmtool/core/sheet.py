"""Read the master sheet into rows keyed by canonical column names."""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from openpyxl import load_workbook

from vmtool.config import Config
from vmtool.core import errors
from vmtool.core.errors import HardStop
from vmtool.core.text import clean

DATE_KEYS = ("first_found", "last_found")


@dataclass
class Row:
    row_number: int  # 1-based Excel row number
    values: list[Any]  # cleaned cell values in source column order (written back to group files)
    fields: dict[str, Any]  # canonical key -> cleaned value; dates parsed where possible


@dataclass
class Sheet:
    headers: list[str]  # trimmed header texts in source order, including unmapped extras
    columns: dict[str, int]  # canonical key -> column index (only columns present)
    rows: list[Row] = field(default_factory=list)
    sheet_name: str = ""
    extra_sheets: int = 0

    def has(self, key: str) -> bool:
        return key in self.columns


def parse_date(v: Any) -> date | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def read_master(data: bytes, cfg: Config) -> Sheet:
    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as e:  # noqa: BLE001 - any failure to parse means "unreadable"
        raise HardStop(errors.UNREADABLE, f"cannot open workbook: {e}") from e
    try:
        if not wb.worksheets:
            raise HardStop(errors.UNREADABLE, "workbook has no worksheets")
        ws = wb.worksheets[0]
        it = ws.iter_rows(values_only=True)
        header_row = next(it, None)
        if header_row is None:
            raise HardStop(errors.EMPTY, "worksheet is empty")
        headers = [str(clean(h)) if clean(h) is not None else "" for h in header_row]
        # Drop trailing blank header cells (common in exported sheets).
        while headers and headers[-1] == "":
            headers.pop()

        by_text: dict[str, list[int]] = {}
        for i, h in enumerate(headers):
            if h:
                by_text.setdefault(h, []).append(i)

        columns: dict[str, int] = {}
        for key, header in cfg.columns.mapping.items():
            idx = by_text.get(header)
            if not idx:
                continue
            if len(idx) > 1:
                raise HardStop(errors.MISSING_COLUMNS, f"column '{header}' appears {len(idx)} times")
            columns[key] = idx[0]

        missing = [cfg.columns.mapping[k] for k in cfg.columns.required if k not in columns]
        if missing:
            raise HardStop(errors.MISSING_COLUMNS, "required columns missing: " + ", ".join(missing))

        sheet = Sheet(headers=headers, columns=columns, sheet_name=ws.title, extra_sheets=len(wb.worksheets) - 1)
        width = len(headers)
        for n, raw in enumerate(it, start=2):
            values = [clean(v) for v in list(raw[:width]) + [None] * (width - len(raw))]
            if all(v is None for v in values):
                continue
            values = [v.date() if isinstance(v, datetime) and v.time() == datetime.min.time() else v for v in values]
            fields = {key: values[i] for key, i in columns.items()}
            for key in DATE_KEYS:
                if key in fields and fields[key] is not None:
                    parsed = parse_date(fields[key])
                    if parsed is not None:
                        fields[key] = parsed
            sheet.rows.append(Row(row_number=n, values=values, fields=fields))
        if not sheet.rows:
            raise HardStop(errors.EMPTY, "worksheet has a header but no data rows")
        return sheet
    finally:
        wb.close()
