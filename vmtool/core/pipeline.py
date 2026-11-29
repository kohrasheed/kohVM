"""The pipeline: ingest -> validate -> resolve -> consolidate -> split -> report (-> send, phase 2).

Every trigger (CLI, watcher, web) calls `run_pipeline`. Only one run executes at a time.
"""

from __future__ import annotations

import hashlib
import logging
import shutil
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.orm import Session

if TYPE_CHECKING:
    from vmtool.mail.base import MailProvider

from vmtool import APP_NAME
from vmtool.config import Config
from vmtool.core import errors
from vmtool.core.consolidate import Group, consolidate, similar_names
from vmtool.core.errors import HardStop
from vmtool.core.findings import Analysis, analyze, to_int
from vmtool.core.infer import alias_suggestions, build_known, infer_all
from vmtool.core.infer import persist as persist_inference
from vmtool.core.lock import run_lock
from vmtool.core.outbound import SendRefused, check_real_send_allowed, queue_group_messages, queue_vm_team_message
from vmtool.core.report import CycleDiff, RunReport
from vmtool.core.sheet import read_master
from vmtool.core.split import write_group_file, write_held_file
from vmtool.core.text import norm_key
from vmtool.store import repo
from vmtool.store.db import make_session_factory
from vmtool.store.models import Cycle
from vmtool.store.models import Finding as FindingRow
from vmtool.store.models import SupportGroup as SupportGroupRow


def input_copy_path(cfg: Config, cycle_id: str, name: str) -> Path:
    """Where a hard-stopped run keeps its input so it can be re-run with the stop accepted."""
    return cfg.cycles_dir / cycle_id / "input" / Path(name).name


def rerun_accepting_anomaly(cfg: Config, cycle_id: str) -> RunResult:
    """Re-run the input of an anomaly hard stop with the size jump accepted, in the same mail mode."""
    with make_session_factory(cfg)() as s:
        cyc = s.get(Cycle, cycle_id)
        if cyc is None or cyc.status != "hard_stop" or cyc.hard_stop_code != errors.ANOMALY:
            return RunResult(EXIT_ERROR, "refused", f"cycle {cycle_id} is not a size-change stop")
        src = input_copy_path(cfg, cycle_id, cyc.source_filename)
        dry, send = cyc.dry_run, bool((cyc.options or {}).get("send", True))
    if not src.is_file():
        return RunResult(EXIT_ERROR, "refused", f"the input of cycle {cycle_id} was not kept; upload it again")
    return run_pipeline(src, cfg, RunOptions(accept_anomaly=True, send=send, dry_run=dry))


def make_llm(cfg: Config):
    """The tier-3 client, or None when tier 3 is off or not configured."""
    if not (cfg.resolution.tier3_enabled and cfg.llm.enabled and cfg.llm.model):
        return None
    from vmtool.llm.client import LlmClient

    return LlmClient(cfg.llm)

log = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_HARD_STOP = 2
EXIT_BUSY = 3


class RunError(Exception):
    """Operator error (bad option); the run stops without a hard-stop alert."""


@dataclass
class RunOptions:
    force: bool = False  # allow a file whose hash was already processed
    accept_anomaly: bool = False  # allow a row/group count jump beyond the threshold
    dry_run: bool | None = None  # None = use config
    groups: list[str] = field(default_factory=list)  # limit output to these groups (name, code or slug)
    send: bool = False  # phase 2


@dataclass
class RunResult:
    exit_code: int
    status: str
    message: str
    cycle_id: str | None = None
    cycle_dir: Path | None = None
    report: RunReport | None = None


@dataclass
class ValidateResult:
    exit_code: int
    message: str
    analysis: Analysis | None
    file_hash: str
    anomalies: list[str]
    hard_stop: HardStop | None


# ---------------------------------------------------------------------------
# checks shared by `validate` and `run`


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def check_duplicate(session: Session, file_hash: str, opts: RunOptions) -> None:
    prior = repo.completed_cycle_with_hash(session, file_hash)
    if prior and not opts.force:
        raise HardStop(errors.DUPLICATE_FILE, f"this file was already processed in cycle {prior.id} (use --force to rerun)")


