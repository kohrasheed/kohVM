"""Review queue decisions and what they teach the system.

approve / correct  -> mapping table (asset -> group/owner/mail, owner name -> mail), so the same case
                      resolves in tier 2 next time; the finding in the open cycle is updated and its group
                      file rebuilt if that group has not been mailed yet.
reject             -> remembered: tier 2 will not propose that group for that asset again.
alias approve      -> alias mapping (variant -> canonical group), applied from the next run.
outcome misrouted  -> recorded on the suggestion; the mapping it created is switched off.
Approvals sharing an asset-name pattern produce *proposed* pattern rules; a person accepts them.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from vmtool.config import Config
from vmtool.core.findings import to_int
from vmtool.core.infer import TIER2, TIER3, asset_patterns, pattern_matches
from vmtool.core.sheet import read_master
from vmtool.core.split import write_table
from vmtool.core.text import norm_key, parse_emails, squash
from vmtool.store import repo
from vmtool.store.models import Cycle, Finding, MappingEntry, OutboundMessage, PatternRule, Suggestion, SupportGroup


class ReviewError(ValueError):
    pass


@dataclass
class Decision:
    suggestion: Suggestion
    note: str
    rules_proposed: int = 0


def _pending_query(cycle_id: str | None):
    q = select(Suggestion).where(Suggestion.status == "pending")
    if cycle_id:
        q = q.where(Suggestion.cycle_id == cycle_id)
    return q


def pending(s: Session, cycle_id: str | None = None, limit: int | None = None, offset: int = 0) -> list[Suggestion]:
    q = _pending_query(cycle_id).order_by(Suggestion.cycle_id.desc(), Suggestion.kind, Suggestion.confidence.desc(),
                                          Suggestion.id)
    if limit is not None:
        q = q.limit(limit).offset(offset)
    return list(s.scalars(q))


def pending_count(s: Session, cycle_id: str | None = None) -> int:
    return s.scalar(select(func.count()).select_from(_pending_query(cycle_id).subquery())) or 0


def _get(s: Session, sid: int, want_pending: bool = True) -> Suggestion:
    sg = s.get(Suggestion, sid)
    if sg is None:
        raise ReviewError(f"no suggestion {sid}")
    if want_pending and sg.status != "pending":
        raise ReviewError(f"suggestion {sid} is already {sg.status}")
    return sg


def _clean_value(group: str | None, owner: str | None, mail: str | None) -> dict[str, str]:
    group, owner = squash(group or ""), squash(owner or "")
    valid, invalid = parse_emails(mail)
    if not group or not owner:
        raise ReviewError("group and owner are required")
    if invalid or len(valid) != 1:
        raise ReviewError(f"owner mail is not one valid address: {mail!r}")
    return {"group": group, "owner": owner, "owner_mail": valid[0]}


def _upsert_mapping(s: Session, kind: str, key: str, value: dict, source: str, sid: int, user: str) -> None:
    for old in s.scalars(select(MappingEntry).where(MappingEntry.kind == kind, MappingEntry.key == key,
                                                    MappingEntry.active.is_(True))):
        old.active = False
        old.deactivated_reason = f"replaced by suggestion {sid}"
    s.add(MappingEntry(kind=kind, key=key, value=value, active=True, source=source, suggestion_id=sid,
                       created_by=user, created_at=repo.now()))


def approve(s: Session, cfg: Config, sid: int, user: str) -> Decision:
    sg = _get(s, sid)
    if sg.kind == "alias":
        _upsert_mapping(s, "alias", norm_key(sg.suggested["variant"]), {"group": sg.suggested["group"]},
                        "approved", sg.id, user)
        _decide(s, sg, "approved", user)
        s.commit()
        return Decision(sg, f"alias '{sg.suggested['variant']}' -> '{sg.suggested['group']}' applies from the next run")
    value = _clean_value(sg.suggested.get("group"), sg.suggested.get("owner"), sg.suggested.get("owner_mail"))
    return _accept(s, cfg, sg, value, "approved", user)


def correct(s: Session, cfg: Config, sid: int, user: str, group: str, owner: str, owner_mail: str) -> Decision:
    sg = _get(s, sid)
    if sg.kind == "alias":
        raise ReviewError("aliases can only be approved or rejected")
    value = _clean_value(group, owner, owner_mail)
    sg.corrected = value
    return _accept(s, cfg, sg, value, "corrected", user)


def reject(s: Session, sid: int, user: str, note: str | None = None) -> Decision:
    sg = _get(s, sid)
    _decide(s, sg, "rejected", user)
    if note:
        sg.corrected = {"note": note}
    s.commit()
    return Decision(sg, "rejected; the row stays held" if sg.kind == "owner" else "alias rejected")


def set_outcome(s: Session, sid: int, outcome: str, user: str) -> Decision:
    if outcome not in ("misrouted", "confirmed"):
        raise ReviewError("outcome must be misrouted or confirmed")
    sg = _get(s, sid, want_pending=False)
    if sg.status not in ("approved", "corrected", "auto_applied"):
        raise ReviewError(f"suggestion {sid} was {sg.status}; only applied suggestions have an outcome")
    sg.outcome, sg.outcome_at = outcome, repo.now()
    note = f"marked {outcome}"
    if outcome == "misrouted":
        for m in s.scalars(select(MappingEntry).where(MappingEntry.suggestion_id == sid, MappingEntry.active.is_(True))):
            m.active = False
            m.deactivated_reason = f"misrouted (by {user})"
            note += "; its mapping is switched off"
    repo.add_event(s, sg.cycle_id, "suggestion_outcome", suggestion=sid, outcome=outcome, by=user)
    s.commit()
    return Decision(sg, note)


def _decide(s: Session, sg: Suggestion, status: str, user: str) -> None:
    sg.status, sg.decided_by, sg.decided_at = status, user, repo.now()
    repo.add_event(s, sg.cycle_id, f"suggestion_{status}", suggestion=sg.id, kind=sg.kind, by=user,
                   level=sg.level, source=sg.source)


def _accept(s: Session, cfg: Config, sg: Suggestion, value: dict[str, str], status: str, user: str) -> Decision:
    asset_key = norm_key(sg.features.get("asset"))
    if asset_key:
        _upsert_mapping(s, "asset", asset_key, value, status, sg.id, user)
    _upsert_mapping(s, "owner_email", norm_key(value["owner"]), {"owner_mail": value["owner_mail"]}, status, sg.id, user)
    _decide(s, sg, status, user)
    note = _apply_to_cycle(s, cfg, sg, value)
    s.commit()
    new_rules = propose_rules(s, cfg)
    if new_rules:
        note += f"; {len(new_rules)} pattern rule(s) proposed"
    return Decision(sg, note, len(new_rules))


# ---------------------------------------------------------------------------
# applying a decision to the cycle it came from


def _apply_to_cycle(s: Session, cfg: Config, sg: Suggestion, value: dict[str, str]) -> str:
    cyc = s.get(Cycle, sg.cycle_id)
    f = s.get(Finding, sg.finding_id) if sg.finding_id else None
    if cyc is None or f is None:
        return "saved for future runs"
    if cyc.status != "completed":
        return f"saved for future runs (cycle {cyc.id} is {cyc.status})"
    grp = repo.get_or_create_group(s, norm_key(value["group"]), value["group"], cyc.id)
    f.group_key, f.group_name = grp.key, grp.name
    f.owner, f.owner_emails = value["owner"], value["owner_mail"]
    f.resolution_tier = TIER3 if sg.tier == 3 else TIER2
    f.held_reason = None
    f.emailable = norm_key(f.status) in {norm_key(x) for x in cfg.data.email_statuses}
    from vmtool.core import stats

    stats.invalidate(s, cyc)  # the dashboard snapshot is recomputed on next view
    s.flush()
    if not f.emailable:
        return f"applied to cycle {cyc.id} (status {f.status}: nothing to e-mail)"
    mailed = s.scalars(select(OutboundMessage).where(
        OutboundMessage.cycle_id == cyc.id, OutboundMessage.group_key == grp.key, OutboundMessage.kind == "initial",
        OutboundMessage.status == "sent")).first()
    if mailed:
        return (f"applied to cycle {cyc.id}; {grp.name} was already e-mailed this cycle, so the finding goes out "
                f"next cycle (or resend with: send --cycle {cyc.id} --group {grp.code} --force)")
    rebuild_group_file(s, cfg, cyc, grp)
    return f"applied to cycle {cyc.id}; {grp.name} file rebuilt and ready to send"


def rebuild_group_file(s: Session, cfg: Config, cyc: Cycle, grp: SupportGroup) -> None:
    """Rewrite a group's findings file from the archived sheet, with resolved group/owner/mail filled in."""
    archived = cfg.archive_dir / cyc.id / cyc.source_filename
    sheet = read_master(archived.read_bytes(), cfg, archived.name)
    by_row = {r.row_number: r for r in sheet.rows}
    rows = list(s.scalars(select(Finding).where(Finding.cycle_id == cyc.id, Finding.group_key == grp.key,
                                                Finding.emailable.is_(True))))
    order = {norm_key(x): i for i, x in enumerate(cfg.data.severities)}
    rows.sort(key=lambda f: (order.get(norm_key(f.severity), 99), -(to_int(f.worst_qds) or -1), f.row_number))
    out = []
    for f in rows:
        r = by_row.get(f.row_number)
        if r is None:
            continue
        vals = list(r.values)
        for key, v in ((cfg.data.group_column, f.group_name), ("owner", f.owner),
                       ("owner_mail", (f.owner_emails or "").split("; ")[0])):
            i = sheet.columns.get(key)
            if i is not None:
                vals[i] = v
        out.append(vals)
    path = cfg.cycles_dir / cyc.id / "groups" / grp.slug / f"{grp.slug}_{cyc.id}.xlsx"
    write_table(path, sheet.headers, out)
    repo.add_event(s, cyc.id, "group_file_rebuilt", group=grp.name, rows=len(out))


