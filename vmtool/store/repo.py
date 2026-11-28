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


def add_event(session: Session, cycle_id: str | None, event: str, level: str = "info", **detail: Any) -> None:
    session.add(RunEvent(ts=now(), cycle_id=cycle_id, level=level, event=event, detail=detail))
