"""Phase 3: reply tracking, auto-reply/bounce handling, reminders. FakeProvider / fake COM only."""

from __future__ import annotations

import email
import uuid
from datetime import date, datetime, timedelta
from email import policy
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from pathlib import Path

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from vmtool import jobs
from vmtool.config import Config, MailConfig, PathsConfig, RemindersConfig
from vmtool.core.classify import AUTO_REPLY, BOUNCE, REPLY, bounced_addresses, classify
from vmtool.core.pipeline import EXIT_OK, RunOptions, run_pipeline
from vmtool.core.tracking import add_working_days, group_states, working_days_between
from vmtool.devtools import synthetic
from vmtool.mail.base import OutgoingMessage, Reply, SentRef
from vmtool.mail.fake import FakeProvider
from vmtool.mail.outlook import OutlookComProvider, _merge_html
from vmtool.store.db import make_session_factory
from vmtool.store.models import Cycle, InboundMessage, OutboundMessage

VM = "vm-team@example.com"
SUN_THU = {6, 0, 1, 2, 3}  # Python weekday numbers


def _cfg(tmp_path: Path, **rem) -> Config:
    return Config(paths=PathsConfig(data_root=tmp_path / "data"),
                  mail=MailConfig(dry_run=False, cc=[VM], vm_team_alert=[VM]),
                  reminders=RemindersConfig(**rem))


def _provider(cfg: Config) -> FakeProvider:
    return FakeProvider(cfg.data_root / "outbox")


def _drop(cfg: Config, subject: str, sender: str, body: str = "Thanks, on it.", headers: dict | None = None,
          when: datetime | None = None, name: str | None = None) -> None:
    m = EmailMessage()
    m["From"] = sender
    m["To"] = "vmtool@localhost"
    m["Subject"] = subject
    m["Date"] = format_datetime((when or datetime.now()).astimezone())
    m["Message-ID"] = make_msgid()
    for k, v in (headers or {}).items():
        m[k] = v
    m.set_content(body)
    d = cfg.data_root / "outbox" / "incoming"
    d.mkdir(parents=True, exist_ok=True)
    # A unique name: two drops within one clock tick must not overwrite each other.
    (d / (name or f"{datetime.now():%H%M%S%f}-{uuid.uuid4().hex[:8]}.eml")).write_bytes(bytes(m))


@pytest.fixture
def sent(tmp_path: Path):
    """A completed cycle with real (fake-provider) sends to every group."""
    cfg = _cfg(tmp_path)
    f = synthetic.write_master(tmp_path / "in" / "s.xlsx", synthetic.SAMPLE_ROWS)
    res = run_pipeline(f, cfg, RunOptions(send=True))
    assert res.exit_code == EXIT_OK, res.message
    with make_session_factory(cfg)() as s:
        msgs = {m.tracking_id.rsplit("-", 1)[1].rstrip("]"): m for m in s.scalars(
            select(OutboundMessage).where(OutboundMessage.kind == "initial"))}
    return cfg, res, msgs


def _states(cfg: Config, cycle_id: str) -> dict[str, object]:
    with make_session_factory(cfg)() as s:
        return {st.code: st for st in group_states(s, cfg, cycle_id)}


def _backdate(cfg: Config, ids: list[int], days: int) -> None:
    with make_session_factory(cfg)() as s:
        for i in ids:
            m = s.get(OutboundMessage, i)
            m.processed_at = m.processed_at - timedelta(days=days)
        s.commit()


# --- reply / auto-reply / bounce ------------------------------------------------

def test_reply_flips_group_out_of_office_does_not(sent):
    cfg, res, msgs = sent
    web, lnx = msgs["WEBH"], msgs["LINP"]
    _drop(cfg, f"RE: {web.subject}", "nour.hamdan@example.com")
    _drop(cfg, f"Automatic reply: {lnx.subject}", "maya.rahman@example.com",
          body="I am out of the office until Monday.", headers={"Auto-Submitted": "auto-replied"})
    r = jobs.track(cfg, provider=_provider(cfg))
    assert r.scan.new == {REPLY: 1, AUTO_REPLY: 1}
    st = _states(cfg, res.cycle_id)
    assert st["WEBH"].state == "replied" and st["WEBH"].replied_by == "nour.hamdan@example.com"
    assert st["LINP"].state == "sent" and st["LINP"].auto_replies == 1
    assert st["NETO"].state == "sent"
    assert (cfg.cycles_dir / res.cycle_id / "tracking.html").is_file()
    # Scanning again finds nothing new.
    assert jobs.track(cfg, provider=_provider(cfg)).scan.new == {}


