"""Owner resolution.

Phase 1 implements tier 1 (exact) only: a row is resolved when it has a support
group, an owner and a valid owner email. Anything else is held with reasons.
Tiers 2 (rules/history) and 3 (LLM suggestion) plug in here in phase 6 and
only ever fill rows that tier 1 left held.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from vmtool.config import Config
from vmtool.core.text import parse_emails

if TYPE_CHECKING:
    from vmtool.core.findings import Finding

TIER_EXACT = "exact"

HELD_BLANK_GROUP = "blank support group"
HELD_BLANK_OWNER = "blank owner"
HELD_BLANK_MAIL = "blank owner mail"
HELD_INVALID_MAIL = "invalid owner mail"


def tier1_exact(f: "Finding") -> list[str]:
    """Return held reasons; empty list means resolved. Sets owner_emails on success."""
    reasons: list[str] = []
    if not f.group_key:
        reasons.append(HELD_BLANK_GROUP)
    if not f.owner:
        reasons.append(HELD_BLANK_OWNER)
    mail = f.f.get("owner_mail")
    if mail is None:
        reasons.append(HELD_BLANK_MAIL)
    else:
        valid, invalid = parse_emails(mail)
        if invalid or not valid:
            reasons.append(HELD_INVALID_MAIL)
        elif not reasons:
            f.owner_emails = valid
    return reasons


def resolve_owners(findings: list["Finding"], cfg: Config) -> None:
    for f in findings:
        reasons = tier1_exact(f)
        if reasons:
            f.held_reasons = reasons
            f.resolution_tier = None
            f.owner_emails = []
        else:
            f.resolution_tier = TIER_EXACT
