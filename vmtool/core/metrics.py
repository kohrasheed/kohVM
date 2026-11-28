"""Dashboard numbers, computed from stored findings. Pure functions over DB rows.

"Open" = status in data.email_statuses. Severity, exposure, environment, ticket and age
figures are over open findings; the status breakdown is over all findings.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Iterable

from vmtool.config import Config
from vmtool.core.findings import to_int
from vmtool.core.text import norm_key
from vmtool.store.models import Finding

N_KEYS = [("n_critical", "Critical"), ("n_high", "High"), ("n_medium", "Medium"), ("n_low", "Low")]


@dataclass
class Metrics:
    total: int = 0
    open: int = 0
    held: int = 0
    by_severity: dict[str, int] = field(default_factory=dict)
    n_totals: dict[str, int] = field(default_factory=dict)
    by_status: dict[str, int] = field(default_factory=dict)
    exposure: dict[str, int] = field(default_factory=dict)
    by_environment: dict[str, int] = field(default_factory=dict)
    no_ticket: int = 0
    ticket_states: dict[str, int] = field(default_factory=dict)
    oldest_days: int | None = None
    avg_days: float | None = None
    overdue: int = 0
    overdue_by_severity: dict[str, int] = field(default_factory=dict)
    by_tier: dict[str, int] = field(default_factory=dict)
    inferred: int = 0


def is_open(f: Finding, cfg: Config) -> bool:
    return norm_key(f.status) in {norm_key(s) for s in cfg.data.email_statuses}


def is_overdue(f: Finding, cfg: Config, as_of: date) -> bool:
    sla = {norm_key(k): v for k, v in cfg.sla.days.items()}.get(norm_key(f.severity))
    return bool(f.first_found and sla is not None and f.first_found + timedelta(days=sla) < as_of)


def _ordered(counter: Counter, order: list[str]) -> dict[str, int]:
    keys = sorted(counter, key=lambda k: (order.index(k) if k in order else len(order), k))
    return {k: counter[k] for k in keys}


def compute(findings: Iterable[Finding], cfg: Config, as_of: date) -> Metrics:
    rows = list(findings)
    opened = [f for f in rows if is_open(f, cfg)]
    m = Metrics(total=len(rows), open=len(opened), held=sum(1 for f in rows if f.held_reason))

    sev = Counter((f.severity or "(blank)") for f in opened)
    m.by_severity = {s: sev.get(s, 0) for s in cfg.data.severities} | {k: v for k, v in sev.items()
                                                                        if k not in cfg.data.severities}
    for key, label in N_KEYS:
        m.n_totals[label] = sum(to_int((f.data or {}).get(key)) or 0 for f in opened)
    m.by_status = _ordered(Counter((f.status or "(blank)") for f in rows), cfg.data.statuses)
    exp = Counter()
    for f in opened:
        k = norm_key(f.exposure)
        exp["External" if k.startswith("external") else "Internal" if k.startswith("internal") else "Unknown"] += 1
    m.exposure = _ordered(exp, ["External", "Internal", "Unknown"])
    m.by_environment = dict(Counter((f.environment or "(blank)") for f in opened).most_common())
    m.no_ticket = sum(1 for f in opened if not f.ticket_ref)
    m.ticket_states = dict(Counter((f.ticket_state or "(none)") for f in opened).most_common())

    ages = [(as_of - f.first_found).days for f in opened if f.first_found]
    if ages:
        m.oldest_days, m.avg_days = max(ages), round(sum(ages) / len(ages), 1)
    od = [f for f in opened if is_overdue(f, cfg, as_of)]
    m.overdue = len(od)
    odc = Counter(f.severity for f in od)
    m.overdue_by_severity = {s: odc.get(s, 0) for s in cfg.data.severities}

    m.by_tier = dict(Counter((f.resolution_tier or "held") for f in rows))
    m.inferred = sum(v for k, v in m.by_tier.items() if k not in ("exact", "held"))
    return m


@dataclass
class Diff:
    previous_cycle: str | None
    new: int = 0
    carried_over: int = 0
    fixed: int = 0


def diff(prev: list[Finding] | None, cur: list[Finding], cfg: Config, prev_id: str | None) -> Diff:
    """Same definition as the run report: fixed = open last cycle and now absent or Resolved."""
    cur_open = {f.identity_key for f in cur if is_open(f, cfg)}
    if prev is None:
        return Diff(None, new=len(cur_open))
    prev_open = {f.identity_key for f in prev if is_open(f, cfg)}
    cur_status: dict[str, set[str]] = {}
    for f in cur:
        cur_status.setdefault(f.identity_key, set()).add(norm_key(f.status))
    fixed = {i for i in prev_open - cur_open if i not in cur_status or "resolved" in cur_status[i]}
    return Diff(prev_id, new=len(cur_open - prev_open), carried_over=len(cur_open & prev_open), fixed=len(fixed))