def test_conversation_fallback_and_ignored_senders(sent):
    cfg, res, msgs = sent
    win = msgs["WINST"]
    _drop(cfg, "subject edited by the user", "sara.khalil@example.com",
          headers={"X-Conversation-ID": win.conversation_id})
    _drop(cfg, f"RE: {msgs['NETO'].subject}", VM)  # VM team reply-all: not a group reply
    _drop(cfg, "unrelated mail", "someone@example.com")
    jobs.track(cfg, provider=_provider(cfg))
    st = _states(cfg, res.cycle_id)
    assert st["WINST"].state == "replied"
    assert st["NETO"].state == "sent"
    with make_session_factory(cfg)() as s:
        rows = s.scalars(select(InboundMessage)).all()
        assert [(r.kind, r.matched_by) for r in rows] == [(REPLY, "conversation")]


def test_bounce_recorded_and_excluded_from_reminder(sent):
    cfg, res, msgs = sent
    web = msgs["WEBH"]
    _drop(cfg, f"Undeliverable: {web.subject}", "MAILER-DAEMON@example.com",
          body="Delivery has failed to these recipients: samir.daher@example.com\nnot-ours@example.org")
    jobs.track(cfg, provider=_provider(cfg))
    st = _states(cfg, res.cycle_id)["WEBH"]
    assert st.state == "sent" and st.bounces == 1 and st.bounced == ["samir.daher@example.com"]
    _backdate(cfg, [web.id], 20)
    r = jobs.remind(cfg, provider=_provider(cfg))
    o = next(x for x in r.reminders if x.code == "WEBH")
    assert o.recipients == ["nour.hamdan@example.com"] and "bounced removed" in o.note
    with make_session_factory(cfg)() as s:
        c = s.get(Cycle, res.cycle_id)
        assert c.summary["tracking"]["bounced"] == ["samir.daher@example.com"]


# --- reminders ------------------------------------------------------------------

def test_no_reminder_before_delay(sent):
    cfg, res, msgs = sent
    r = jobs.remind(cfg, provider=_provider(cfg))
    assert r.reminders == []


def test_reminder_in_thread_after_delay(sent):
    cfg, res, msgs = sent
    _drop(cfg, f"RE: {msgs['WEBH'].subject}", "nour.hamdan@example.com")
    _backdate(cfg, [m.id for m in msgs.values()], 20)
    r = jobs.remind(cfg, provider=_provider(cfg))  # also scans: WEBH replied, so no reminder for it
    codes = {o.code for o in r.reminders if o.status == "queued"}
    assert "WEBH" not in codes and {"LINP", "NETO", "WINST"} <= codes
    assert set(r.final_status.values()) == {"sent"}

    sent_dir = cfg.data_root / "outbox" / "sent"
    rem = [email.message_from_bytes(p.read_bytes(), policy=policy.default) for p in sent_dir.glob("*.eml")]
    rem = [m for m in rem if m["In-Reply-To"]]
    win = msgs["WINST"]
    m = next(x for x in rem if x["X-VM-Tracking-ID"] == win.tracking_id)
    assert m["In-Reply-To"] == win.message_id
    assert m["Subject"] == f"RE: {win.subject}" and win.tracking_id in m["Subject"]
    assert m["X-Conversation-ID"] == win.conversation_id
    assert {a.strip() for a in m["To"].split(",")} == set(win.to_addrs)
    assert "Reminder 1 of 2" in m.get_body(("html",)).get_content()
    assert [a.get_filename() for a in m.iter_attachments()] == [Path(win.attachments[0]["path"]).name]

    # A reply to the reminder also counts.
    _drop(cfg, m["Subject"], "sara.khalil@example.com")
    jobs.track(cfg, provider=_provider(cfg))
    assert _states(cfg, res.cycle_id)["WINST"].state == "replied"


def test_max_reminders_and_escalation(tmp_path: Path):
    cfg = _cfg(tmp_path, max_reminders=2, escalation_cc=["boss@example.com"], escalation_from_reminder=2)
    f = synthetic.write_master(tmp_path / "s.xlsx", synthetic.SAMPLE_ROWS)
    res = run_pipeline(f, cfg, RunOptions(send=True, groups=["WINST"]))
    p = _provider(cfg)

    def step():
        with make_session_factory(cfg)() as s:
            ids = [m.id for m in s.scalars(select(OutboundMessage).where(
                OutboundMessage.group_key == "windows server team", OutboundMessage.status == "sent"))]
        _backdate(cfg, ids, 20)
        return jobs.remind(cfg, provider=p)

    r1 = step()
    assert [o.note for o in r1.reminders] == ["reminder 1 of 2"]
    r2 = step()
    assert [o.note for o in r2.reminders] == ["reminder 2 of 2"]
    with make_session_factory(cfg)() as s:
        rems = s.scalars(select(OutboundMessage).where(OutboundMessage.kind == "reminder")
                         .order_by(OutboundMessage.reminder_no)).all()
        assert "boss@example.com" not in rems[0].cc_addrs and "boss@example.com" in rems[1].cc_addrs
    r3 = step()
    assert r3.reminders == []
    assert _states(cfg, res.cycle_id)["WINST"].state == "no reply (max reminders)"