def check_held_share(a: Analysis, cfg: Config) -> None:
    limit = cfg.validation.max_held_share_pct
    if a.held_share_pct > limit:
        raise HardStop(
            errors.TOO_MANY_HELD,
            f"{len(a.held)} of {len(a.findings)} rows held ({a.held_share_pct:.1f}%), limit is {limit:g}%",
        )


def check_anomaly(session: Session, a: Analysis, cfg: Config, opts: RunOptions, exclude: str | None) -> list[str]:
    """Raise on a large jump versus the previous completed cycle; return notes for the report."""
    prev = repo.last_completed_cycle(session, exclude_id=exclude)
    if prev is None:
        return []
    notes: list[str] = []
    problems: list[str] = []
    for label, now, before, limit in (
        ("row count", a.rows_read, prev.row_count, cfg.validation.anomaly_row_change_pct),
        ("group count", len(a.group_keys), prev.group_count, cfg.validation.anomaly_group_change_pct),
    ):
        if not before:
            continue
        change = 100.0 * abs(now - before) / before
        if change > limit:
            problems.append(f"{label} {before} -> {now} ({change:.0f}% change, limit {limit:g}%) vs cycle {prev.id}")
    if problems and not opts.accept_anomaly:
        raise HardStop(errors.ANOMALY, "; ".join(problems) + " (use --accept-anomaly if expected)")
    notes += [p + " [accepted]" for p in problems]
    return notes


def validate_file(path: Path, cfg: Config, opts: RunOptions | None = None) -> ValidateResult:
    """Read-only check of a file: what a run would do, without writing anything."""
    opts = opts or RunOptions()
    try:
        data = path.read_bytes()
    except OSError as e:
        hs = HardStop(errors.UNREADABLE, f"cannot read file: {e}")
        return ValidateResult(EXIT_HARD_STOP, hs.message, None, "", [], hs)
    h = sha256(data)
    analysis = None
    with make_session_factory(cfg)() as s:
        try:
            check_duplicate(s, h, opts)
            analysis = analyze(read_master(data, cfg, path.name), cfg)
            # Tier 2 only (no LLM calls from a read-only check); nothing is saved.
            infer_all(analysis, build_known(s, cfg, analysis), cfg, llm=None)
            check_held_share(analysis, cfg)
            notes = check_anomaly(s, analysis, cfg, opts, exclude=None)
        except HardStop as hs:
            return ValidateResult(EXIT_HARD_STOP, f"HARD STOP ({hs.code}): {hs.message}", analysis, h, [], hs)
    return ValidateResult(EXIT_OK, "OK", analysis, h, notes, None)


# ---------------------------------------------------------------------------
# full run


def run_pipeline(path: Path, cfg: Config, opts: RunOptions | None = None,
                 provider: "MailProvider | None" = None) -> RunResult:
    opts = opts or RunOptions()
    dry_run = cfg.mail.dry_run if opts.dry_run is None else opts.dry_run
    if opts.send:
        try:
            check_real_send_allowed(cfg, dry_run)
        except SendRefused as e:
            return RunResult(EXIT_ERROR, "refused", str(e))
    try:
        with run_lock(cfg.data_root / f"{APP_NAME}.lock", cfg.run.stale_lock_hours):
            return _run_locked(Path(path), cfg, opts, dry_run, provider)
    except errors.LockBusy as e:
        return RunResult(EXIT_BUSY, "busy", str(e))


