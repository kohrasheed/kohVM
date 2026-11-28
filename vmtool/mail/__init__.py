"""Mail providers behind one interface (see base.py)."""

from __future__ import annotations

from vmtool.config import Config
from vmtool.mail.base import MailError, MailProvider, OutgoingMessage, SentRef


def get_provider(cfg: Config) -> MailProvider:
    if cfg.mail.provider == "outlook":
        from vmtool.mail.outlook import OutlookComProvider

        return OutlookComProvider(account=cfg.mail.sending_account, mailbox=cfg.tracking.mailbox,
                                  max_items=cfg.tracking.max_scan_items)
    from vmtool.mail.fake import FakeProvider

    return FakeProvider(cfg.data_root / "outbox", sender_default=cfg.mail.sending_account or "vmtool@localhost")


__all__ = ["MailError", "MailProvider", "OutgoingMessage", "SentRef", "get_provider"]
