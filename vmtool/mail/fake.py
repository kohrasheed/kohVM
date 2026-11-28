"""FakeProvider: a mailbox made of folders of .eml files. Used by tests and on Linux.

  <outbox>/drafts/    drafts we created
  <outbox>/sent/      mail we "sent"
  <outbox>/incoming/  drop .eml files here to simulate replies, out-of-office and bounces
"""

from __future__ import annotations

import email
import mimetypes
import re
from datetime import datetime
from email import policy
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid, parseaddr, parsedate_to_datetime
from pathlib import Path

from vmtool.mail.base import MailProvider, OutgoingMessage, Reply, SentRef


class FakeProvider(MailProvider):
    name = "fake"

    def __init__(self, outbox: Path, sender_default: str = "vmtool@localhost"):
        self.outbox = outbox
        self.sender_default = sender_default

    @property
    def incoming(self) -> Path:
        return self.outbox / "incoming"

    def _write(self, message: OutgoingMessage, folder: str, in_reply_to: str | None = None,
               conversation: str | None = None) -> SentRef:
        msg_id = make_msgid(domain="vmtool.local")
        em = EmailMessage()
        em["From"] = message.on_behalf_of or message.sender or self.sender_default
        em["To"] = ", ".join(message.to)
        if message.cc:
            em["Cc"] = ", ".join(message.cc)
        if message.bcc:
            em["Bcc"] = ", ".join(message.bcc)  # kept in the file so tests can check it
        em["Subject"] = message.subject
        em["Date"] = format_datetime(datetime.now().astimezone())
        em["Message-ID"] = msg_id
        if in_reply_to:
            em["In-Reply-To"] = in_reply_to
            em["References"] = in_reply_to
        em["X-VM-Tracking-ID"] = message.tracking_id
        conv = conversation or message.tracking_id or msg_id
        em["X-Conversation-ID"] = conv
        em.set_content("This message requires an HTML-capable mail client.")
        em.add_alternative(message.html_body, subtype="html")
        for path in message.attachments:
            ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            maintype, subtype = ctype.split("/", 1)
            em.add_attachment(path.read_bytes(), maintype=maintype, subtype=subtype, filename=path.name)

        d = self.outbox / folder
        d.mkdir(parents=True, exist_ok=True)
        stem = re.sub(r"[^A-Za-z0-9_-]+", "_", message.tracking_id or "message").strip("_")
        path = d / f"{datetime.now():%Y%m%d-%H%M%S-%f}_{stem}.eml"
        path.write_bytes(bytes(em))
        return SentRef(provider_ref=str(path), message_id=msg_id, conversation_id=conv)

    def create_draft(self, message: OutgoingMessage) -> SentRef:
        return self._write(message, "drafts")

    def send(self, message: OutgoingMessage) -> SentRef:
        return self._write(message, "sent")

    def reply_in_thread(self, ref: SentRef, message: OutgoingMessage, draft: bool = False) -> SentRef:
        return self._write(message, "drafts" if draft else "sent", in_reply_to=ref.message_id,
                           conversation=ref.conversation_id)

    def find_replies(self, since: datetime, tracking_ids: list[str],
                     conversation_ids: list[str] | None = None) -> list[Reply]:
        if not self.incoming.exists():
            return []
        convs = set(conversation_ids or [])
        out: list[Reply] = []
        for p in sorted(self.incoming.glob("*.eml")):
            m = email.message_from_bytes(p.read_bytes(), policy=policy.default)
            subject = str(m.get("Subject", ""))
            conv = m.get("X-Conversation-ID")
            if not any(t in subject for t in tracking_ids) and conv not in convs:
                continue
            try:
                received = parsedate_to_datetime(m["Date"]).astimezone().replace(tzinfo=None)
            except (TypeError, ValueError):
                received = datetime.fromtimestamp(p.stat().st_mtime)
            if received < since:
                continue
            body_parts = []
            for part in m.walk():
                if part.get_content_maintype() == "multipart":
                    continue
                if part.get_content_type() in ("text/plain", "text/html"):
                    body_parts.append(part.get_content())
                elif part.get_content_type() == "message/delivery-status":
                    body_parts.append(part.as_string())
            out.append(Reply(
                received_at=received, sender=parseaddr(str(m.get("From", "")))[1].lower(), subject=subject,
                provider_ref=f"fake:{p.name}", conversation_id=conv, message_id=m.get("Message-ID"),
                in_reply_to=m.get("In-Reply-To"),
                headers="".join(f"{k}: {v}\n" for k, v in m.items()), body="\n".join(body_parts)[:20000],
            ))
        return out