def test_dry_run_reminder_is_a_draft_once(sent):
    cfg, res, msgs = sent
    _backdate(cfg, [msgs["WINST"].id], 20)
    r = jobs.remind(cfg, dry_run=True, provider=_provider(cfg), cycle_id=res.cycle_id)
    win = next(o for o in r.reminders if o.code == "WINST")
    assert r.final_status[win.message_id] == "drafted"
    again = jobs.remind(cfg, dry_run=True, provider=_provider(cfg))
    assert next(o for o in again.reminders if o.code == "WINST").note == "reminder 1 draft already created"
    # Drafts don't count as sent reminders.
    assert _states(cfg, res.cycle_id)["WINST"].reminders_sent == 0


def test_drafted_initial_is_not_tracked_or_reminded(tmp_path: Path):
    cfg = Config(paths=PathsConfig(data_root=tmp_path / "data"))  # dry run
    f = synthetic.write_master(tmp_path / "s.xlsx", synthetic.SAMPLE_ROWS)
    res = run_pipeline(f, cfg, RunOptions(send=True))
    assert {st.state for st in _states(cfg, res.cycle_id).values()} == {"draft only"}
    assert jobs.remind(cfg, provider=_provider(cfg), today=date.today() + timedelta(days=30)).reminders == []


def test_next_cycle_closes_previous(sent, tmp_path: Path):
    cfg, res, msgs = sent
    rows = [dict(r) for r in synthetic.SAMPLE_ROWS]
    rows[0]["status"] = "Resolved"
    f = synthetic.write_master(tmp_path / "next.xlsx", rows)
    res2 = run_pipeline(f, cfg, RunOptions(send=True))
    assert res2.exit_code == EXIT_OK
    with make_session_factory(cfg)() as s:
        assert s.get(Cycle, res.cycle_id).status == "closed"
    _drop(cfg, f"RE: {msgs['NETO'].subject}", "omar.haddad@example.com")
    jobs.track(cfg, provider=_provider(cfg))  # only the open cycle is tracked
    assert _states(cfg, res.cycle_id)["NETO"].state == "sent"


# --- pure helpers -------------------------------------------------------------------

def test_working_days_sun_thu():
    thu = date(2026, 11, 26)  # Thursday
    assert working_days_between(thu, thu + timedelta(days=3), SUN_THU) == 1  # Fri, Sat off; Sun on
    assert add_working_days(thu, 5, SUN_THU) == date(2026, 12, 3)  # Sun..Thu
    assert add_working_days(date(2026, 11, 22), 1, SUN_THU) == date(2026, 11, 23)


def _r(subject="RE: [VM-20261128-01-WEBH] x", sender="a@example.com", headers="", mc="", body=""):
    return Reply(received_at=datetime.now(), sender=sender, subject=subject, provider_ref="x",
                 headers=headers, message_class=mc, body=body)


@pytest.mark.parametrize("reply,kind", [
    (_r(), REPLY),
    (_r(subject="AW: [VM-20261128-01-WEBH] x"), REPLY),
    (_r(mc="IPM.Note.Rules.OofTemplate.Microsoft"), AUTO_REPLY),
    (_r(subject="Automatic reply: [VM-1] x"), AUTO_REPLY),
    (_r(subject="Out of Office: [VM-1] x"), AUTO_REPLY),
    (_r(headers="Auto-Submitted: auto-replied\n"), AUTO_REPLY),
    (_r(headers="Auto-Submitted: no\n"), REPLY),
    (_r(headers="X-Autoreply: yes\n"), AUTO_REPLY),
    (_r(mc="REPORT.IPM.Note.IPNRN"), AUTO_REPLY),
    (_r(mc="REPORT.IPM.Note.NDR"), BOUNCE),
    (_r(sender="postmaster@example.com"), BOUNCE),
    (_r(subject="Undeliverable: [VM-1] x"), BOUNCE),
    (_r(headers='Content-Type: multipart/report; report-type=delivery-status; boundary="b"\n'), BOUNCE),
])
def test_classify(reply, kind):
    assert classify(reply) == kind


def test_bounced_addresses_only_ours():
    r = _r(body="Final-Recipient: rfc822; a@example.com\nAlso see c@other.org and B@example.com.")
    assert bounced_addresses(r, ["a@example.com", "b@example.com"]) == ["a@example.com", "b@example.com"]


def test_merge_html():
    out = _merge_html("<html><body><p>ours</p></body></html>", "<html><head></head><body lang=en><p>quoted</p></body></html>")
    assert out.index("ours") < out.index("quoted") and out.count("<body") == 1


# --- Outlook with a fake COM object -------------------------------------------------

