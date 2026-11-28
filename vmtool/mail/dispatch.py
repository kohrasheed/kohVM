"""Dispatcher: turns queued outbound_messages into drafts or sent mail via a provider.

Runs inline after a pipeline run (single-PC deployment), or as `vmtool mail-agent`
on the Outlook PC when core runs elsewhere (split deployment). Commits after each
message so a crash never loses the record of something already sent.
"""

from __future__ import annotations

import logging
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from vmtool.config import Config
from vmtool.core.outbound import sha256_file
from vmtool.mail import MailProvider, OutgoingMessage, SentRef, get_provider
from vmtool.store import repo
from vmtool.store.models import OutboundMessage

log = logging.getLogger(__name__)


def dispatch(s: Session, cfg: Config, provider: MailProvider | None = None, cycle_id: str | None = None,
             ids: list[int] | None = None) -> list[OutboundMessage]:
    q = select(OutboundMessage).where(OutboundMessage.status == "queued")
    if cycle_id:
        q = q.where(OutboundMessage.cycle_id == cycle_id)
    if ids is not None:
        if not ids:
            return []
        q = q.where(OutboundMessage.id.in_(ids))
    queued = list(s.scalars(q.order_by(OutboundMessage.id)))
    if not queued:
        return []
    provider = provider or get_provider(cfg)
    done: list[OutboundMessage] = []
    for m in queued:
        try:
            if not m.dry_run and cfg.mail.dry_run:
                raise RuntimeError("real sending is off in config (mail.dry_run: true)")
            atts: list[Path] = []
            for a in m.attachments:
                p = Path(a["path"])
                if sha256_file(p) != a["sha256"]:
                    raise RuntimeError(f"attachment changed since it was queued: {p.name}")
                atts.append(p)
            msg = OutgoingMessage(
                to=list(m.to_addrs), cc=list(m.cc_addrs or []), bcc=list(m.bcc_addrs or []), subject=m.subject,
                html_body=Path(m.body_path).read_text(encoding="utf-8"), attachments=atts,
                tracking_id=m.tracking_id, sender=m.sender, on_behalf_of=m.on_behalf_of,
            )
            if m.kind == "reminder":
                orig = s.get(OutboundMessage, m.reply_to_id) if m.reply_to_id else None
                if orig is None or orig.status != "sent":
                    raise RuntimeError("reminder has no sent original to reply to")
                ref = provider.reply_in_thread(
                    SentRef(orig.provider_ref, orig.message_id, orig.conversation_id), msg, draft=m.dry_run)
            else:
                ref = provider.create_draft(msg) if m.dry_run else provider.send(msg)
            m.status = "drafted" if m.dry_run else "sent"
            m.provider_ref, m.message_id, m.conversation_id = ref.provider_ref, ref.message_id, ref.conversation_id
            m.error = None
        except Exception as e:  # noqa: BLE001 - one bad message must not stop the others
            log.exception("message %s (%s) failed", m.id, m.tracking_id)
            m.status, m.error = "failed", f"{type(e).__name__}: {e}"
        m.provider = provider.name
        m.processed_at = repo.now()
        repo.add_event(s, m.cycle_id, f"message_{m.status}", level="error" if m.status == "failed" else "info",
                       tracking_id=m.tracking_id, kind=m.kind, to=m.to_addrs, cc=m.cc_addrs, bcc=m.bcc_addrs,
                       attachments=m.attachments, provider=provider.name, error=m.error)
        s.commit()
        done.append(m)
    return done
