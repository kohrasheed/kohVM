"""Read the master sheet into rows keyed by canonical column names."""

from __future__ import annotations

import csv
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


NUMERIC_KEYS = ("no", "worst_qds", "n_critical", "n_high", "n_medium", "n_low", "cvss")


def _number(v: Any) -> Any:
    """CSV gives text; turn numeric cells back into numbers so group files hold numbers, not text."""
    if not isinstance(v, str):
        return v
    try:
        f = float(v)
    except ValueError:
        return v
    return int(f) if f.is_integer() and "." not in v else f


def _columns(headers: list[str], cfg: Config) -> dict[str, int]:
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
    return columns


def _build_row(n: int, raw: list[Any], width: int, columns: dict[str, int], numeric: tuple[int, ...] = (),
               dates: tuple[int, ...] = ()) -> Row | None:
    values = [clean(v) for v in raw[:width]] + [None] * max(0, width - len(raw))
    if all(v is None for v in values):
        return None
    for i in numeric:
        values[i] = _number(values[i])
    for i in dates:
        if values[i] is not None:
            values[i] = parse_date(values[i]) or values[i]
    values = [v.date() if isinstance(v, datetime) and v.time() == datetime.min.time() else v for v in values]
    fields = {key: values[i] for key, i in columns.items()}
    for key in DATE_KEYS:
        if key in fields and fields[key] is not None:
            parsed = parse_date(fields[key])
            if parsed is not None:
                fields[key] = parsed
    return Row(row_number=n, values=values, fields=fields)


def _headers(raw: list[Any]) -> list[str]:
    headers = [str(clean(h)) if clean(h) is not None else "" for h in raw]
    while headers and headers[-1] == "":  # trailing blank header cells are common in exports
        headers.pop()
    return headers


def read_csv(data: bytes, cfg: Config) -> Sheet:
    """CSV input: no row limit (Excel stops at 1,048,576 rows). UTF-8 (with or without BOM) or Windows-1252;
    comma, semicolon or tab separated."""
    for enc in ("utf-8-sig", "cp1252"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise HardStop(errors.UNREADABLE, "cannot decode CSV (expected UTF-8 or Windows-1252)")
    first = text[:65536].split("\n", 1)[0]
    delimiter = max(",;\t", key=first.count)
    csv.field_size_limit(10_000_000)
    try:
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
        header_row = next(reader, None)
        if header_row is None:
            raise HardStop(errors.EMPTY, "file is empty")
        headers = _headers(header_row)
        columns = _columns(headers, cfg)
        numeric = tuple(columns[k] for k in NUMERIC_KEYS if k in columns)
        dates = tuple(columns[k] for k in DATE_KEYS if k in columns)
        sheet = Sheet(headers=headers, columns=columns, sheet_name="CSV")
        width = len(headers)
        for n, raw in enumerate(reader, start=2):
            row = _build_row(n, raw, width, columns, numeric, dates)
            if row is not None:
                sheet.rows.append(row)
    except csv.Error as e:
        raise HardStop(errors.UNREADABLE, f"cannot read CSV: {e}") from e
    if not sheet.rows:
        raise HardStop(errors.EMPTY, "file has a header but no data rows")
    return sheet


def read_master(data: bytes, cfg: Config, name: str | None = None) -> Sheet:
    """Read the master sheet: .csv by file name, otherwise an .xlsx workbook."""
    if name and name.lower().endswith(".csv"):
        return read_csv(data, cfg)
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
        headers = _headers(list(header_row))
        columns = _columns(headers, cfg)
        sheet = Sheet(headers=headers, columns=columns, sheet_name=ws.title, extra_sheets=len(wb.worksheets) - 1)
        width = len(headers)
        for n, raw in enumerate(it, start=2):
            row = _build_row(n, list(raw), width, columns)
            if row is not None:
                sheet.rows.append(row)
        if not sheet.rows:
            raise HardStop(errors.EMPTY, "worksheet has a header but no data rows")
        return sheet
    finally:
        wb.close()