# ---------------------------------------------------------------------------
# pattern rules


def propose_rules(s: Session, cfg: Config) -> list[PatternRule]:
    """Propose 'asset pattern -> group' when enough approvals agree and known data does not contradict it."""
    approvals = [m for m in s.scalars(select(MappingEntry).where(MappingEntry.kind == "asset",
                                                                  MappingEntry.active.is_(True)))]
    by_pattern: dict[str, Counter] = defaultdict(Counter)
    for m in approvals:
        for p in asset_patterns(m.key.upper()):
            by_pattern[p][m.value["group"]] += 1
    existing = {r.pattern.upper() for r in s.scalars(select(PatternRule))}
    known_rows = list(s.execute(select(Finding.asset, Finding.group_name).where(
        Finding.resolution_tier == "exact", Finding.held_reason.is_(None))))
    new = []
    for pattern, groups in by_pattern.items():
        if pattern.upper() in existing:
            continue
        group, n = groups.most_common(1)[0]
        total = sum(groups.values())
        if n < cfg.resolution.rule_min_support or n / total < cfg.resolution.rule_min_precision:
            continue
        matching = [g for a, g in known_rows if pattern_matches(pattern, a)]
        precision = (sum(1 for g in matching if norm_key(g) == norm_key(group)) / len(matching)) if matching else None
        if precision is not None and precision < cfg.resolution.rule_min_precision:
            continue
        r = PatternRule(pattern=pattern, group=group, status="proposed", support=n, precision=precision,
                        created_at=repo.now())
        s.add(r)
        new.append(r)
    if new:
        s.commit()
    return new


