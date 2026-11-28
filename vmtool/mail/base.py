"""Mail provider interface. Core code only talks to this, never to Outlook directly."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path


@dataclass
class OutgoingMessage:
    to: list[str]
    subject: str
    html_body: str
    cc: list[str] = field(default_factory=list)
    bcc: list[str] = field(default_factory=list)
    attachments: list[Path] = field(default_factory=list)
    tracking_id: str = ""
    sender: str | None = None  # account SMTP address to send from (None = default account)
    on_behalf_of: str | None = None  # shared mailbox (Send As / Send on Behalf permission needed)


@dataclass
class SentRef:
    provider_ref: str | None = None  # provider's own item id (Outlook EntryID, file path for Fake)
    message_id: str | None = None  # RFC 5322 Message-ID when known
    conversation_id: str | None = None  # Outlook ConversationID / thread key


@dataclass
class Reply:
    """A message found in the mailbox that may relate to something we sent.

    Providers fill in what they can see; core classifies it (reply / auto-reply / bounce).
    `body` is only used to find bounced addresses in delivery reports and is never stored.
    """

    received_at: datetime  # naive local time
    sender: str
    subject: str
    provider_ref: str  # stable id for de-duplication across scans
    conversation_id: str | None = None
    message_id: str | None = None
    in_reply_to: str | None = None
    headers: str = ""  # raw transport headers, when available
    message_class: str = ""  # Outlook MessageClass (e.g. REPORT.IPM.Note.NDR)
    body: str = ""


class MailError(Exception):
    pass


class MailProvider(ABC):
    name: str = "base"

    @abstractmethod
    def create_draft(self, message: OutgoingMessage) -> SentRef: ...

    @abstractmethod
    def send(self, message: OutgoingMessage) -> SentRef: ...

    @abstractmethod
    def find_replies(self, since: datetime, tracking_ids: list[str],
                     conversation_ids: list[str] | None = None) -> list[Reply]:
        """Messages received since `since` whose subject has a tracking ID or whose conversation matches."""

    @abstractmethod
    def reply_in_thread(self, ref: SentRef, message: OutgoingMessage, draft: bool = False) -> SentRef:
        """Reply in the thread of a message we sent (reminders). draft=True saves without sending."""
