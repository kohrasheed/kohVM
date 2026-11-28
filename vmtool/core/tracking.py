"""Reply tracking and reminders.

A group counts as *replied* on any reply matched by the tracking ID in the subject, with the
Outlook conversation as fallback. Auto-replies and bounces are recorded separately and never
count as replies. Reminders go in the same thread after N working days without a reply.
"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from vmtool.config import Config
from vmtool.core.classify import BOUNCE, REPLY, bounced_addresses, classify
from vmtool.core.outbound import QueueOutcome, _env, check_real_send_allowed, group_context
from vmtool.core.split import write_table
from vmtool.store import repo
from vmtool.store.models import Cycle, Finding, InboundMessage, OutboundMessage, SupportGroup

if TYPE_CHECKING:
    from vmtool.mail.base import MailProvider

log = logging.getLogger(__name__)

DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


# ---------------------------------------------------------------------------
# working days


def _workdays(cfg: Config) -> set[int]:
    return {DAY_NAMES.index(d) for d in cfg.schedule.working_days}


def working_days_between(start: date, end: date, workdays: set[int]) -> int:
    """Working days in (start, end]."""
    n, d = 0, start
    while d < end:
        d += timedelta(days=1)
        n += d.weekday() in workdays
    return n


def add_working_days(start: date, n: int, workdays: set[int]) -> date:
    if not workdays:
        raise ValueError("schedule.working_days is empty")
    d, left = start, n
    while left > 0:
        d += timedelta(days=1)
        left -= d.weekday() in workdays
    return d


# ---------------------------------------------------------------------------
# which cycles / messages are tracked


def tracked_cycles(s: Session, cycle_id: str | None) -> list[Cycle]:
    if cycle_id:
        c = s.get(Cycle, cycle_id)
        return [c] if c else []
    return list(s.scalars(select(Cycle).where(Cycle.status == "completed")))


def _sent(s: Session, cycle_ids: list[str]) -> list[OutboundMessage]:
    q = select(OutboundMessage).where(OutboundMessage.cycle_id.in_(cycle_ids),
                                      OutboundMessage.kind.in_(("initial", "reminder")),
                                      OutboundMessage.status == "sent")
    return list(s.scalars(q.order_by(OutboundMessage.id)))


def ignored_senders(cfg: Config) -> set[str]:
    out = {a.lower() for a in cfg.tracking.ignore_senders}
    if cfg.tracking.ignore_vm_team:
        out |= {a.lower() for a in [*cfg.mail.cc, *cfg.mail.bcc, *cfg.mail.vm_team_alert]}
        out |= {a.lower() for a in (cfg.mail.sending_account, cfg.mail.send_on_behalf_of) if a}
    return out


# ---------------------------------------------------------------------------
# scan


@dataclass
class ScanResult:
    cycles: list[str] = field(default_factory=list)
    examined: int = 0
    new: dict[str, int] = field(default_factory=dict)  # kind -> count


def scan(s: Session, cfg: Config, provider: "MailProvider", cycle_id: str | None = None) -> ScanResult:
    cycles = tracked_cycles(s, cycle_id)
    res = ScanResult(cycles=[c.id for c in cycles])
    sent = _sent(s, res.cycles)
    if not sent:
        return res
    initial_by_tid: dict[str, OutboundMessage] = {}
    by_conv: dict[str, OutboundMessage] = {}
    for m in sent:
        if m.kind == "initial":
            initial_by_tid[m.tracking_id] = m  # latest wins (forced resends share the group)
    for m in sent:
        root = initial_by_tid.get(m.tracking_id)
        if root and m.conversation_id:
            by_conv[m.conversation_id] = root
    since = min(m.processed_at or m.created_at for m in sent) - timedelta(hours=1)
    tag_re = re.compile(re.escape(f"[{cfg.mail.subject_tag}-") + r"[0-9]{8}-[0-9]{2}-[A-Z0-9]+\]")

    replies = provider.find_replies(since, list(initial_by_tid), list(by_conv))
    res.examined = len(replies)
    refs = [r.provider_ref for r in replies]
    known = set(s.scalars(select(InboundMessage.provider_ref).where(InboundMessage.provider_ref.in_(refs)))) if refs else set()
    ignore = ignored_senders(cfg)

    for r in replies:
        if r.provider_ref in known:
            continue
        known.add(r.provider_ref)
        root, how = None, ""
        for tid in tag_re.findall(r.subject or ""):
            if tid in initial_by_tid:
                root, how = initial_by_tid[tid], "subject"
                break
        if root is None and r.conversation_id in by_conv:
            root, how = by_conv[r.conversation_id], "conversation"
        if root is None:
            continue
        if (r.sender or "").lower() in ignore:
            continue
        kind = classify(r)
        bounced = bounced_addresses(r, [*root.to_addrs, *(root.cc_addrs or [])]) if kind == BOUNCE else []
        s.add(InboundMessage(
            provider_ref=r.provider_ref[:512], cycle_id=root.cycle_id, group_key=root.group_key, outbound_id=root.id,
            tracking_id=root.tracking_id, kind=kind, matched_by=how, sender=(r.sender or "")[:256],
            subject=(r.subject or "")[:512], received_at=r.received_at, message_id=r.message_id,
            conversation_id=r.conversation_id, bounced=bounced, created_at=repo.now(),
        ))
        res.new[kind] = res.new.get(kind, 0) + 1
        repo.add_event(s, root.cycle_id, f"inbound_{kind}", tracking_id=root.tracking_id, matched_by=how,
                       sender=r.sender, bounced=bounced)
    s.commit()
    return res


# ---------------------------------------------------------------------------
# state per group


@dataclass
class GroupState:
    cycle_id: str
    group_key: str
    group: str
    code: str
    tracking_id: str | None = None
    state: str = "not mailed"  # not mailed | draft only | sent | reminded | replied | no reply (max reminders)
    initial: OutboundMessage | None = None
    sent_at: datetime | None = None
    replied_at: datetime | None = None
    replied_by: str | None = None
    auto_replies: int = 0
    bounces: int = 0
    bounced: list[str] = field(default_factory=list)
    reminders_sent: int = 0
    last_contact_at: datetime | None = None
    next_reminder_due: date | None = None


def group_states(s: Session, cfg: Config, cycle_id: str) -> list[GroupState]:
    keys = set(s.scalars(select(Finding.group_key).where(Finding.cycle_id == cycle_id, Finding.emailable.is_(True))))
    keys.discard(None)
    groups = {g.key: g for g in s.scalars(select(SupportGroup).where(SupportGroup.key.in_(list(keys))))}
    out = list(s.scalars(select(OutboundMessage).where(OutboundMessage.cycle_id == cycle_id,
                                                       OutboundMessage.group_key.is_not(None))
                         .order_by(OutboundMessage.id)))
    inbound = list(s.scalars(select(InboundMessage).where(InboundMessage.cycle_id == cycle_id)
                             .order_by(InboundMessage.received_at)))
    workdays = _workdays(cfg)
    states: list[GroupState] = []
    for key in sorted(keys, key=lambda k: groups[k].name.casefold() if k in groups else k):
        g = groups.get(key)
        st = GroupState(cycle_id, key, g.name if g else key, g.code if g else "?")
        mine = [m for m in out if m.group_key == key]
        initials = [m for m in mine if m.kind == "initial"]
        sent_initials = [m for m in initials if m.status == "sent"]
        if sent_initials:
            st.initial = sent_initials[-1]
            st.state = "sent"
        elif any(m.status == "drafted" for m in initials):
            st.initial = [m for m in initials if m.status == "drafted"][-1]
            st.state = "draft only"
        if st.initial:
            st.tracking_id = st.initial.tracking_id
        if st.state == "sent":
            st.sent_at = st.initial.processed_at
            reminders = [m for m in mine if m.kind == "reminder" and m.status == "sent"]
            st.reminders_sent = len(reminders)
            st.last_contact_at = max([st.sent_at, *(m.processed_at for m in reminders)])
            for i in (x for x in inbound if x.group_key == key):
                if i.kind == REPLY and st.replied_at is None:
                    st.replied_at, st.replied_by = i.received_at, i.sender
                elif i.kind == BOUNCE:
                    st.bounces += 1
                    st.bounced += [a for a in i.bounced if a not in st.bounced]
                elif i.kind != REPLY:
                    st.auto_replies += 1
            if st.replied_at:
                st.state = "replied"
            elif st.reminders_sent >= cfg.reminders.max_reminders:
                st.state = "no reply (max reminders)"
            else:
                if st.reminders_sent:
                    st.state = "reminded"
                st.next_reminder_due = add_working_days(st.last_contact_at.date(), cfg.reminders.after_working_days,
                                                        workdays)
        states.append(st)
    return states


# ---------------------------------------------------------------------------
# reminders


def queue_reminders(s: Session, cfg: Config, dry_run: bool, cycle_id: str | None = None,
                    today: date | None = None) -> list[QueueOutcome]:
    check_real_send_allowed(cfg, dry_run)
    today = today or date.today()
    env = _env(cfg)
    outcomes: list[QueueOutcome] = []
    for c in tracked_cycles(s, cycle_id):
        for st in group_states(s, cfg, c.id):
            if st.state not in ("sent", "reminded") or st.initial is None or st.next_reminder_due is None:
                continue
            o = QueueOutcome(group=st.group, code=st.code, status="skipped")
            n = st.reminders_sent + 1
            if today < st.next_reminder_due:
                continue  # not due: nothing to report
            outcomes.append(o)
            pending = s.scalars(select(OutboundMessage).where(
                OutboundMessage.cycle_id == c.id, OutboundMessage.group_key == st.group_key,
                OutboundMessage.kind == "reminder", OutboundMessage.reminder_no == n,
                OutboundMessage.status.in_(("queued", "drafted")))).all()
            if any(m.status == "queued" for m in pending):
                o.note = f"reminder {n} already queued"
                continue
            if dry_run and pending:
                o.note = f"reminder {n} draft already created"
                continue

            init = st.initial
            to = [a for a in init.to_addrs if a not in st.bounced]
            cc = list(init.cc_addrs or [])
            bcc = list(init.bcc_addrs or [])
            if n >= cfg.reminders.escalation_from_reminder:
                cc += [a.lower() for a in cfg.reminders.escalation_cc if a.lower() not in cc]
            redirect_note = None
            if cfg.mail.test_redirect:
                redirect_note = ", ".join(to + [f"cc {a}" for a in cc])
                to, cc, bcc = [cfg.mail.test_redirect.lower()], [], []
            if not to:
                o.note = "all recipients bounced"
                continue
            o.recipients = to

            g = s.scalars(select(SupportGroup).where(SupportGroup.key == st.group_key)).one()
            findings = list(s.scalars(select(Finding).where(Finding.cycle_id == c.id, Finding.group_key == st.group_key,
                                                            Finding.emailable.is_(True))))
            atts = list(init.attachments or []) if cfg.reminders.attach_group_file else []
            file_name = Path(atts[0]["path"]).name if atts else ""
            ctx = group_context(cfg, c.id, c.created_at.date(), g, findings, file_name, redirect_note)
            ctx.update(reminder_no=n, max_reminders=cfg.reminders.max_reminders,
                       first_sent=st.sent_at.date().isoformat() if st.sent_at else "",
                       working_days=working_days_between(st.last_contact_at.date(), today, _workdays(cfg)))
            body = env.get_template("reminder_email.html.j2").render(**ctx)
            body_path = cfg.cycles_dir / c.id / "groups" / g.slug / f"reminder_{n}.html"
            body_path.parent.mkdir(parents=True, exist_ok=True)
            body_path.write_text(body, encoding="utf-8")
            subject = init.subject if init.subject.lower().startswith("re:") else f"RE: {init.subject}"
            m = OutboundMessage(
                cycle_id=c.id, group_key=st.group_key, kind="reminder", tracking_id=init.tracking_id,
                subject=subject, to_addrs=to, cc_addrs=cc, bcc_addrs=bcc, original_to=list(init.to_addrs),
                dropped_addrs=[a for a in init.to_addrs if a in st.bounced], sender=init.sender,
                on_behalf_of=init.on_behalf_of, body_path=str(body_path), attachments=atts, dry_run=dry_run,
                status="queued", reply_to_id=init.id, reminder_no=n, created_at=repo.now(),
            )
            s.add(m)
            s.flush()
            o.status, o.message_id = "queued", m.id
            o.note = f"reminder {n} of {cfg.reminders.max_reminders}" + (
                f"; bounced removed: {', '.join(m.dropped_addrs)}" if m.dropped_addrs else "")
            repo.add_event(s, c.id, "reminder_queued", tracking_id=init.tracking_id, reminder_no=n, dry_run=dry_run)
    s.commit()
    return outcomes


# ---------------------------------------------------------------------------
# tracking report (per cycle, rewritten on every track/remind)


def _row(st: GroupState) -> list[Any]:
    fmt = lambda d: d.isoformat(sep=" ") if isinstance(d, datetime) else (d.isoformat() if d else "")  # noqa: E731
    return [st.group, st.code, st.state, st.tracking_id or "", fmt(st.sent_at), fmt(st.replied_at),
            st.replied_by or "", st.reminders_sent, fmt(st.next_reminder_due) if st.state in ("sent", "reminded") else "",
            st.auto_replies, st.bounces, "; ".join(st.bounced)]


TRACK_HEADERS = ["Group", "Code", "State", "Tracking ID", "Sent", "Replied", "Replied by", "Reminders sent",
                 "Next reminder due", "Auto-replies", "Bounces", "Bounced recipients"]


def write_tracking_report(s: Session, cfg: Config, cycle_id: str) -> Path:
    states = group_states(s, cfg, cycle_id)
    d = cfg.cycles_dir / cycle_id
    write_table(d / "tracking.xlsx", TRACK_HEADERS, [_row(x) for x in states], "Tracking")
    e = lambda v: html.escape(str(v))  # noqa: E731
    rows = "".join("<tr>" + "".join(f"<td>{e(v)}</td>" for v in _row(x)) + "</tr>" for x in states)
    (d / "tracking.html").write_text(
        "<!doctype html><meta charset='utf-8'><title>Tracking " + e(cycle_id) + "</title>"
        "<style>body{font:14px Segoe UI,sans-serif;margin:24px}table{border-collapse:collapse}"
        "td,th{border:1px solid #ccc;padding:4px 8px}th{background:#1f3864;color:#fff}</style>"
        f"<h1>Tracking {e(cycle_id)}</h1><p>Updated {e(repo.now())}</p><table><tr>"
        + "".join(f"<th>{e(h)}</th>" for h in TRACK_HEADERS) + "</tr>" + rows + "</table>", encoding="utf-8")
    cycle = s.get(Cycle, cycle_id)
    if cycle is not None:
        counts: dict[str, int] = {}
        for x in states:
            counts[x.state] = counts.get(x.state, 0) + 1
        cycle.summary = {**(cycle.summary or {}), "tracking": {
            "updated": str(repo.now()), "states": counts,
            "bounced": sorted({a for x in states for a in x.bounced}),
            "reminders_sent": sum(x.reminders_sent for x in states)}}
        s.commit()
    return d / "tracking.html"


def close_cycle(s: Session, cycle_id: str) -> bool:
    c = s.get(Cycle, cycle_id)
    if c is None or c.status != "completed":
        return False
    c.status = "closed"
    repo.add_event(s, cycle_id, "cycle_closed")
    s.commit()
    return True
