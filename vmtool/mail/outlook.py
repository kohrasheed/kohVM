"""OutlookComProvider: classic Outlook through COM (Windows only, needs pywin32).

Classic Outlook must be installed and signed in under the sending account.
"New Outlook" has no COM interface and will not work.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any, Callable

from vmtool.mail.base import MailError, MailProvider, OutgoingMessage, Reply, SentRef

log = logging.getLogger(__name__)

OL_MAIL_ITEM = 0
OL_FOLDER_SENT = 5
OL_FOLDER_INBOX = 6
PR_TRANSPORT_HEADERS = "http://schemas.microsoft.com/mapi/proptag/0x007D001F"
PR_INTERNET_MESSAGE_ID = "http://schemas.microsoft.com/mapi/proptag/0x1035001F"


NO_PROFILE = ("classic Outlook has no mail account on this PC, so it cannot send (starting it would only open its "
              "first-run setup and wait). Set up classic Outlook with the sending account - the 'new Outlook' cannot "
              "be automated - or run `vmtool setup` and choose test mode.")


ACCOUNT_MANAGER = "9375CFF0413111d3B88A00104B2A6676"  # where classic Outlook lists a profile's accounts
_MAIL_MARKERS = ("Email", "SMTP Email Address", "Identity Eid")


def _subkeys(winreg: Any, key: Any) -> list[str]:
    out, i = [], 0
    while True:
        try:
            out.append(winreg.EnumKey(key, i))
        except OSError:
            return out
        i += 1


def _decode(v: Any) -> str:
    if isinstance(v, bytes):
        return v.decode("utf-16-le", errors="ignore").rstrip("\x00")
    return str(v)


def classic_outlook_accounts() -> list[str] | None:
    """Mail accounts configured in classic Outlook for this user (any profile).

    None if this is not Windows. An empty list means classic Outlook would open its first-run
    setup instead of sending: a profile holding only the address book does not count.
    """
    try:
        import winreg
    except ImportError:
        return None
    found: list[str] = []
    for ver in ("16.0", "15.0"):
        base = rf"Software\Microsoft\Office\{ver}\Outlook\Profiles"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, base) as profiles:
                for prof in _subkeys(winreg, profiles):
                    try:
                        with winreg.OpenKey(profiles, rf"{prof}\{ACCOUNT_MANAGER}") as mgr:
                            for acc in _subkeys(winreg, mgr):
                                with winreg.OpenKey(mgr, acc) as a:
                                    values = {}
                                    j = 0
                                    while True:
                                        try:
                                            name, val, _ = winreg.EnumValue(a, j)
                                        except OSError:
                                            break
                                        values[name] = val
                                        j += 1
                                label = _decode(values.get("Account Name", acc))
                                if any(m in values for m in _MAIL_MARKERS) or "@" in label:
                                    found.append(label)
                    except OSError:
                        continue
        except OSError:
            continue
    return found


def _default_dispatch() -> Any:
    try:
        import pythoncom  # type: ignore[import-not-found]
        import win32com.client  # type: ignore[import-not-found]
    except ImportError as e:  # Linux, or pywin32 missing
        raise MailError("Outlook provider needs Windows and pywin32 (pip install .[windows])") from e
    if classic_outlook_accounts() == []:
        raise MailError(NO_PROFILE)  # never launch Outlook into its setup wizard
    pythoncom.CoInitialize()
    try:
        return win32com.client.Dispatch("Outlook.Application")
    except Exception as e:  # noqa: BLE001
        raise MailError(f"cannot start classic Outlook via COM ({e}). Is classic Outlook installed and set up?") from e


def _get(obj: Any, name: str, default: Any = None) -> Any:
    try:
        return getattr(obj, name)
    except Exception:  # noqa: BLE001 - COM raises on missing properties (e.g. ReportItem)
        return default


def _naive(dt: Any) -> datetime | None:
    if dt is None:
        return None
    # pywin32 returns Outlook local times tagged with a tzinfo; keep the wall-clock value.
    return datetime(dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)


def _merge_html(ours: str, quoted: str) -> str:
    """Put our body above the quoted thread Outlook built for the reply."""
    if not quoted:
        return ours
    inner = re.search(r"<body[^>]*>(.*)</body>", ours, re.S | re.I)
    ours_inner = inner.group(1) if inner else ours
    m = re.search(r"<body[^>]*>", quoted, re.I)
    if not m:
        return ours_inner + quoted
    return quoted[: m.end()] + ours_inner + quoted[m.end():]


class OutlookComProvider(MailProvider):
    name = "outlook"

    def __init__(self, dispatch: Callable[[], Any] = _default_dispatch, account: str | None = None,
                 mailbox: str | None = None, max_items: int = 5000):
        self._dispatch = dispatch
        self._app: Any = None
        self._failed: str | None = None  # connection failure: later calls fail at once, no relaunch
        self.account = account  # sending account SMTP (also where Sent Items are searched)
        self.mailbox = mailbox  # store display name to scan for replies (shared mailbox)
        self.max_items = max_items

    @property
    def app(self) -> Any:
        if self._failed:
            raise MailError(self._failed)
        if self._app is None:
            try:
                self._app = self._dispatch()
            except MailError as e:
                self._failed = str(e)
                raise
        return self._app

    @property
    def ns(self) -> Any:
        return self.app.GetNamespace("MAPI")

    def _account(self, smtp: str) -> Any:
        accounts = self.ns.Accounts
        for i in range(1, accounts.Count + 1):
            acc = accounts.Item(i)
            if str(acc.SmtpAddress).lower() == smtp.lower():
                return acc
        raise MailError(f"Outlook has no account '{smtp}' (mail.sending_account)")

    def _folder(self, folder_id: int, use_mailbox: bool) -> Any:
        if use_mailbox and self.mailbox:
            stores = self.ns.Stores
            for i in range(1, stores.Count + 1):
                st = stores.Item(i)
                if str(st.DisplayName).lower() == self.mailbox.lower():
                    return st.GetDefaultFolder(folder_id)
            raise MailError(f"Outlook has no mailbox '{self.mailbox}' (tracking.mailbox)")
        if self.account:
            return self._account(self.account).DeliveryStore.GetDefaultFolder(folder_id)
        return self.ns.GetDefaultFolder(folder_id)

    # --- outgoing -------------------------------------------------------------
    def _fill(self, item: Any, m: OutgoingMessage) -> None:
        if not m.to:
            raise MailError("message has no recipients")
        item.To = "; ".join(m.to)
        item.CC = "; ".join(m.cc)
        item.BCC = "; ".join(m.bcc)
        item.Subject = m.subject
        if m.sender:
            item.SendUsingAccount = self._account(m.sender)
        if m.on_behalf_of:
            item.SentOnBehalfOfName = m.on_behalf_of
        for path in m.attachments:
            item.Attachments.Add(str(path.resolve()))

    def _build(self, m: OutgoingMessage) -> Any:
        item = self.app.CreateItem(OL_MAIL_ITEM)
        self._fill(item, m)
        item.HTMLBody = m.html_body
        item.Save()  # assigns EntryID and ConversationID
        return item

    def create_draft(self, message: OutgoingMessage) -> SentRef:
        item = self._build(message)
        return SentRef(provider_ref=str(item.EntryID), conversation_id=str(item.ConversationID))

    def send(self, message: OutgoingMessage) -> SentRef:
        item = self._build(message)
        ref = SentRef(provider_ref=str(item.EntryID), conversation_id=str(item.ConversationID))
        # Outlook may show a security prompt here unless programmatic access is allowed by policy.
        item.Send()
        return ref

    def _find_sent(self, ref: SentRef, tracking_id: str) -> Any:
        folder = self._folder(OL_FOLDER_SENT, use_mailbox=False)
        items = folder.Items
        items.Sort("[SentOn]", True)
        item, n = items.GetFirst(), 0
        while item is not None and n < self.max_items:
            n += 1
            if (ref.conversation_id and str(_get(item, "ConversationID", "")) == ref.conversation_id
                    and tracking_id in str(_get(item, "Subject", ""))):
                return item
            item = items.GetNext()
        return None

    def reply_in_thread(self, ref: SentRef, message: OutgoingMessage, draft: bool = False) -> SentRef:
        orig = self._find_sent(ref, message.tracking_id)
        if orig is not None:
            item = orig.ReplyAll()
            quoted = str(_get(item, "HTMLBody", "") or "")
        else:
            log.warning("original of %s not found in Sent Items; sending reminder as a new message", message.tracking_id)
            item, quoted = self.app.CreateItem(OL_MAIL_ITEM), ""
        self._fill(item, message)  # recipients always set explicitly, never inherited from Reply All
        item.HTMLBody = _merge_html(message.html_body, quoted)
        item.Save()
        out = SentRef(provider_ref=str(item.EntryID), conversation_id=str(item.ConversationID))
        if not draft:
            item.Send()
        return out

    # --- incoming -------------------------------------------------------------
    def _sender(self, item: Any) -> str:
        if str(_get(item, "SenderEmailType", "")) == "EX":
            try:
                return str(item.Sender.GetExchangeUser().PrimarySmtpAddress).lower()
            except Exception:  # noqa: BLE001
                pass
        return str(_get(item, "SenderEmailAddress", "") or "").lower()

    def _prop(self, item: Any, tag: str) -> str:
        try:
            return str(item.PropertyAccessor.GetProperty(tag) or "")
        except Exception:  # noqa: BLE001
            return ""

    def find_replies(self, since: datetime, tracking_ids: list[str],
                     conversation_ids: list[str] | None = None) -> list[Reply]:
        convs = set(conversation_ids or [])
        folder = self._folder(OL_FOLDER_INBOX, use_mailbox=True)
        items = folder.Items
        items.Sort("[ReceivedTime]", True)
        out: list[Reply] = []
        item, n = items.GetFirst(), 0
        while item is not None and n < self.max_items:
            n += 1
            received = _naive(_get(item, "ReceivedTime")) or _naive(_get(item, "CreationTime"))
            if received and received < since:
                break  # sorted newest first
            subject = str(_get(item, "Subject", "") or "")
            conv = _get(item, "ConversationID")
            if any(t in subject for t in tracking_ids) or (conv and str(conv) in convs):
                out.append(Reply(
                    received_at=received or datetime.now(), sender=self._sender(item), subject=subject,
                    provider_ref=f"outlook:{_get(item, 'EntryID', '')}", conversation_id=str(conv) if conv else None,
                    message_id=self._prop(item, PR_INTERNET_MESSAGE_ID) or None,
                    headers=self._prop(item, PR_TRANSPORT_HEADERS), message_class=str(_get(item, "MessageClass", "")),
                    body=str(_get(item, "Body", "") or "")[:20000],
                ))
            item = items.GetNext()
        return out
