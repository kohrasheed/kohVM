"""Dashboard numbers computed in the database (GROUP BY / SUM), not by loading every row.

Same definitions as `core.metrics.compute` (a test checks they agree), but fast at 200k+ rows:
the database adds up a few columns instead of Python building 200k objects per page view.
Week-over-week changes and the trend are stored once per run as snapshots (`snapshot`).
"""

from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
from typing import Any

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session

from vmtool.config import Config
from vmtool.core.metrics import N_KEYS, Diff, Metrics
from vmtool.core.text import norm_key
from vmtool.store.models import Cycle
from vmtool.store.models import Finding as F

N_COLS = {"Critical": F.n_critical, "High": F.n_high, "Medium": F.n_medium, "Low": F.n_low}


def _open(cfg: Config):
    return func.lower(func.trim(F.status)).in_([norm_key(s) for s in cfg.data.email_statuses])


def _overdue(cfg: Config, as_of: date):
    """True for an open finding past its fix deadline: first_found + SLA days < as_of."""
    parts = []
    for sev, days in cfg.sla.days.items():
        parts.append(and_(func.lower(func.trim(F.severity)) == norm_key(sev),
                          F.first_found < as_of - timedelta(days=days)))
    return or_(*parts) if parts else False


def _where(cycle_id: str, group_key: str | None):
    cond = [F.cycle_id == cycle_id]
    if group_key is not None:
        cond.append(F.group_key == group_key)
    return cond


def _ordered(counter: Counter, order: list[str]) -> dict[str, int]:
    keys = sorted(counter, key=lambda k: (order.index(k) if k in order else len(order), k))
    return {k: counter[k] for k in keys}


ALL = "__all__"


class _Acc:
    """Raw counts for one scope (a group, or everything) before they become a Metrics."""

    def __init__(self) -> None:
        self.total = self.open = self.held = self.no_ticket = 0
        self.sev, self.n, self.status, self.exp = Counter(), Counter(), Counter(), Counter()
        self.env, self.ts, self.ages, self.od, self.tier = Counter(), Counter(), Counter(), Counter(), Counter()


def metrics_all(s: Session, cfg: Config, cycle_id: str, as_of: date, only: tuple = ()) -> dict[str, Metrics]:
    """Totals for the whole run ("__all__") and every group, in about ten GROUP BY queries.
    `only` adds conditions (the group dashboards count only rows that are routed to a group)."""
    w = [F.cycle_id == cycle_id, *only]
    op = _open(cfg)
    gk = F.group_key
    accs: dict[str, _Acc] = {ALL: _Acc()}

    def feed(key: str | None, fn) -> None:
        fn(accs[ALL])
        if key:
            fn(accs.setdefault(key, _Acc()))

    for key, total, open_, held, no_ticket in s.execute(select(
            gk, func.count(), func.coalesce(func.sum(case((op, 1), else_=0)), 0),
            func.coalesce(func.sum(case((F.held_reason.is_not(None), 1), else_=0)), 0),
            func.coalesce(func.sum(case((and_(op, or_(F.ticket_ref.is_(None), F.ticket_ref == "")), 1), else_=0)), 0)
    ).where(*w).group_by(gk)):
        def f(a, total=total, open_=open_, held=held, no_ticket=no_ticket):
            a.total += total; a.open += int(open_); a.held += int(held); a.no_ticket += int(no_ticket)  # noqa: E702
        feed(key, f)
    for key, sev, n in s.execute(select(gk, F.severity, func.count()).where(*w, op).group_by(gk, F.severity)):
        feed(key, lambda a, sev=sev, n=n: a.sev.update({sev or "(blank)": n}))
    for key, *sums in s.execute(select(gk, *[func.coalesce(func.sum(c), 0) for c in N_COLS.values()])
                                .where(*w, op).group_by(gk)):
        feed(key, lambda a, sums=sums: a.n.update({label: int(v) for (_, label), v in zip(N_KEYS, sums)}))
    for key, st, n in s.execute(select(gk, F.status, func.count()).where(*w).group_by(gk, F.status)):
        feed(key, lambda a, st=st, n=n: a.status.update({st or "(blank)": n}))
    for key, raw, n in s.execute(select(gk, F.exposure, func.count()).where(*w, op).group_by(gk, F.exposure)):
        k = norm_key(raw)
        label = "External" if k.startswith("external") else "Internal" if k.startswith("internal") else "Unknown"
        feed(key, lambda a, label=label, n=n: a.exp.update({label: n}))
    for key, e, n in s.execute(select(gk, F.environment, func.count()).where(*w, op).group_by(gk, F.environment)):
        feed(key, lambda a, e=e, n=n: a.env.update({e or "(blank)": n}))
    for key, t, n in s.execute(select(gk, F.ticket_state, func.count()).where(*w, op).group_by(gk, F.ticket_state)):
        feed(key, lambda a, t=t, n=n: a.ts.update({t or "(none)": n}))
    for key, d, n in s.execute(select(gk, F.first_found, func.count()).where(*w, op, F.first_found.is_not(None))
                               .group_by(gk, F.first_found)):
        feed(key, lambda a, d=d, n=n: a.ages.update({d: n}))
    for key, sev, n in s.execute(select(gk, F.severity, func.count()).where(*w, op, _overdue(cfg, as_of))
                                 .group_by(gk, F.severity)):
        feed(key, lambda a, sev=sev, n=n: a.od.update({sev or "(blank)": n}))
    for key, t, n in s.execute(select(gk, F.resolution_tier, func.count()).where(*w).group_by(gk, F.resolution_tier)):
        feed(key, lambda a, t=t, n=n: a.tier.update({t or "held": n}))
    return {k: _finish(a, cfg, as_of) for k, a in accs.items()}


