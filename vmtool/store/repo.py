"""Queries used by the pipeline. Kept small and explicit."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from vmtool.core.text import make_code, slugify
from vmtool.store.models import Cycle, Finding, OutboundMessage, RunEvent, SupportGroup


def now() -> datetime:
    return datetime.now().replace(microsecond=0)


def next_cycle_id(session: Session, today: date | None = None) -> str:
    prefix = (today or date.today()).strftime("%Y%m%d")
    ids = session.scalars(select(Cycle.id).where(Cycle.id.like(f"{prefix}-%"))).all()
    n = max((int(i.split("-")[1]) for i in ids), default=0) + 1
    return f"{prefix}-{n:02d}"


def last_completed_cycle(session: Session, exclude_id: str | None = None) -> Cycle | None:
    q = select(Cycle).where(Cycle.status.in_(("completed", "closed")))
    if exclude_id:
        q = q.where(Cycle.id != exclude_id)
    return session.scalars(q.order_by(Cycle.created_at.desc(), Cycle.id.desc()).limit(1)).first()


def completed_cycle_with_hash(session: Session, file_hash: str) -> Cycle | None:
    """A cycle that already processed this file: completed, or (e.g. after a crash) one that sent mail."""
    q = select(Cycle).where(Cycle.file_hash == file_hash, Cycle.status.in_(("completed", "closed")))
    found = session.scalars(q.limit(1)).first()
    if found:
        return found
    sent = (select(Cycle).join(OutboundMessage, OutboundMessage.cycle_id == Cycle.id)
            .where(Cycle.file_hash == file_hash, OutboundMessage.status == "sent"))
    return session.scalars(sent.limit(1)).first()


def messages_for_cycle(session: Session, cycle_id: str) -> list[OutboundMessage]:
    q = select(OutboundMessage).where(OutboundMessage.cycle_id == cycle_id).order_by(OutboundMessage.id)
    return list(session.scalars(q))


def recent_cycles(session: Session, limit: int = 20) -> list[Cycle]:
    q = select(Cycle).order_by(Cycle.created_at.desc(), Cycle.id.desc()).limit(limit)
    return list(session.scalars(q))


def findings_for_cycle(session: Session, cycle_id: str) -> list[Finding]:
    return list(session.scalars(select(Finding).where(Finding.cycle_id == cycle_id)))


def get_or_create_group(session: Session, key: str, name: str, cycle_id: str | None) -> SupportGroup:
    """Return the group for `key`, assigning a unique, stable code and slug on first sight."""
    grp = session.scalars(select(SupportGroup).where(SupportGroup.key == key)).first()
    if grp is None:
        codes = set(session.scalars(select(SupportGroup.code)))
        slugs = set(session.scalars(select(SupportGroup.slug)))
        grp = SupportGroup(
            key=key,
            name=name,
            code=_unique(make_code(name), codes, sep=""),
            slug=_unique(slugify(name), slugs, sep="-"),
            first_seen_cycle=cycle_id,
        )
        session.add(grp)
        session.flush()
    if cycle_id:
        grp.last_seen_cycle = cycle_id
    return grp


def _unique(base: str, taken: set[str], sep: str) -> str:
    if base not in taken:
        return base
    n = 2
    while f"{base}{sep}{n}" in taken:
        n += 1
    return f"{base}{sep}{n}"


def known_groups(session: Session) -> list[tuple[str, str]]:
    """(key, name) of every support group seen so far, for the assignment picker."""
    rows = list(session.execute(select(SupportGroup.key, SupportGroup.name).order_by(SupportGroup.name)))
    if rows:
        return [(k, n) for k, n in rows]
    seen = session.execute(
        select(Finding.group_key, Finding.group_name).where(Finding.group_key.is_not(None)).distinct())
    return sorted({(k, n) for k, n in seen}, key=lambda kn: (kn[1] or "").casefold())


def groups_for_user(session: Session, username: str) -> list[tuple[str, str]]:
    from vmtool.store.models import Assignment

    rows = session.execute(select(Assignment.group_key, Assignment.group_name)
                           .where(Assignment.username == username).order_by(Assignment.group_name))
    return [(k, n) for k, n in rows]


def assignments_by_user(session: Session) -> dict[str, list[tuple[str, str]]]:
    from vmtool.store.models import Assignment

    out: dict[str, list[tuple[str, str]]] = {}
    for a in session.scalars(select(Assignment).order_by(Assignment.username, Assignment.group_name)):
        out.setdefault(a.username, []).append((a.group_key, a.group_name))
    return out


def set_user_groups(session: Session, username: str, pairs: list[tuple[str, str]]) -> None:
    """Replace a member's assigned groups with the given (key, name) pairs."""
    from sqlalchemy import delete

    from vmtool.store.models import Assignment

    session.execute(delete(Assignment).where(Assignment.username == username))
    for key, name in pairs:
        session.add(Assignment(username=username, group_key=key, group_name=name))
    session.commit()


def clear_data(session: Session, cfg: Any, wipe_learned: bool) -> dict[str, int]:
    """Delete all run data and the on-disk run artefacts. With wipe_learned, also delete the approved
    owner mappings and pattern rules. Users, web sessions, the login/audit trail and config are kept.
    Returns the number of rows removed per table.
    """
    import shutil
    from pathlib import Path

    from sqlalchemy import delete, func

    from vmtool.store.models import (InboundMessage, MappingEntry, PatternRule, Suggestion)

    # (model, extra filter). Run events that belong to a cycle go; login/audit events (cycle_id NULL) stay.
    specs: list[tuple[Any, Any]] = [
        (Finding, None), (OutboundMessage, None), (InboundMessage, None), (Suggestion, None),
        (RunEvent, RunEvent.cycle_id.is_not(None)), (SupportGroup, None), (Cycle, None),
    ]
    if wipe_learned:
        specs += [(MappingEntry, None), (PatternRule, None)]
    counts: dict[str, int] = {}
    for model, where in specs:
        countq = select(func.count()).select_from(model)
        delq = delete(model)
        if where is not None:
            countq, delq = countq.where(where), delq.where(where)
        counts[model.__tablename__] = int(session.scalar(countq) or 0)
        session.execute(delq)
    session.commit()

    portal_dir = cfg.portal.folder or cfg.data_root / "portal"
    for d in (cfg.cycles_dir, cfg.archive_dir, cfg.data_root / "outbox", cfg.data_root / "uploads", portal_dir):
        d = Path(d)
        if not d.is_dir():
            continue
        for child in d.iterdir():  # empty the folder but keep it, so the dir layout is unchanged
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                try:
                    child.unlink()
                except OSError:
                    pass
    return counts


def add_event(session: Session, cycle_id: str | None, event: str, level: str = "info", **detail: Any) -> None:
    session.add(RunEvent(ts=now(), cycle_id=cycle_id, level=level, event=event, detail=detail))
