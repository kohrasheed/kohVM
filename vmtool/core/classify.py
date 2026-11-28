"""Classify inbound mail as reply, auto-reply or bounce. Rule-based; reply content is never read.

Signals, strongest first:
  bounce:      Outlook NDR message class, DSN content type, mailer-daemon/postmaster sender, NDR subject
  auto_reply:  Outlook OOF/rule template class, Auto-Submitted / X-Autoreply / Precedence headers,
               read receipts, automatic-reply subject prefixes (several languages)
  reply:       everything else
"""

from __future__ import annotations

import re
from email.parser import HeaderParser

from vmtool.mail.base import Reply

REPLY = "reply"
AUTO_REPLY = "auto_reply"
BOUNCE = "bounce"

_BOUNCE_SENDERS = re.compile(r"^(mailer-daemon|postmaster|microsoftexchange[0-9a-f]*|mail ?delivery)", re.I)
_BOUNCE_SUBJECT = re.compile(
    r"^\s*(undeliverable|undelivered mail|delivery status notification \(failure\)|delivery has failed|"
    r"mail delivery failed|returned mail|failure notice|non remis|unzustellbar|no se puede entregar)", re.I)
_AUTO_SUBJECT = re.compile(
    r"^\s*(automatic reply|auto(matic)?[ -]?response|auto:|autoreply|auto-reply|out of (the )?office|"
    r"r[ée]ponse automatique|automatische antwort|respuesta autom[aá]tica|risposta automatica|"
    r"absence|abwesend|read:|gelesen:|lu :)", re.I)
_EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_DSN_RCPT = re.compile(r"^(?:final|original)-recipient:\s*rfc822;\s*<?([^>\s]+)>?", re.I | re.M)


def _headers(raw: str) -> dict[str, str]:
    if not raw:
        return {}
    msg = HeaderParser().parsestr(raw, headersonly=True)
    return {k.lower(): str(v) for k, v in msg.items()}


def classify(r: Reply) -> str:
    mc = (r.message_class or "").upper()
    h = _headers(r.headers)
    sender_local = (r.sender or "").split("@")[0]
    ctype = h.get("content-type", "").lower()

    if mc.startswith("REPORT.") and ".NDR" in mc:
        return BOUNCE
    if "multipart/report" in ctype and "delivery-status" in ctype:
        return BOUNCE
    if _BOUNCE_SENDERS.match(sender_local) or _BOUNCE_SUBJECT.match(r.subject or ""):
        return BOUNCE

    if mc.startswith("IPM.NOTE.RULES.OOFTEMPLATE") or mc.startswith("IPM.NOTE.RULES.REPLYTEMPLATE"):
        return AUTO_REPLY
    if mc.startswith("REPORT."):  # read / delivery receipts (IPNRN, DR, ...)
        return AUTO_REPLY
    auto = h.get("auto-submitted", "").lower()
    if auto and auto != "no":
        return AUTO_REPLY
    if "x-autoreply" in h or "x-autorespond" in h:
        return AUTO_REPLY
    if h.get("precedence", "").lower() in ("auto_reply", "bulk", "junk"):
        return AUTO_REPLY
    if _AUTO_SUBJECT.match(r.subject or ""):
        return AUTO_REPLY
    return REPLY


def bounced_addresses(r: Reply, candidates: list[str]) -> list[str]:
    """Addresses from a delivery report that are among the recipients we actually mailed."""
    wanted = {c.lower() for c in candidates}
    found: list[str] = []
    for a in _DSN_RCPT.findall(r.body or "") + _EMAIL.findall(r.body or ""):
        a = a.lower().rstrip(".")
        if a in wanted and a not in found:
            found.append(a)
    return found