def _send_groups(s: Session, cfg: Config, cycle_id: str, opts: RunOptions, dry_run: bool,
                 provider: "MailProvider | None", report: RunReport) -> int:
    """Queue one message per group and dispatch inline (unless mail.dispatch = agent). Returns failures."""
    from vmtool.mail.dispatch import dispatch

    outcomes = queue_group_messages(s, cfg, cycle_id, dry_run, force=False, selectors=opts.groups, strict=False)
    s.commit()
    final: dict[int, Any] = {}
    if cfg.mail.dispatch == "inline":
        ids = [o.message_id for o in outcomes if o.message_id]
        final = {m.id: m for m in dispatch(s, cfg, provider, ids=ids)}
    counts: dict[str, int] = {}
    for o in outcomes:
        m = final.get(o.message_id) if o.message_id else None
        st = m.status if m else o.status
        note = "; ".join(filter(None, [o.note, m.error if m and m.error else ""]))
        counts[st] = counts.get(st, 0) + 1
        report.sends.append({"group": o.group, "code": o.code, "status": st, "recipients": "; ".join(o.recipients),
                             "note": note, "tracking_id": m.tracking_id if m else ""})
    mode = "dry run (drafts)" if dry_run else "REAL SEND"
    report.send = f"{mode}: " + (", ".join(f"{n} {k}" for k, n in sorted(counts.items())) or "nothing to send")
    if cfg.mail.dispatch == "agent":
        report.send += " (waiting for mail agent)"
    return counts.get("failed", 0)


def _notify_vm_team(s: Session, cfg: Config, cycle_id: str, status: str, dry_run: bool,
                    provider: "MailProvider | None", report: RunReport, cycle_dir: Path) -> None:
    from vmtool.mail.dispatch import dispatch

    kind = "alert" if status == "hard_stop" else "run_report"
    ctx = {
        "status": status,
        "pairs": report.summary_pairs(),
        "sends": report.sends,
        "hard_stop": {"code": report.hard_stop_code, "reason": report.hard_stop_reason} if report.hard_stop_code else None,
    }
    try:
        m = queue_vm_team_message(s, cfg, cycle_id, kind, dry_run, ctx, [cycle_dir / "run_report.xlsx"])
        s.commit()
        if m and cfg.mail.dispatch == "inline":
            dispatch(s, cfg, provider, ids=[m.id])
    except Exception:  # noqa: BLE001 - never mask the run's own outcome
        s.rollback()
        log.exception("could not send %s for %s", kind, cycle_id)
        repo.add_event(s, cycle_id, f"{kind}_failed", level="error")
        s.commit()


