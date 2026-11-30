"""Database models. Generic SQLAlchemy types only, so SQLite -> PostgreSQL is a URL change.

Phase 1 tables: cycles, findings, support_groups, run_events.
Later phases add owners, mappings, suggestions, sent messages, replies, users.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import JSON, Boolean, Date, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Cycle(Base):
    __tablename__ = "cycles"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)  # e.g. 20261128-01
    created_at: Mapped[datetime] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    # running | completed | hard_stop | error | closed
    status: Mapped[str] = mapped_column(String(16), index=True)
    source_filename: Mapped[str] = mapped_column(String(512))
    file_hash: Mapped[str] = mapped_column(String(64), index=True)
    row_count: Mapped[int | None] = mapped_column(Integer)
    group_count: Mapped[int | None] = mapped_column(Integer)
    held_count: Mapped[int | None] = mapped_column(Integer)
    emailable_count: Mapped[int | None] = mapped_column(Integer)
    hard_stop_code: Mapped[str | None] = mapped_column(String(32))
    hard_stop_reason: Mapped[str | None] = mapped_column(Text)
    dry_run: Mapped[bool] = mapped_column(Boolean, default=True)
    options: Mapped[dict] = mapped_column(JSON, default=dict)
    summary: Mapped[dict] = mapped_column(JSON, default=dict)

    findings: Mapped[list["Finding"]] = relationship(back_populates="cycle")


class Finding(Base):
    __tablename__ = "findings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    cycle_id: Mapped[str] = mapped_column(ForeignKey("cycles.id"), index=True)
    row_number: Mapped[int] = mapped_column(Integer)
    source_no: Mapped[str | None] = mapped_column(String(64))
    identity_key: Mapped[str] = mapped_column(String(1024), index=True)
    group_key: Mapped[str | None] = mapped_column(String(256), index=True)
    group_name: Mapped[str | None] = mapped_column(String(256))
    severity: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[str | None] = mapped_column(String(32))
    worst_qds: Mapped[int | None] = mapped_column(Integer)
    environment: Mapped[str | None] = mapped_column(String(64))
    exposure: Mapped[str | None] = mapped_column(String(64))
    asset: Mapped[str | None] = mapped_column(String(256))
    software: Mapped[str | None] = mapped_column(String(512))
    owner: Mapped[str | None] = mapped_column(String(256))
    owner_mail: Mapped[str | None] = mapped_column(String(512))
    ticket_ref: Mapped[str | None] = mapped_column(String(64))
    ticket_state: Mapped[str | None] = mapped_column(String(64))
    first_found: Mapped[date | None] = mapped_column(Date)
    resolution_tier: Mapped[str | None] = mapped_column(String(16))
    held_reason: Mapped[str | None] = mapped_column(Text)
    owner_emails: Mapped[str | None] = mapped_column(Text)  # resolved recipient(s), "; "-joined
    emailable: Mapped[bool] = mapped_column(Boolean, default=False)
    # Copied out of `data` so dashboards can add them up in the database (fast at 200k+ rows).
    n_critical: Mapped[int | None] = mapped_column(Integer)
    n_high: Mapped[int | None] = mapped_column(Integer)
    n_medium: Mapped[int | None] = mapped_column(Integer)
    n_low: Mapped[int | None] = mapped_column(Integer)
    sheet_group: Mapped[str | None] = mapped_column(String(256))  # Support group as in the sheet
    cmdb_group: Mapped[str | None] = mapped_column(String(256))  # Support group (CMDB) as in the sheet
    data: Mapped[dict] = mapped_column(JSON)  # all mapped columns, JSON-safe

    cycle: Mapped[Cycle] = relationship(back_populates="findings")

    __table_args__ = (
        Index("ix_findings_cycle_group", "cycle_id", "group_key"),
        Index("ix_findings_cycle_identity", "cycle_id", "identity_key"),
        Index("ix_findings_cycle_held", "cycle_id", "held_reason"),
        Index("ix_findings_cycle_emailable", "cycle_id", "emailable", "group_key"),
    )


class SupportGroup(Base):
    """Stable identity per group: code and slug never change once assigned."""

    __tablename__ = "support_groups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(256), unique=True)  # normalized name
    name: Mapped[str] = mapped_column(String(256))
    code: Mapped[str] = mapped_column(String(16), unique=True)
    slug: Mapped[str] = mapped_column(String(80), unique=True)
    first_seen_cycle: Mapped[str | None] = mapped_column(String(32))
    last_seen_cycle: Mapped[str | None] = mapped_column(String(32))


class OutboundMessage(Base):
    """Send queue and audit record. Core writes rows (queued); a dispatcher turns them into
    drafts or sent mail. In the split deployment the dispatcher is the mail agent on the Outlook PC."""

    __tablename__ = "outbound_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    cycle_id: Mapped[str] = mapped_column(String(32), index=True)
    group_key: Mapped[str | None] = mapped_column(String(256), index=True)  # None for VM-team mail
    kind: Mapped[str] = mapped_column(String(16))  # initial | reminder | alert | run_report
    tracking_id: Mapped[str] = mapped_column(String(64), index=True)
    subject: Mapped[str] = mapped_column(String(512))
    to_addrs: Mapped[list] = mapped_column(JSON)
    cc_addrs: Mapped[list] = mapped_column(JSON, default=list)
    bcc_addrs: Mapped[list] = mapped_column(JSON, default=list)
    original_to: Mapped[list] = mapped_column(JSON, default=list)  # before test_redirect / domain filter
    dropped_addrs: Mapped[list] = mapped_column(JSON, default=list)  # removed by allowed_domains
    sender: Mapped[str | None] = mapped_column(String(256))
    on_behalf_of: Mapped[str | None] = mapped_column(String(256))
    body_path: Mapped[str] = mapped_column(String(1024))  # rendered HTML on disk
    attachments: Mapped[list] = mapped_column(JSON, default=list)  # [{"path":..., "sha256":...}]
    dry_run: Mapped[bool] = mapped_column(Boolean)
    forced: Mapped[bool] = mapped_column(Boolean, default=False)
    # queued | drafted | sent | failed | superseded
    status: Mapped[str] = mapped_column(String(16), index=True)
    provider: Mapped[str | None] = mapped_column(String(16))
    provider_ref: Mapped[str | None] = mapped_column(Text)
    message_id: Mapped[str | None] = mapped_column(String(512))
    conversation_id: Mapped[str | None] = mapped_column(String(512), index=True)
    error: Mapped[str | None] = mapped_column(Text)
    reply_to_id: Mapped[int | None] = mapped_column(Integer)  # reminders: the initial message they answer
    reminder_no: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime)


class InboundMessage(Base):
    """Replies, auto-replies and bounces matched to a group e-mail. Content is not stored."""

    __tablename__ = "inbound_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider_ref: Mapped[str] = mapped_column(String(512), unique=True)  # de-dup across scans
    cycle_id: Mapped[str] = mapped_column(String(32), index=True)
    group_key: Mapped[str | None] = mapped_column(String(256), index=True)
    outbound_id: Mapped[int | None] = mapped_column(Integer)
    tracking_id: Mapped[str | None] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # reply | auto_reply | bounce
    matched_by: Mapped[str] = mapped_column(String(16))  # subject | conversation
    sender: Mapped[str | None] = mapped_column(String(256))
    subject: Mapped[str | None] = mapped_column(String(512))
    received_at: Mapped[datetime] = mapped_column(DateTime)
    message_id: Mapped[str | None] = mapped_column(String(512))
    conversation_id: Mapped[str | None] = mapped_column(String(512))
    bounced: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime)


class MappingEntry(Base):
    """Approved decisions that tier 2 applies directly next time.

    kind=asset        key=normalized asset       value={group, owner, owner_mail}
    kind=alias        key=normalized group name  value={group}   (variant -> canonical)
    kind=owner_email  key=normalized owner name  value={owner_mail}
    """

    __tablename__ = "mappings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(16), index=True)
    key: Mapped[str] = mapped_column(String(512), index=True)
    value: Mapped[dict] = mapped_column(JSON)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    source: Mapped[str] = mapped_column(String(32))  # approved | corrected | manual
    suggestion_id: Mapped[int | None] = mapped_column(Integer)
    created_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime)
    deactivated_reason: Mapped[str | None] = mapped_column(String(256))


class PatternRule(Base):
    """Asset-name pattern -> group (and optional owner). Data, not code. Proposed from approvals."""

    __tablename__ = "pattern_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    pattern: Mapped[str] = mapped_column(String(256))  # glob on the asset name, case-insensitive (e.g. *-SEC-*)
    group: Mapped[str] = mapped_column(String(256))
    owner: Mapped[str | None] = mapped_column(String(256))
    owner_mail: Mapped[str | None] = mapped_column(String(256))
    status: Mapped[str] = mapped_column(String(16), index=True)  # proposed | active | rejected
    support: Mapped[int] = mapped_column(Integer, default=0)  # approvals agreeing when proposed
    precision: Mapped[float | None] = mapped_column()  # share of known matching assets in this group
    created_at: Mapped[datetime] = mapped_column(DateTime)
    decided_by: Mapped[str | None] = mapped_column(String(64))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)


class Suggestion(Base):
    """Every inferred owner / alias, with inputs, outcome and the human decision (learning log)."""

    __tablename__ = "suggestions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    cycle_id: Mapped[str] = mapped_column(String(32), index=True)
    finding_id: Mapped[int | None] = mapped_column(Integer, index=True)
    row_number: Mapped[int | None] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(16))  # owner | alias
    tier: Mapped[int] = mapped_column(Integer)  # 2 | 3
    source: Mapped[str] = mapped_column(String(64))  # e.g. history+owner_email, cmdb, rule, llm
    features: Mapped[dict] = mapped_column(JSON)  # inputs (asset, type, env, software, exposure, given values)
    suggested: Mapped[dict] = mapped_column(JSON)  # {group, owner, owner_mail} or {variant, group}
    confidence: Mapped[float] = mapped_column()
    level: Mapped[str] = mapped_column(String(8))  # high | medium | low
    reason: Mapped[str] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(String(128))
    prompt_version: Mapped[str | None] = mapped_column(String(32))
    # pending | approved | corrected | rejected | auto_applied | invalid
    status: Mapped[str] = mapped_column(String(16), index=True)
    decided_by: Mapped[str | None] = mapped_column(String(64))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    corrected: Mapped[dict | None] = mapped_column(JSON)
    outcome: Mapped[str | None] = mapped_column(String(16))  # misrouted | confirmed
    outcome_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime)


class User(Base):
    """Local web login (the DGX is outside the domain). v1: VM-team admins only."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(String(256))
    is_admin: Mapped[bool] = mapped_column(Boolean, default=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    last_login: Mapped[datetime | None] = mapped_column(DateTime)


class Assignment(Base):
    """Which support groups a VM-team member (a login) follows up. Org structure, not run data:
    it survives both reset scopes."""

    __tablename__ = "assignments"
    __table_args__ = (Index("uq_assignment", "username", "group_key", unique=True),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), index=True)
    group_key: Mapped[str] = mapped_column(String(256), index=True)
    group_name: Mapped[str] = mapped_column(String(256))


class WebSession(Base):
    __tablename__ = "web_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)  # sha256 of the cookie value
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    csrf: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)


class AppMeta(Base):
    """Small key/value store: which one-time data migrations have run."""

    __tablename__ = "app_meta"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(256))


class RunEvent(Base):
    """Audit log. Never holds full finding rows."""

    __tablename__ = "run_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime, index=True)
    cycle_id: Mapped[str | None] = mapped_column(String(32), index=True)
    level: Mapped[str] = mapped_column(String(8))
    event: Mapped[str] = mapped_column(String(64))
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
