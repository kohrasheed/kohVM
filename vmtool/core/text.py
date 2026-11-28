"""Small text helpers: normalization, slugs, group codes, email parsing."""

from __future__ import annotations

import re
import unicodedata
from typing import Any

_WINDOWS_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}

# Pragmatic address check: local@domain.tld, no spaces. Not a full RFC 5322 parser.
EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+"
    r"@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\.[A-Za-z]{2,}$"
)


def clean(v: Any) -> Any:
    """Strip strings; empty strings become None. Other values pass through."""
    if isinstance(v, str):
        v = v.strip()
        return v or None
    return v


def squash(s: str) -> str:
    """Collapse internal whitespace."""
    return " ".join(s.split())


def norm_key(v: Any) -> str:
    """Case- and whitespace-insensitive comparison key."""
    if v is None:
        return ""
    return squash(str(v)).casefold()


def _ascii(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()


def slugify(name: str, max_len: int = 60) -> str:
    """Filesystem-safe on Windows and Linux: [a-z0-9-], no reserved device names."""
    s = re.sub(r"[^A-Za-z0-9]+", "-", _ascii(name)).strip("-").lower()
    s = s[:max_len].strip("-") or "group"
    if s in _WINDOWS_RESERVED:
        s = f"{s}-group"
    return s


def make_code(name: str) -> str:
    """Short group code: first 3 letters of the first word + initials of the rest (max 6)."""
    words = re.findall(r"[A-Za-z0-9]+", _ascii(name))
    if not words:
        return "GRP"
    code = words[0][:3] + "".join(w[0] for w in words[1:])
    return code.upper()[:6]


def parse_emails(value: Any) -> tuple[list[str], list[str]]:
    """Split on ; or , and return (valid, invalid). Lower-cased, de-duplicated, order kept."""
    if value is None:
        return [], []
    valid: list[str] = []
    invalid: list[str] = []
    for part in re.split(r"[;,]", str(value)):
        part = part.strip().strip("<>").strip()
        if not part:
            continue
        if EMAIL_RE.match(part):
            low = part.lower()
            if low not in valid:
                valid.append(low)
        else:
            invalid.append(part)
    return valid, invalid