def _finish(a: _Acc, cfg: Config, as_of: date) -> Metrics:
    m = Metrics(total=a.total, open=a.open, held=a.held, no_ticket=a.no_ticket)
    sevs = cfg.data.severities
    m.by_severity = {x: a.sev.get(x, 0) for x in sevs} | {k: v for k, v in a.sev.items() if k not in sevs}
    m.n_totals = {label: a.n.get(label, 0) for _, label in N_KEYS}
    m.by_status = _ordered(a.status, cfg.data.statuses)
    m.exposure = _ordered(a.exp, ["External", "Internal", "Unknown"])
    m.by_environment = dict(a.env.most_common())
    m.ticket_states = dict(a.ts.most_common())
    if a.ages:
        total = sum(a.ages.values())
        m.oldest_days = max((as_of - d).days for d in a.ages)
        m.avg_days = round(sum((as_of - d).days * n for d, n in a.ages.items()) / total, 1)
    m.overdue = sum(a.od.values())
    m.overdue_by_severity = {x: a.od.get(x, 0) for x in sevs}
    m.by_tier = dict(a.tier)
    m.inferred = sum(v for k, v in m.by_tier.items() if k not in ("exact", "held"))
    return m


def metrics(s: Session, cfg: Config, cycle_id: str, as_of: date, group_key: str | None = None) -> Metrics:
    return metrics_all(s, cfg, cycle_id, as_of).get(group_key or ALL, Metrics())


def line_of(m: Metrics) -> dict[str, int]:
    """The per-group row on the overview."""
    return {"open": m.open, "critical": m.by_severity.get("Critical", 0), "high": m.by_severity.get("High", 0),
            "overdue": m.overdue, "external": m.exposure.get("External", 0), "no_ticket": m.no_ticket}


def group_lines(s: Session, cfg: Config, cycle_id: str, as_of: date) -> dict[str, dict[str, int]]:
    return {k: line_of(m) for k, m in metrics_all(s, cfg, cycle_id, as_of).items() if k != ALL}


# ---------------------------------------------------------------------------
# per-run snapshots (stored in cycle.summary)


def _open_ids(s: Session, cfg: Config, cycle_id: str) -> tuple[dict[str, str | None], dict[str, set[str]]]:
    """identity -> group for open findings, and identity -> set of statuses for all findings."""
    op_statuses = {norm_key(x) for x in cfg.data.email_statuses}
    open_ids: dict[str, str | None] = {}
    statuses: dict[str, set[str]] = {}
    for ident, gk, st in s.execute(select(F.identity_key, F.group_key, F.status).where(F.cycle_id == cycle_id)):
        k = norm_key(st)
        statuses.setdefault(ident, set()).add(k)
        if k in op_statuses:
            open_ids.setdefault(ident, gk)
    return open_ids, statuses


