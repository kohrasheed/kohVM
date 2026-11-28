"""Phase 2: e-mail. Only FakeProvider and a fake COM object are used; no real mailbox is touched."""

from __future__ import annotations

import email
from email import policy
from pathlib import Path

import pytest
from sqlalchemy import select

from vmtool.config import Config, MailConfig, PathsConfig
from vmtool.core import errors
from vmtool.core.outbound import SendRefused, queue_group_messages, sha256_file
from vmtool.core.pipeline import EXIT_ERROR, EXIT_HARD_STOP, EXIT_OK, RunOptions, run_pipeline
from vmtool.devtools import synthetic
from vmtool.mail.base import MailError, OutgoingMessage
from vmtool.mail.dispatch import dispatch
from vmtool.mail.outlook import OutlookComProvider
from vmtool.store import repo
from vmtool.store.db import make_session_factory
from vmtool.store.models import Cycle, Finding, OutboundMessage, SupportGroup

VM = "vm-team@example.com"


def _cfg(tmp_path: Path, **mail) -> Config:
    m = {"vm_team_alert": [VM], "cc": [VM], **mail}
    return Config(paths=PathsConfig(data_root=tmp_path / "data"), mail=MailConfig(**m))


def _emls(cfg: Config, folder: str) -> list[email.message.EmailMessage]:
    d = cfg.data_root / "outbox" / folder
    return [email.message_from_bytes(p.read_bytes(), policy=policy.default) for p in sorted(d.glob("*.eml"))] if d.exists() else []


def _group_mails(msgs):
    return [m for m in msgs if not m["Subject"].split("]")[0].endswith(("REPORT", "ALERT"))]


def _run(cfg: Config, path: Path, **kw):
    return run_pipeline(path, cfg, RunOptions(send=True, **kw))


@pytest.fixture
def run_files(tmp_path: Path, syn):
    return synthetic.write_master(tmp_path / "in" / "m.xlsx", syn.rows)


def test_dry_run_one_draft_per_group(tmp_path: Path, run_files: Path):
    cfg = _cfg(tmp_path)
    res = _run(cfg, run_files)
    assert res.exit_code == EXIT_OK, res.message
    assert not _emls(cfg, "sent")
    drafts = _group_mails(_emls(cfg, "drafts"))
    groups_with_mail = [g for g in res.report.groups if g.emailable]
    assert len(drafts) == len(groups_with_mail) == 11

    with make_session_factory(cfg)() as s:
        for m in drafts:
            tid = m["X-VM-Tracking-ID"]
            assert m["Subject"].startswith(tid) and tid.startswith(f"[VM-{res.cycle_id}-")
            code = tid.rsplit("-", 1)[1].rstrip("]")
            line = next(g for g in res.report.groups if g.code == code)
            # Recipients are exactly the owners of that group's e-mailed rows.
            gkey = s.scalars(select(SupportGroup.key).where(SupportGroup.code == code)).one()
            rows = s.scalars(select(Finding).where(Finding.cycle_id == res.cycle_id, Finding.emailable.is_(True),
                                                   Finding.group_key == gkey)).all()
            owners = {a for f in rows for a in f.owner_emails.split("; ")}
            to = {a.strip() for a in m["To"].split(",")}
            assert to == set(line.recipients) == owners
            assert m["Cc"] == VM
            att = [p for p in m.iter_attachments()]
            assert len(att) == 1 and att[0].get_filename() == Path(line.file).name
            assert att[0].get_content() == (res.cycle_dir / line.file).read_bytes()
            assert (res.cycle_dir / "groups" / line.slug / "email.html").is_file()
        msgs = s.scalars(select(OutboundMessage).where(OutboundMessage.kind == "initial")).all()
        assert {m.status for m in msgs} == {"drafted"} and all(m.dry_run for m in msgs)
        assert all(m.attachments[0]["sha256"] == sha256_file(Path(m.attachments[0]["path"])) for m in msgs)


def test_held_owners_never_receive_mail(tmp_path: Path, run_files: Path, syn):
    cfg = _cfg(tmp_path)
    res = _run(cfg, run_files)
    held_mails = {str(h["owner_mail"]).lower() for h in res.report.held_rows if h["owner_mail"]}
    # Held owners may still own other, valid rows; only those whose every row is held must be absent.
    valid_owner_mails = {a for g in res.report.groups for a in g.recipients}
    only_held = held_mails - valid_owner_mails
    for m in _emls(cfg, "drafts"):
        assert not ({a.strip() for a in m["To"].split(",")} & only_held)