class _Items(list):
    def Sort(self, *_):
        pass

    def GetFirst(self):
        self._i = 0
        return self[0] if self else None

    def GetNext(self):
        self._i += 1
        return self[self._i] if self._i < len(self) else None


class _Mail:
    def __init__(self, **kw):
        self.__dict__.update(kw)
        self.Attachments = type("A", (), {"Add": lambda self, p: None})()
        self.saved = self.sent = False

    def Save(self):
        self.saved = True

    def Send(self):
        self.sent = True

    def ReplyAll(self):
        r = _Mail(EntryID="R1", ConversationID=self.ConversationID, HTMLBody="<html><body><p>quoted original</p></body></html>",
                  To="whoever@else.com", CC="", BCC="")
        self.replies = getattr(self, "replies", []) + [r]
        return r


class _Folder:
    def __init__(self, items):
        self.Items = _Items(items)


class _NS:
    def __init__(self, inbox, sent):
        self.inbox, self.sent = inbox, sent

    def GetDefaultFolder(self, n):
        return {6: self.inbox, 5: self.sent}[n]


class _App:
    def __init__(self, inbox, sent):
        self.ns = _NS(inbox, sent)

    def GetNamespace(self, _):
        return self.ns

    def CreateItem(self, _):
        return _Mail(EntryID="N1", ConversationID="NEW")


def test_outlook_find_replies_and_reply_in_thread():
    now = datetime.now()
    inbox = _Folder([
        _Mail(ReceivedTime=now, Subject="RE: [VM-20261128-01-WEBH] x", SenderEmailType="SMTP",
              SenderEmailAddress="Nour.Hamdan@example.com", EntryID="E1", ConversationID="C1",
              MessageClass="IPM.Note", Body="ok"),
        _Mail(ReceivedTime=now, Subject="other", SenderEmailType="SMTP", SenderEmailAddress="x@example.com",
              EntryID="E2", ConversationID="C1", MessageClass="IPM.Note.Rules.OofTemplate.Microsoft", Body=""),
        _Mail(ReceivedTime=now - timedelta(days=60), Subject="RE: [VM-20261128-01-WEBH] old", EntryID="E3",
              ConversationID="C9", MessageClass="IPM.Note"),
    ])
    original = _Mail(Subject="[VM-20261128-01-WEBH] Vulnerability findings", ConversationID="C1", EntryID="S1")
    app = _App(inbox, _Folder([original]))
    p = OutlookComProvider(dispatch=lambda: app)
    found = p.find_replies(now - timedelta(days=1), ["[VM-20261128-01-WEBH]"], ["C1"])
    assert [(r.provider_ref, r.sender) for r in found] == [("outlook:E1", "nour.hamdan@example.com"),
                                                          ("outlook:E2", "x@example.com")]
    assert classify(found[1]) == AUTO_REPLY

    msg = OutgoingMessage(to=["nour.hamdan@example.com"], cc=[VM], subject="RE: [VM-20261128-01-WEBH] Vulnerability findings",
                          html_body="<html><body><p>Reminder 1</p></body></html>", tracking_id="[VM-20261128-01-WEBH]")
    ref = p.reply_in_thread(SentRef(conversation_id="C1"), msg)
    r = original.replies[0]
    assert r.To == "nour.hamdan@example.com" and r.CC == VM  # explicit, not inherited from Reply All
    assert r.HTMLBody.index("Reminder 1") < r.HTMLBody.index("quoted original")
    assert r.sent and ref.conversation_id == "C1"
    p.reply_in_thread(SentRef(conversation_id="C1"), msg, draft=True)
    assert original.replies[1].saved and not original.replies[1].sent


# --- CLI ----------------------------------------------------------------------------

def test_cli_track_remind_close(sent, tmp_path: Path):
    cfg, res, msgs = sent
    p = tmp_path / "c.yaml"
    p.write_text(f"paths:\n  data_root: '{cfg.data_root.as_posix()}'\nmail:\n  dry_run: false\n  cc: [{VM}]\n", encoding="utf-8")
    _drop(cfg, f"RE: {msgs['WEBH'].subject}", "nour.hamdan@example.com")
    r = CliRunner().invoke(app_cli(), ["-c", str(p), "track"])
    assert r.exit_code == 0, r.output
    assert "1 reply" in r.output and "replied" in r.output
    r = CliRunner().invoke(app_cli(), ["-c", str(p), "remind"])
    assert r.exit_code == 0 and "no reminders due" in r.output
    r = CliRunner().invoke(app_cli(), ["-c", str(p), "close", "--cycle", res.cycle_id])
    assert r.exit_code == 0
    r = CliRunner().invoke(app_cli(), ["-c", str(p), "close", "--cycle", res.cycle_id])
    assert r.exit_code == 1


def app_cli():
    from vmtool.cli.main import app

    return app