def _run_locked(path: Path, cfg: Config, opts: RunOptions, dry_run: bool,
                provider: "MailProvider | None") -> RunResult:
    try:
        data = path.read_bytes()
        read_error: str | None = None
    except OSError as e:
        data, read_error = b"", f"cannot read file: {e}"
    file_hash = sha256(data) if data else ""

    Session = make_session_factory(cfg)
    with Session() as s:
        # We hold the run lock, so any cycle still marked "running" belongs to a run that was killed.
        for stale in s.scalars(select(Cycle).where(Cycle.status == "running")):
            stale.status = "error"
            stale.finished_at = repo.now()
            stale.summary = {**(stale.summary or {}), "errors": ["interrupted: the run was stopped before it finished"]}
            repo.add_event(s, stale.id, "run_interrupted", level="error")
            log.warning("cycle %s was left running by a stopped run; marked as error", stale.id)
        cycle_id = repo.next_cycle_id(s)
        started = repo.now()
        options = {"force": opts.force, "accept_anomaly": opts.accept_anomaly, "groups": opts.groups, "send": opts.send}
        s.add(Cycle(id=cycle_id, created_at=started, status="running", source_filename=path.name,
                    file_hash=file_hash, dry_run=dry_run, options=options, summary={}))
        repo.add_event(s, cycle_id, "run_started", file=path.name, sha256=file_hash, dry_run=dry_run)
        s.commit()
        log.info("cycle %s started for %s (sha256 %s)", cycle_id, path.name, file_hash[:12])

        cycle_dir = cfg.cycles_dir / cycle_id
        report = RunReport(cycle_id=cycle_id, status="running", source_file=str(path), file_hash=file_hash,
                           started=started.isoformat(sep=" "), dry_run=dry_run, options=options)
        try:
            if read_error:
                raise HardStop(errors.UNREADABLE, read_error)
            _stages(s, cfg, opts, data, cycle_id, cycle_dir, path, report)
            s.commit()  # findings are on record before any mail goes out
            status, code, msg = "completed", EXIT_OK, f"cycle {cycle_id} completed"
            if opts.send:
                # Send-stage problems never undo "completed": the cycle stays on record so the same
                # file cannot start a new cycle and mail the groups a second time.
                try:
                    failed = _send_groups(s, cfg, cycle_id, opts, dry_run, provider, report)
                except Exception as e:  # noqa: BLE001
                    s.rollback()
                    log.exception("send stage failed for %s", cycle_id)
                    report.errors.append(f"send stage: {type(e).__name__}: {e}")
                    repo.add_event(s, cycle_id, "send_error", level="error", error=str(e))
                    failed = -1
                if failed:
                    code = EXIT_ERROR
                    msg = (f"cycle {cycle_id} completed, but the send stage failed (see report)" if failed < 0
                           else f"cycle {cycle_id} completed, but {failed} e-mail(s) failed")
            else:
                report.send = "not requested (split only)"
        except HardStop as hs:
            s.rollback()
            report.status, report.hard_stop_code, report.hard_stop_reason = "hard_stop", hs.code, hs.message
            status, code, msg = "hard_stop", EXIT_HARD_STOP, f"HARD STOP ({hs.code}): {hs.message}"
            repo.add_event(s, cycle_id, "hard_stop", level="error", code=hs.code, reason=hs.message)
            log.error("cycle %s hard stop %s: %s", cycle_id, hs.code, hs.message)
            if data and hs.code == errors.ANOMALY:
                # Keep the exact input so "this change is expected - run it" can re-run it from the web page.
                keep = input_copy_path(cfg, cycle_id, path.name)
                keep.parent.mkdir(parents=True, exist_ok=True)
                keep.write_bytes(data)
        except RunError as e:
            s.rollback()
            report.status = "error"
            report.errors.append(str(e))
            status, code, msg = "error", EXIT_ERROR, str(e)
            repo.add_event(s, cycle_id, "run_error", level="error", error=str(e))
        except Exception as e:  # noqa: BLE001 - record, then report as an error exit
            s.rollback()
            log.exception("cycle %s failed", cycle_id)
            report.status = "error"
            report.errors.append(f"{type(e).__name__}: {e}")
            status, code, msg = "error", EXIT_ERROR, f"unexpected error: {type(e).__name__}: {e}"
            repo.add_event(s, cycle_id, "run_error", level="error", error=f"{type(e).__name__}: {e}")

        finished = repo.now()
        report.status = status
        report.finished = finished.isoformat(sep=" ")
        try:
            report.write_xlsx(cycle_dir / "run_report.xlsx")
            report.write_html(cycle_dir / "run_report.html")
        except Exception as e:  # noqa: BLE001
            log.exception("could not write run report for %s", cycle_id)
            if code == EXIT_OK:
                status, code, msg = "error", EXIT_ERROR, f"could not write run report: {e}"

        cycle = s.get(Cycle, cycle_id)
        assert cycle is not None
        cycle.status = status
        cycle.finished_at = finished
        cycle.hard_stop_code = report.hard_stop_code
        cycle.hard_stop_reason = report.hard_stop_reason
        cycle.summary = report.summary()
        if status == "completed":
            # A cycle closes when the next one completes: tracking and reminders stop for it.
            for old in s.scalars(select(Cycle).where(Cycle.status == "completed", Cycle.id != cycle_id)):
                old.status = "closed"
                repo.add_event(s, old.id, "cycle_closed", by_cycle=cycle_id)
            cycle.row_count = report.rows_read
            cycle.group_count = len(report.groups)
            cycle.held_count = report.held
            cycle.emailable_count = report.emailable
        repo.add_event(s, cycle_id, "run_finished", status=status)
        s.commit()
        if status == "completed":
            try:  # trend + week-over-week numbers, stored once so dashboards don't recompute them
                from vmtool.core import stats

                stats.snapshot(s, cfg, cycle)
            except Exception:  # noqa: BLE001 - dashboards recompute it on first view if this fails
                s.rollback()
                log.exception("could not store the dashboard snapshot for %s", cycle_id)
            from vmtool.core import portal

            updated = portal.refresh(s, cfg, cycle_id)  # no-op unless portal.enabled; never raises
            if updated:
                msg += f"; {updated.summary()}"
        if opts.send:
            _notify_vm_team(s, cfg, cycle_id, status, dry_run, provider, report, cycle_dir)
    return RunResult(code, status, msg, cycle_id, cycle_dir, report)