def diffs(s: Session, cfg: Config, cycle_id: str, prev_id: str | None) -> dict[str, Any]:
    """New / carried over / fixed overall and per group (same definition as the run report)."""
    cur_open, cur_status = _open_ids(s, cfg, cycle_id)
    groups: dict[str, Counter] = {}

    def bump(gk: str | None, field: str) -> None:
        groups.setdefault(gk or "", Counter())[field] += 1

    if prev_id is None:
        for ident, gk in cur_open.items():
            bump(gk, "new")
        overall = {"previous_cycle": None, "new": len(cur_open), "carried_over": 0, "fixed": 0}
    else:
        prev_open, _ = _open_ids(s, cfg, prev_id)
        for ident, gk in cur_open.items():
            bump(gk, "carried_over" if ident in prev_open else "new")
        fixed = 0
        for ident, gk in prev_open.items():
            if ident not in cur_open and (ident not in cur_status or "resolved" in cur_status[ident]):
                fixed += 1
                bump(gk, "fixed")
        overall = {"previous_cycle": prev_id, "new": sum(1 for i in cur_open if i not in prev_open),
                   "carried_over": sum(1 for i in cur_open if i in prev_open), "fixed": fixed}
    return {"overall": overall, "groups": {k: dict(v) for k, v in groups.items() if k}}


def previous_cycle_id(s: Session, cyc: Cycle) -> str | None:
    q = (select(Cycle.id).where(Cycle.status.in_(("completed", "closed")), Cycle.id != cyc.id,
                                (Cycle.created_at < cyc.created_at)
                                | ((Cycle.created_at == cyc.created_at) & (Cycle.id < cyc.id)))
         .order_by(Cycle.created_at.desc(), Cycle.id.desc()).limit(1))
    return s.scalar(q)


SNAPSHOT_VERSION = 2


def mismatch_query(cycle_id: str):
    return select(F).where(
        F.cycle_id == cycle_id, F.sheet_group.is_not(None), F.cmdb_group.is_not(None),
        func.lower(func.trim(F.sheet_group)) != func.lower(func.trim(F.cmdb_group)))


def snapshot(s: Session, cfg: Config, cyc: Cycle, commit: bool = True) -> dict[str, Any]:
    """Compute and store everything the dashboards show for this run, so pages only read it back."""
    as_of = cyc.created_at.date()
    allm = metrics_all(s, cfg, cyc.id, as_of)
    snap = {
        "v": SNAPSHOT_VERSION,
        "metrics": {k: vars(m) for k, m in allm.items()},
        "open_by_sev": {k: {sev: n for sev, n in m.by_severity.items() if n} for k, m in allm.items()},
        "diff": diffs(s, cfg, cyc.id, previous_cycle_id(s, cyc)),
        "mismatches": s.scalar(select(func.count()).select_from(mismatch_query(cyc.id).subquery())) or 0,
    }
    cyc.summary = {**(cyc.summary or {}), "snapshot": snap}
    if commit:
        s.commit()
    return snap


def get_snapshot(s: Session, cfg: Config, cyc: Cycle) -> dict[str, Any]:
    snap = (cyc.summary or {}).get("snapshot")
    if not snap or snap.get("v") != SNAPSHOT_VERSION:
        snap = snapshot(s, cfg, cyc)  # older runs, or invalidated by a decision: computed once, then stored
    return snap


def snap_metrics(snap: dict[str, Any], group_key: str | None = None) -> Metrics:
    d = snap.get("metrics", {}).get(group_key or ALL)
    return Metrics(**d) if d else Metrics()


def invalidate(s: Session, cyc: Cycle) -> None:
    """Call after something changes a cycle's findings (e.g. an approved owner guess)."""
    if cyc.summary and "snapshot" in cyc.summary:
        cyc.summary = {k: v for k, v in cyc.summary.items() if k != "snapshot"}


def as_diff(d: dict[str, Any] | None, prev_id: str | None) -> Diff:
    d = d or {}
    return Diff(prev_id, new=d.get("new", 0), carried_over=d.get("carried_over", 0), fixed=d.get("fixed", 0))