def test_run_report_to_vm_team(tmp_path: Path, run_files: Path):
    cfg = _cfg(tmp_path)
    res = _run(cfg, run_files)
    rep = [m for m in _emls(cfg, "drafts") if "-REPORT]" in m["Subject"]]
    assert len(rep) == 1 and rep[0]["To"] == VM
    assert [a.get_filename() for a in rep[0].iter_attachments()] == ["run_report.xlsx"]
    assert "E-mails" in load_sheetnames(res.cycle_dir / "run_report.xlsx")


def load_sheetnames(p: Path) -> list[str]:
    from openpyxl import load_workbook

    return load_workbook(p, read_only=True).sheetnames


def test_hard_stop_alerts_vm_team_and_sends_nothing(tmp_path: Path):
    cfg = _cfg(tmp_path)
    rows = [dict(r) for r in synthetic.SAMPLE_ROWS]
    for r in rows[:3]:
        r["owner"] = None
    f = synthetic.write_master(tmp_path / "bad.xlsx", rows)
    res = _run(cfg, f)
    assert res.exit_code == EXIT_HARD_STOP
    msgs = _emls(cfg, "drafts")
    assert len(msgs) == 1 and "-ALERT]" in msgs[0]["Subject"] and "HARD STOP" in msgs[0]["Subject"]
    assert msgs[0]["To"] == VM


def test_no_double_send_and_force(tmp_path: Path, run_files: Path):
    cfg = _cfg(tmp_path)
    res = _run(cfg, run_files)
    with make_session_factory(cfg)() as s:
        again = queue_group_messages(s, cfg, res.cycle_id, dry_run=True)
        assert all(o.status == "skipped" and "draft already created" in o.note for o in again)
        forced = queue_group_messages(s, cfg, res.cycle_id, dry_run=True, force=True, selectors=["WINST"])
        assert [o.status for o in forced] == ["queued"]
        s.commit()
        dispatch(s, cfg)
        # Nothing in the queue for WINST twice: a queued row blocks another queue attempt.
    real = _cfg(tmp_path, dry_run=False)
    with make_session_factory(real)() as s:
        q = queue_group_messages(s, real, res.cycle_id, dry_run=False, selectors=["WINST"])
        s.commit()
        dispatch(s, real)
        assert [o.status for o in q] == ["queued"]
        again = queue_group_messages(s, real, res.cycle_id, dry_run=False, selectors=["WINST"])
        assert again[0].status == "skipped" and "already sent" in again[0].note
    assert len(_emls(cfg, "sent")) == 1


def test_real_send_refused_while_config_dry_run(tmp_path: Path, run_files: Path):
    cfg = _cfg(tmp_path)
    res = run_pipeline(run_files, cfg, RunOptions(send=True, dry_run=False))
    assert res.exit_code == EXIT_ERROR and "mail.dry_run" in res.message
    assert res.cycle_id is None  # refused before a cycle was opened
    with make_session_factory(cfg)() as s:
        with pytest.raises(SendRefused):
            queue_group_messages(s, cfg, "x", dry_run=False)


def test_real_send_single_group(tmp_path: Path, run_files: Path):
    cfg = _cfg(tmp_path, dry_run=False)
    res = _run(cfg, run_files, groups=["Windows Server Team"])
    assert res.exit_code == EXIT_OK, res.message
    sent = _group_mails(_emls(cfg, "sent"))
    assert len(sent) == 1 and "-WINST]" in sent[0]["Subject"]
    assert [m["status"] for m in res.report.sends] == ["sent"]


def test_test_redirect(tmp_path: Path, run_files: Path):
    cfg = _cfg(tmp_path, test_redirect="me@example.com")
    _run(cfg, run_files)
    for m in _emls(cfg, "drafts"):
        assert m["To"] == "me@example.com" and m["Cc"] is None
    body = _group_mails(_emls(cfg, "drafts"))[0].get_body(("html",)).get_content()
    assert "TEST SEND" in body and "Intended recipients" in body