def decide_rule(s: Session, rid: int, accept: bool, user: str) -> PatternRule:
    r = s.get(PatternRule, rid)
    if r is None:
        raise ReviewError(f"no rule {rid}")
    if r.status != "proposed":
        raise ReviewError(f"rule {rid} is already {r.status}")
    r.status = "active" if accept else "rejected"
    r.decided_by, r.decided_at = user, repo.now()
    repo.add_event(s, None, f"rule_{r.status}", rule=rid, pattern=r.pattern, group=r.group, by=user)
    s.commit()
    return r


# ---------------------------------------------------------------------------
# accuracy


def _rate(c: Counter) -> float | None:
    decided = c["approved"] + c["corrected"] + c["rejected"]
    return round(c["approved"] / decided, 3) if decided else None


def accuracy(s: Session, cycle_id: str | None = None) -> dict[str, Any]:
    q = select(Suggestion).where(Suggestion.kind == "owner")
    if cycle_id:
        q = q.where(Suggestion.cycle_id == cycle_id)
    rows = list(s.scalars(q))

    def table(keyf) -> list[dict[str, Any]]:
        groups: dict[Any, Counter] = defaultdict(Counter)
        for r in rows:
            groups[keyf(r)][r.status] += 1
            if r.outcome == "misrouted":
                groups[keyf(r)]["misrouted"] += 1
        out = []
        for key, c in sorted(groups.items(), key=lambda kv: str(kv[0])):
            out.append({"key": key, "total": sum(v for k, v in c.items() if k != "misrouted"),
                        "auto_applied": c["auto_applied"], "pending": c["pending"], "approved": c["approved"],
                        "corrected": c["corrected"], "rejected": c["rejected"], "invalid": c["invalid"],
                        "misrouted": c["misrouted"], "approval_rate": _rate(c)})
        return out

    return {
        "cycle": cycle_id,
        "total": len(rows),
        "by_tier": table(lambda r: f"tier {r.tier}"),
        "by_source": table(lambda r: r.source),
        "by_level": table(lambda r: r.level),
        "by_model": table(lambda r: f"{r.model or '-'} / {r.prompt_version or '-'}") if any(r.model for r in rows) else [],
    }