def _stages(s: Session, cfg: Config, opts: RunOptions, data: bytes, cycle_id: str,
            cycle_dir: Path, path: Path, report: RunReport) -> None:
    # validate
    check_duplicate(s, sha256(data), opts)
    sheet = read_master(data, cfg, path.name)
    analysis = analyze(sheet, cfg)

    # resolve owners: tier 2 (rules/history) and tier 3 (local LLM) for rows tier 1 held
    known = build_known(s, cfg, analysis, exclude_cycle=cycle_id)
    llm = make_llm(cfg)
    inference = infer_all(analysis, known, cfg, llm=llm)
    if inference.llm_error:
        llm = None
    report.fill_from(analysis, [], None)  # partial fill so a hard-stop report still has counts
    check_held_share(analysis, cfg)
    report.anomalies = check_anomaly(s, analysis, cfg, opts, exclude=cycle_id)
    if sheet.extra_sheets:
        report.anomalies.append(f"workbook has {sheet.extra_sheets} extra worksheet(s); only '{sheet.sheet_name}' was read")

    # consolidate
    def identity(key: str, name: str) -> tuple[str, str, str]:
        g = repo.get_or_create_group(s, key, name, cycle_id)
        return g.code, g.slug, g.name

    groups = consolidate(analysis, identity)
    selected = _select_groups(groups, opts.groups)

    report.groups.clear()
    report.fill_from(analysis, groups, selected)
    report.name_variants = similar_names([g.name for g in groups])
    sg_rows = {g.key: g for g in s.scalars(select(SupportGroupRow))}
    inference.alias_drafts = alias_suggestions(
        [g.name for g in groups], {g.key: len(g.findings) for g in groups}, known,
        {k: (v.first_seen_cycle if v.first_seen_cycle != cycle_id else None) for k, v in sg_rows.items()})
    if llm is not None:
        _llm_rate_aliases(llm, inference.alias_drafts)
    report.inferred = [
        {"row": d.finding.row_number, "asset": d.features.get("asset"), **d.suggested(), "source": d.source,
         "tier": d.tier, "confidence": d.confidence, "level": d.level, "status": d.status, "reason": d.reason}
        for d in inference.drafts]
    report.pending_review = len(inference.pending) + len(inference.alias_drafts)
    if inference.aliases_applied:
        report.anomalies.append(f"{inference.aliases_applied} row(s) renamed by approved group aliases")
    if inference.llm_error:
        report.errors.append(f"LLM unavailable, rows left held: {inference.llm_error}")
    report.diff = _diff(s, analysis, cfg, cycle_id)

    # split
    headers = sheet.headers
    write_held_file(cycle_dir / "held_rows.xlsx", headers, analysis.held)
    for g, line in zip(groups, report.groups):
        if not line.selected or not g.emailable:
            continue
        out = cycle_dir / "groups" / g.slug / f"{g.slug}_{cycle_id}.xlsx"
        write_group_file(out, headers, g.emailable, cfg)
        line.file = out.relative_to(cycle_dir).as_posix()
    repo.add_event(s, cycle_id, "split_done", groups=sum(1 for g in report.groups if g.file))

    _store_findings(s, analysis, cycle_id)
    s.flush()
    persist_inference(s, cfg, cycle_id, inference)

    # archive the exact bytes that were processed
    dest = cfg.archive_dir / cycle_id / path.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    s.flush()


def _llm_rate_aliases(llm: Any, drafts: list) -> None:
    """Tier 3 for group-name normalization: the model's view moves the confidence; a person still decides."""
    from vmtool.llm.client import LlmError
    from vmtool.llm.propose import llm_alias_check

    for al in drafts:
        try:
            same, mc, why = llm_alias_check(llm, al.variant, al.group)
        except LlmError as e:
            log.warning("LLM alias check skipped: %s", e)
            return
        al.confidence = round(0.5 + 0.4 * mc, 3) if same else round(max(0.1, 0.5 - 0.4 * mc), 3)
        al.reason += f"; model: {'same' if same else 'different'} group ({mc:.2f}) - {why}"


