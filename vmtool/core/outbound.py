"""Build and queue outgoing e-mail. No mail I/O here: rows go into outbound_messages as
'queued' and a dispatcher (vmtool.mail.dispatch) turns them into drafts or sent mail.

Recipients only ever come from the stored findings (sheet), group mailbox column (sheet),
or config (cc/bcc/vm_team_alert/test_redirect).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import select
from sqlalchemy.orm import Session

from vmtool.config import Config
from vmtool.core.text import norm_key, parse_emails
from vmtool.store import repo
from vmtool.store.models import Cycle, Finding, OutboundMessage, SupportGroup

BUILTIN_TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
ACTIVE = ("queued", "drafted", "sent")


class SendRefused(Exception):
    """Configuration does not allow this send (e.g. real send while mail.dry_run is true)."""


@dataclass
class QueueOutcome:
    group: str
    code: str | None
    status: str  # queued | skipped
    note: str = ""
    message_id: int | None = None
    recipients: list[str] = field(default_factory=list)


def tracking_id(cfg: Config, cycle_id: str, code: str) -> str:
    return f"[{cfg.mail.subject_tag}-{cycle_id}-{code}]"


def _env(cfg: Config) -> Environment:
    dirs = [str(cfg.mail.template_dir)] if cfg.mail.template_dir else []
    return Environment(loader=FileSystemLoader(dirs + [str(BUILTIN_TEMPLATES)]),
                       autoescape=select_autoescape(["html", "j2"]), trim_blocks=True, lstrip_blocks=True)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def check_real_send_allowed(cfg: Config, dry_run: bool) -> None:
    if not dry_run and cfg.mail.dry_run:
        raise SendRefused("real sending is off: set mail.dry_run: false in the config file to enable it")


def _domain_ok(cfg: Config, addr: str) -> bool:
    if not cfg.mail.allowed_domains:
        return True
    dom = addr.rsplit("@", 1)[-1].lower()
    return any(dom == d.lower() or dom.endswith("." + d.lower()) for d in cfg.mail.allowed_domains)


def _addresses(cfg: Config, to: list[str]) -> tuple[list[str], list[str], list[str], list[str], str | None]:
    """Apply allowed_domains and test_redirect. Returns to, cc, bcc, dropped, redirect_note."""
    kept = [a for a in to if _domain_ok(cfg, a)]
    dropped = [a for a in to if not _domain_ok(cfg, a)]
    cc = [a.lower() for a in cfg.mail.cc]
    bcc = [a.lower() for a in cfg.mail.bcc]
    if cfg.mail.test_redirect:
        note = ", ".join(kept + [f"cc {a}" for a in cc] + [f"bcc {a}" for a in bcc])
        return [cfg.mail.test_redirect.lower()], [], [], dropped, note or "(none)"
    return kept, cc, bcc, dropped, None


# ---------------------------------------------------------------------------
# group messages


@dataclass
class _Prio:
    asset: Any
    software: Any
    severity: Any
    qds: Any
    exposure: Any
    environment: Any
    age: int | None
    overdue: bool
    ticket: Any


def group_context(cfg: Config, cycle_id: str, as_of: date, group: SupportGroup, findings: list[Finding],
                  file_name: str, redirect_note: str | None) -> dict[str, Any]:
    sla = {norm_key(k): v for k, v in cfg.sla.days.items()}
    sev_order = {norm_key(s): i for i, s in enumerate(cfg.data.severities)}

    def overdue(f: Finding) -> bool:
        days = sla.get(norm_key(f.severity))
        return bool(f.first_found and days is not None and f.first_found + timedelta(days=days) < as_of)

    def is_ext(f: Finding) -> bool:
        return norm_key(f.exposure).startswith("external")

    def is_prod(f: Finding) -> bool:
        return norm_key(f.environment) == "production"

    severities = []
    for s in cfg.data.severities:
        rows = [f for f in findings if norm_key(f.severity) == norm_key(s)]
        severities.append({"name": s, "count": len(rows), "sla": cfg.sla.days.get(s),
                           "overdue": sum(1 for f in rows if overdue(f))})
    pri = [f for f in findings if is_ext(f) or is_prod(f)]
    pri.sort(key=lambda f: (not is_ext(f), not overdue(f), sev_order.get(norm_key(f.severity), 99),
                            -(f.worst_qds or 0)))
    top = pri[: cfg.mail.priority_rows]
    return {
        "group": group.name,
        "code": group.code,
        "cycle_id": cycle_id,
        "tracking": tracking_id(cfg, cycle_id, group.code),
        "as_of": as_of.isoformat(),
        "open_count": len(findings),
        "severities": severities,
        "overdue_count": sum(1 for f in findings if overdue(f)),
        "external_count": sum(1 for f in findings if is_ext(f)),
        "production_count": sum(1 for f in findings if is_prod(f)),
        "no_ticket_count": sum(1 for f in findings if not f.ticket_ref),
        "priority": [
            _Prio(f.asset, f.software, f.severity, f.worst_qds, f.exposure, f.environment,
                  (as_of - f.first_found).days if f.first_found else None, overdue(f), f.ticket_ref)
            for f in top
        ],
        "priority_more": len(pri) - len(top),
        "file_name": file_name,
        "reply_within": cfg.mail.reply_within_working_days,
        "vm_team_name": cfg.mail.vm_team_name,
        "redirect_note": redirect_note,
    }


def _subject(cfg: Config, ctx: dict[str, Any]) -> str:
    crit = next((s["count"] for s in ctx["severities"] if norm_key(s["name"]) == "critical"), 0)
    return cfg.mail.subject_template.format(tracking=ctx["tracking"], group=ctx["group"], open=ctx["open_count"],
                                            critical=crit, cycle=ctx["cycle_id"], code=ctx["code"])


def _select(groups: list[SupportGroup], selectors: list[str], strict: bool) -> list[SupportGroup]:
    if not selectors:
        return groups
    out = []
    for sel in selectors:
        k = norm_key(sel)
        match = [g for g in groups if k in (g.key, norm_key(g.code), g.slug)]
        if not match and strict:
            raise SendRefused(f"--group '{sel}' matches no group with findings to e-mail in this cycle")
        out += [g for g in match if g not in out]
    return out


def queue_group_messages(s: Session, cfg: Config, cycle_id: str, dry_run: bool, force: bool = False,
                         selectors: list[str] | None = None, strict: bool = True) -> list[QueueOutcome]:
    check_real_send_allowed(cfg, dry_run)
    cycle = s.get(Cycle, cycle_id)
    if cycle is None:
        raise SendRefused(f"no cycle {cycle_id}")
    as_of = cycle.created_at.date()
    rows = list(s.scalars(select(Finding).where(Finding.cycle_id == cycle_id, Finding.emailable.is_(True))))
    by_key: dict[str, list[Finding]] = {}
    for f in rows:
        if f.group_key:
            by_key.setdefault(f.group_key, []).append(f)
    groups = list(s.scalars(select(SupportGroup).where(SupportGroup.key.in_(list(by_key)))))
    groups.sort(key=lambda g: g.name.casefold())
    cycle_dir = cfg.cycles_dir / cycle_id
    env = _env(cfg)

    out: list[QueueOutcome] = []
    for g in _select(groups, selectors or [], strict):
        o = QueueOutcome(group=g.name, code=g.code, status="skipped")
        out.append(o)
        prior = list(s.scalars(select(OutboundMessage).where(
            OutboundMessage.cycle_id == cycle_id, OutboundMessage.group_key == g.key,
            OutboundMessage.kind == "initial", OutboundMessage.status.in_(ACTIVE))))
        states = {m.status for m in prior}
        if "queued" in states:
            o.note = "already queued"
            continue
        if "sent" in states and not force:
            o.note = "already sent this cycle (use --force to send again)"
            continue
        if dry_run and "drafted" in states and not force:
            o.note = "draft already created this cycle (use --force for another)"
            continue

        group_dir = cycle_dir / "groups" / g.slug
        attachment = group_dir / f"{g.slug}_{cycle_id}.xlsx"
        attachments: list[dict[str, str]] = []
        if cfg.mail.attach_group_file:
            if not attachment.is_file():
                o.note = "no group file in this cycle (run split for this group first)"
                continue
            attachments.append({"path": str(attachment), "sha256": sha256_file(attachment)})

        recipients: list[str] = []
        for f in by_key[g.key]:
            for a in (f.owner_emails or "").split("; "):
                if a and a not in recipients:
                    recipients.append(a)
        for f in by_key[g.key]:
            for a in parse_emails((f.data or {}).get("support_group_mail"))[0]:
                if a not in recipients:
                    recipients.append(a)
        to, cc, bcc, dropped, redirect_note = _addresses(cfg, recipients)
        o.recipients = to
        if not to:
            o.note = "no recipients left after allowed_domains filter" if dropped else "no recipients"
            continue

        ctx = group_context(cfg, cycle_id, as_of, g, by_key[g.key], attachment.name, redirect_note)
        body = env.get_template("group_email.html.j2").render(**ctx)
        body_path = group_dir / "email.html"
        body_path.parent.mkdir(parents=True, exist_ok=True)
        body_path.write_text(body, encoding="utf-8")

        m = OutboundMessage(
            cycle_id=cycle_id, group_key=g.key, kind="initial", tracking_id=ctx["tracking"],
            subject=_subject(cfg, ctx), to_addrs=to, cc_addrs=cc, bcc_addrs=bcc, original_to=recipients,
            dropped_addrs=dropped, sender=cfg.mail.sending_account, on_behalf_of=cfg.mail.send_on_behalf_of,
            body_path=str(body_path), attachments=attachments, dry_run=dry_run, forced=force and bool(states),
            status="queued", created_at=repo.now(),
        )
        s.add(m)
        s.flush()
        o.status, o.message_id = "queued", m.id
        o.note = "; ".join(filter(None, [
            f"dropped by allowed_domains: {', '.join(dropped)}" if dropped else "",
            f"redirected to {cfg.mail.test_redirect}" if redirect_note else "",
            "forced resend" if m.forced else "",
        ]))
        repo.add_event(s, cycle_id, "message_queued", group=g.name, tracking_id=m.tracking_id, dry_run=dry_run,
                       recipients=len(to), attachment_sha256=attachments[0]["sha256"] if attachments else None)
    return out


# ---------------------------------------------------------------------------
# VM team messages (run report / hard-stop alert)


def queue_vm_team_message(s: Session, cfg: Config, cycle_id: str, kind: str, dry_run: bool,
                          context: dict[str, Any], attachments: list[Path]) -> OutboundMessage | None:
    """kind: 'run_report' or 'alert'. Returns None if no VM-team address is configured."""
    if not cfg.mail.vm_team_alert:
        return None
    check_real_send_allowed(cfg, dry_run)
    exists = s.scalars(select(OutboundMessage).where(
        OutboundMessage.cycle_id == cycle_id, OutboundMessage.kind == kind,
        OutboundMessage.status.in_(ACTIVE))).first()
    if exists:
        return None
    vm = [a.lower() for a in cfg.mail.vm_team_alert]
    tag = "ALERT" if kind == "alert" else "REPORT"
    tid = f"[{cfg.mail.subject_tag}-{cycle_id}-{tag}]"
    hs = context.get("hard_stop")
    subject = f"{tid} HARD STOP: {hs['code']}" if hs else f"{tid} Run report: {context.get('status')}"
    body = _env(cfg).get_template("vm_team_email.html.j2").render(cycle_id=cycle_id, **context)
    body_path = cfg.cycles_dir / cycle_id / f"{kind}_email.html"
    body_path.parent.mkdir(parents=True, exist_ok=True)
    body_path.write_text(body, encoding="utf-8")
    to = [cfg.mail.test_redirect.lower()] if cfg.mail.test_redirect else vm
    m = OutboundMessage(
        cycle_id=cycle_id, group_key=None, kind=kind, tracking_id=tid, subject=subject, to_addrs=to,
        original_to=vm, sender=cfg.mail.sending_account, on_behalf_of=cfg.mail.send_on_behalf_of,
        body_path=str(body_path), attachments=[{"path": str(p), "sha256": sha256_file(p)} for p in attachments if p.is_file()],
        dry_run=dry_run, status="queued", created_at=repo.now(),
    )
    s.add(m)
    s.flush()
    return m