def test_allowed_domains(tmp_path: Path):
    rows = [dict(r) for r in synthetic.SAMPLE_ROWS]
    rows[0]["owner_mail"] = "outsider@elsewhere.org"
    f = synthetic.write_master(tmp_path / "d.xlsx", rows)
    cfg = _cfg(tmp_path, allowed_domains=["example.com"])
    res = _run(cfg, f)
    web = next(m for m in res.report.sends if m["group"] == "Web Hosting")
    assert "outsider@elsewhere.org" not in web["recipients"] and "dropped by allowed_domains" in web["note"]


def test_changed_attachment_fails_not_sent(tmp_path: Path, run_files: Path):
    cfg = _cfg(tmp_path, dispatch="agent")
    res = _run(cfg, run_files)
    assert "waiting for mail agent" in res.report.send
    line = next(g for g in res.report.groups if g.code == "WINST")
    (res.cycle_dir / line.file).write_bytes(b"tampered")
    with make_session_factory(cfg)() as s:
        done = {m.tracking_id: m.status for m in dispatch(s, cfg)}
    assert done[f"[VM-{res.cycle_id}-WINST]"] == "failed"
    assert sum(1 for v in done.values() if v == "drafted") == len(done) - 1


def test_duplicate_blocked_after_crash_with_sent_mail(tmp_path: Path, sample_file: Path):
    cfg = _cfg(tmp_path, dry_run=False)
    from vmtool.core.pipeline import sha256

    with make_session_factory(cfg)() as s:
        s.add(Cycle(id="20260101-01", created_at=repo.now(), status="running", source_filename="x.xlsx",
                    file_hash=sha256(sample_file.read_bytes()), dry_run=False, options={}, summary={}))
        s.add(OutboundMessage(cycle_id="20260101-01", kind="initial", tracking_id="t", subject="s", to_addrs=["a@b.cc"],
                              body_path="x", dry_run=False, status="sent", created_at=repo.now()))
        s.commit()
    res = _run(cfg, sample_file)
    assert res.exit_code == EXIT_HARD_STOP and res.report.hard_stop_code == errors.DUPLICATE_FILE


# --- Outlook provider against a fake COM object ---------------------------------

class _Attachments:
    def __init__(self):
        self.added = []

    def Add(self, path):
        self.added.append(path)


class _Item:
    def __init__(self):
        self.Attachments = _Attachments()
        self.saved = self.sent = False
        self.EntryID, self.ConversationID = "ENTRY1", "CONV1"
        self.SendUsingAccount = None

    def Save(self):
        self.saved = True

    def Send(self):
        self.sent = True


class _Account:
    def __init__(self, smtp):
        self.SmtpAddress = smtp


class _Accounts:
    def __init__(self, accs):
        self._a = accs
        self.Count = len(accs)

    def Item(self, i):
        return self._a[i - 1]


class _App:
    def __init__(self):
        self.items = []
        self.accounts = _Accounts([_Account("me@example.com"), _Account("vm@example.com")])

    def CreateItem(self, kind):
        assert kind == 0
        self.items.append(_Item())
        return self.items[-1]

    def GetNamespace(self, name):
        assert name == "MAPI"
        return type("NS", (), {"Accounts": self.accounts})()


def test_outlook_provider_draft_and_send(tmp_path: Path):
    app = _App()
    p = OutlookComProvider(dispatch=lambda: app)
    att = tmp_path / "a.xlsx"
    att.write_bytes(b"x")
    msg = OutgoingMessage(to=["a@example.com", "b@example.com"], cc=["c@example.com"], bcc=["d@example.com"],
                          subject="[VM-1-X] s", html_body="<p>hi</p>", attachments=[att], tracking_id="[VM-1-X]",
                          sender="VM@example.com", on_behalf_of="vm-shared@example.com")
    ref = p.create_draft(msg)
    item = app.items[0]
    assert item.To == "a@example.com; b@example.com" and item.CC == "c@example.com" and item.BCC == "d@example.com"
    assert item.HTMLBody == "<p>hi</p>" and item.Subject == "[VM-1-X] s"
    assert item.SendUsingAccount.SmtpAddress == "vm@example.com"
    assert item.SentOnBehalfOfName == "vm-shared@example.com"
    assert item.Attachments.added == [str(att.resolve())]
    assert item.saved and not item.sent and ref.conversation_id == "CONV1"
    p.send(msg)
    assert app.items[1].sent


def test_outlook_provider_unknown_account():
    p = OutlookComProvider(dispatch=lambda: _App())
    with pytest.raises(MailError):
        p.create_draft(OutgoingMessage(to=["a@example.com"], subject="s", html_body="b", sender="nobody@example.com"))