def _select_groups(groups: list[Group], selectors: list[str]) -> set[str] | None:
    if not selectors:
        return None
    chosen: set[str] = set()
    for sel in selectors:
        k = norm_key(sel)
        match = [g for g in groups if k in (g.key, norm_key(g.code), g.slug)]
        if not match:
            raise RunError(f"--group '{sel}' matches no support group in this file")
        chosen.update(g.key for g in match)
    return chosen


def _diff(s: Session, a: Analysis, cfg: Config, cycle_id: str) -> CycleDiff:
    prev = repo.last_completed_cycle(s, exclude_id=cycle_id)
    if prev is None:
        return CycleDiff(previous_cycle=None, new=sum(1 for _ in _open_ids(a, cfg)))
    open_statuses = {norm_key(x) for x in cfg.data.email_statuses}
    # Only the two columns needed: loading 1.5M ORM objects would take gigabytes.
    prev_open = {ident for ident, st in s.execute(
        select(FindingRow.identity_key, FindingRow.status).where(FindingRow.cycle_id == prev.id))
        if norm_key(st) in open_statuses}
    cur_status: dict[str, set[str]] = {}
    for f in a.findings:
        cur_status.setdefault(f.identity_key, set()).add(norm_key(f.f.get("status")))
    cur_open = set(_open_ids(a, cfg))
    fixed = {i for i in prev_open - cur_open if i not in cur_status or "resolved" in cur_status[i]}
    return CycleDiff(prev.id, new=len(cur_open - prev_open), carried_over=len(cur_open & prev_open), fixed=len(fixed))


def _open_ids(a: Analysis, cfg: Config) -> set[str]:
    open_statuses = {norm_key(x) for x in cfg.data.email_statuses}
    return {f.identity_key for f in a.findings if norm_key(f.f.get("status")) in open_statuses}


def _json_safe(v: Any) -> Any:
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    if v is None or isinstance(v, (str, int, float, bool)):
        return v
    return str(v)


def _short(v: Any, n: int) -> str | None:
    return None if v is None else str(v)[:n]


def _store_findings(s: Session, a: Analysis, cycle_id: str) -> None:
    """Bulk insert: one INSERT per batch instead of one ORM object per row (matters at 200k+ rows)."""
    from sqlalchemy import insert

    batch: list[dict[str, Any]] = []
    for row in _finding_rows(a, cycle_id):
        batch.append(row)
        if len(batch) >= 5000:
            s.execute(insert(FindingRow), batch)
            batch = []
    if batch:
        s.execute(insert(FindingRow), batch)


def _finding_rows(a: Analysis, cycle_id: str):
    for f in a.findings:
        ff = f.f
        first = ff.get("first_found")
        yield dict(
            n_critical=to_int(ff.get("n_critical")), n_high=to_int(ff.get("n_high")),
            n_medium=to_int(ff.get("n_medium")), n_low=to_int(ff.get("n_low")),
            sheet_group=_short(ff.get("support_group"), 256), cmdb_group=_short(ff.get("support_group_cmdb"), 256),
            cycle_id=cycle_id,
            row_number=f.row_number,
            source_no=_short(ff.get("no"), 64),
            identity_key=f.identity_key[:1024],
            group_key=f.group_key,
            group_name=f.group_name,
            severity=_short(ff.get("severity"), 32),
            status=_short(ff.get("status"), 32),
            worst_qds=to_int(ff.get("worst_qds")),
            environment=_short(ff.get("environment"), 64),
            exposure=_short(ff.get("exposure"), 64),
            asset=_short(ff.get("asset"), 256),
            software=_short(ff.get("software"), 512),
            owner=f.owner,
            owner_mail=_short(ff.get("owner_mail"), 512),
            ticket_ref=_short(ff.get("ticket_ref"), 64),
            ticket_state=_short(ff.get("ticket_state"), 64),
            first_found=first if isinstance(first, date) else None,
            resolution_tier=f.resolution_tier,
            held_reason="; ".join(f.held_reasons) or None,
            owner_emails="; ".join(f.owner_emails) or None,
            emailable=f.emailable,
            data={k: _json_safe(v) for k, v in ff.items()},
        )
