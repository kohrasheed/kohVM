"""Command line interface.

Exit codes: 0 success, 1 error, 2 hard stop (nothing sent), 3 another run in progress.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
from pathlib import Path
from typing import Optional

import typer
import yaml

from vmtool import APP_NAME, __version__
from vmtool.config import CONFIG_ENV_VAR, Config, load_config
from vmtool.core.errors import LockBusy
from vmtool.core.pipeline import EXIT_BUSY, EXIT_ERROR, EXIT_OK, RunOptions, RunResult, run_pipeline, validate_file
from vmtool.core.report import RunReport

app = typer.Typer(name=APP_NAME, help="VM findings: split per support group, e-mail, track.", no_args_is_help=True,
                  add_completion=False, pretty_exceptions_enable=False)
dev_app = typer.Typer(help="Developer helpers.", hidden=True)
app.add_typer(dev_app, name="dev")
user_app = typer.Typer(help="Web UI users.", no_args_is_help=True)
app.add_typer(user_app, name="user")
review_app = typer.Typer(help="Owner review queue: inferred owners and group aliases.", no_args_is_help=True)
app.add_typer(review_app, name="review")


def _setup_logging(cfg: Config, verbose: bool) -> None:
    cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)
    fh = logging.handlers.RotatingFileHandler(cfg.logs_dir / f"{APP_NAME}.log", maxBytes=5_000_000, backupCount=5,
                                              encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(fh)
    if verbose:
        sh = logging.StreamHandler()
        sh.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        root.addHandler(sh)


@app.callback()
def main(
    ctx: typer.Context,
    config: Optional[Path] = typer.Option(None, "--config", "-c", help=f"Config YAML (default: ${CONFIG_ENV_VAR} or ./config.yaml)."),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Log to the console too."),
) -> None:
    try:
        cfg = load_config(config)
    except Exception as e:  # noqa: BLE001
        typer.echo(f"config error: {e}", err=True)
        raise typer.Exit(EXIT_ERROR)
    _setup_logging(cfg, verbose)
    ctx.obj = cfg


def _opts(force: bool, accept_anomaly: bool, group: list[str] | None, dry_run: bool | None = None) -> RunOptions:
    return RunOptions(force=force, accept_anomaly=accept_anomaly, groups=list(group or []), dry_run=dry_run)


FORCE = typer.Option(False, "--force", help="Process a file even if this exact file was processed before.")
ACCEPT = typer.Option(False, "--accept-anomaly", help="Continue although row/group counts jumped versus last cycle.")
GROUP = typer.Option(None, "--group", "-g", help="Only produce output for this group (name, code or folder). Repeatable.")


@app.command()
def validate(ctx: typer.Context, file: Path, force: bool = FORCE, accept_anomaly: bool = ACCEPT) -> None:
    """Check a master sheet without writing anything."""
    cfg: Config = ctx.obj
    res = validate_file(file, cfg, _opts(force, accept_anomaly, None))
    a = res.analysis
    if a is not None:
        typer.echo(f"rows read            {a.rows_read}")
        typer.echo(f"duplicates dropped   {len(a.duplicates)}")
        typer.echo(f"held rows            {len(a.held)} ({a.held_share_pct:.1f}%)")
        typer.echo(f"rows to email        {len(a.emailable)}")
        typer.echo(f"support groups       {len(a.group_keys)}")
        typer.echo(f"group mismatches     {len(a.mismatches)}")
        typer.echo(f"data warnings        {len(a.warnings)}")
        reasons: dict[str, int] = {}
        for f in a.held:
            for r in f.held_reasons:
                reasons[r] = reasons.get(r, 0) + 1
        for r, n in sorted(reasons.items()):
            typer.echo(f"  held: {r:<22} {n}")
    for note in res.anomalies:
        typer.echo(f"anomaly: {note}")
    typer.echo(res.message)
    raise typer.Exit(res.exit_code)


def _print_run(res: RunResult) -> None:
    rep: RunReport | None = res.report
    if rep is not None and rep.rows_read:
        typer.echo(f"cycle {res.cycle_id}: {rep.rows_read} rows, {rep.held} held, {rep.emailable} to email, "
                   f"{len(rep.groups)} groups, {len(rep.mismatches)} mismatches, {rep.duplicates_dropped} duplicates")
        for g in rep.groups:
            if g.file:
                typer.echo(f"  {g.code:<7} {g.name:<32} {g.emailable:>4} findings  {len(g.recipients)} recipient(s)")
        for m in rep.sends:
            if m["status"] != "skipped" or m["note"]:
                typer.echo(f"  mail {m['code'] or '':<7} {m['status']:<8} {m['note']}")
        for n in rep.anomalies:
            typer.echo(f"  anomaly: {n}")
        if rep.name_variants:
            typer.echo("  possible group-name variants (not merged): "
                       + "; ".join(f"'{a}' / '{b}'" for a, b in rep.name_variants))
        if rep.send:
            typer.echo(f"  send: {rep.send}")
    if res.cycle_dir:
        typer.echo(f"report: {res.cycle_dir / 'run_report.html'}")
    typer.echo(res.message, err=res.exit_code != EXIT_OK)


@app.command()
def split(ctx: typer.Context, file: Path, force: bool = FORCE, accept_anomaly: bool = ACCEPT,
          group: Optional[list[str]] = GROUP) -> None:
    """Validate, resolve and write per-group files for a master sheet (no e-mail)."""
    res = run_pipeline(file, ctx.obj, _opts(force, accept_anomaly, group))
    _print_run(res)
    raise typer.Exit(res.exit_code)


DRY_RUN = typer.Option(None, "--dry-run/--no-dry-run",
                       help="Drafts only / real send. Real send also needs mail.dry_run: false in config.")


@app.command()
def run(ctx: typer.Context, file: Path, dry_run: Optional[bool] = DRY_RUN,
        force: bool = FORCE, accept_anomaly: bool = ACCEPT, group: Optional[list[str]] = GROUP) -> None:
    """Full run: validate, resolve, split, report, e-mail each group, report to the VM team."""
    opts = _opts(force, accept_anomaly, group, dry_run)
    opts.send = True
    res = run_pipeline(file, ctx.obj, opts)
    _print_run(res)
    raise typer.Exit(res.exit_code)


@app.command()
def send(ctx: typer.Context, cycle: Optional[str] = typer.Option(None, "--cycle", help="Default: latest completed cycle."),
         group: Optional[list[str]] = GROUP, dry_run: Optional[bool] = DRY_RUN,
         force: bool = typer.Option(False, "--force", help="Send again to groups already mailed this cycle.")) -> None:
    """E-mail the groups of an existing cycle (e.g. real send after checking the dry-run drafts)."""
    from vmtool.core.lock import run_lock
    from vmtool.core.outbound import SendRefused, queue_group_messages
    from vmtool.mail.dispatch import dispatch
    from vmtool.store import repo
    from vmtool.store.db import make_session_factory
    from vmtool.store.models import Cycle

    cfg: Config = ctx.obj
    dry = cfg.mail.dry_run if dry_run is None else dry_run
    try:
        with run_lock(cfg.data_root / f"{APP_NAME}.lock", cfg.run.stale_lock_hours), make_session_factory(cfg)() as s:
            c = s.get(Cycle, cycle) if cycle else repo.last_completed_cycle(s)
            if c is None or c.status not in ("completed",):
                typer.echo(f"no completed cycle {cycle or ''}".strip(), err=True)
                raise typer.Exit(EXIT_ERROR)
            outcomes = queue_group_messages(s, cfg, c.id, dry, force=force, selectors=list(group or []))
            s.commit()
            done = {}
            if cfg.mail.dispatch == "inline":
                done = {m.id: m for m in dispatch(s, cfg, ids=[o.message_id for o in outcomes if o.message_id])}
    except SendRefused as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(EXIT_ERROR)
    except LockBusy as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(EXIT_BUSY)
    failed = 0
    typer.echo(f"cycle {c.id} - {'dry run (drafts)' if dry else 'REAL SEND'}")
    for o in outcomes:
        m = done.get(o.message_id)
        st = m.status if m else o.status
        failed += st == "failed"
        typer.echo(f"  {o.code or '':<7} {o.group:<32} {st:<8} {len(o.recipients)} recipient(s)  "
                   f"{o.note}{(' ' + m.error) if m and m.error else ''}")
    raise typer.Exit(EXIT_ERROR if failed else EXIT_OK)


def _print_states(cfg: Config, cycle_id: str | None) -> None:
    from vmtool.core.tracking import group_states, tracked_cycles
    from vmtool.store.db import make_session_factory

    with make_session_factory(cfg)() as s:
        for c in tracked_cycles(s, cycle_id):
            typer.echo(f"cycle {c.id} ({c.status})")
            for st in group_states(s, cfg, c.id):
                extra = []
                if st.replied_at:
                    extra.append(f"replied {st.replied_at:%Y-%m-%d %H:%M} by {st.replied_by}")
                if st.reminders_sent:
                    extra.append(f"{st.reminders_sent} reminder(s)")
                if st.next_reminder_due and st.state in ("sent", "reminded"):
                    extra.append(f"next reminder due {st.next_reminder_due}")
                if st.auto_replies:
                    extra.append(f"{st.auto_replies} auto-reply")
                if st.bounced or st.bounces:
                    extra.append(f"bounced: {', '.join(st.bounced) or st.bounces}")
                typer.echo(f"  {st.code:<7} {st.group:<32} {st.state:<24} {'; '.join(extra)}")


@app.command()
def track(ctx: typer.Context, cycle: Optional[str] = typer.Option(None, "--cycle", help="Default: all open cycles.")) -> None:
    """Scan the mailbox for replies, out-of-office and bounces to group e-mails."""
    from vmtool import jobs

    try:
        res = jobs.track(ctx.obj, cycle)
    except LockBusy as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(EXIT_BUSY)
    new = ", ".join(f"{n} {k}" for k, n in sorted(res.scan.new.items())) or "nothing new"
    typer.echo(f"scanned {res.scan.examined} candidate message(s): {new}")
    _print_states(ctx.obj, cycle)


@app.command()
def remind(ctx: typer.Context, cycle: Optional[str] = typer.Option(None, "--cycle", help="Default: all open cycles."),
           dry_run: Optional[bool] = DRY_RUN) -> None:
    """Scan for replies, then send due reminders in the original thread."""
    from vmtool import jobs
    from vmtool.core.outbound import SendRefused

    try:
        res = jobs.remind(ctx.obj, dry_run, cycle)
    except SendRefused as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(EXIT_ERROR)
    except LockBusy as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(EXIT_BUSY)
    if not res.reminders:
        typer.echo("no reminders due")
    for o in res.reminders:
        st = res.final_status.get(o.message_id, o.status) if o.message_id else o.status
        err = res.errors.get(o.message_id, "") if o.message_id else ""
        typer.echo(f"  {o.code or '':<7} {o.group:<32} {st:<8} {o.note} {err}".rstrip())
    _print_states(ctx.obj, cycle)
    raise typer.Exit(EXIT_ERROR if res.errors else EXIT_OK)


@app.command()
def close(ctx: typer.Context, cycle: str = typer.Option(..., "--cycle")) -> None:
    """Close a cycle by hand: no more tracking or reminders for it."""
    from vmtool.core.tracking import close_cycle
    from vmtool.store.db import make_session_factory

    with make_session_factory(ctx.obj)() as s:
        if not close_cycle(s, cycle):
            typer.echo(f"cycle {cycle} is not an open (completed) cycle", err=True)
            raise typer.Exit(EXIT_ERROR)
    typer.echo(f"cycle {cycle} closed")


@app.command("mail-agent")
def mail_agent(ctx: typer.Context, once: bool = typer.Option(False, "--once", help="Process the queue once and exit."),
               interval: int = typer.Option(30, help="Seconds between queue checks.")) -> None:
    """Process queued messages with the configured provider (the Outlook PC in a split deployment)."""
    import time

    from vmtool.mail.dispatch import dispatch
    from vmtool.store.db import make_session_factory

    cfg: Config = ctx.obj
    Session = make_session_factory(cfg)
    while True:
        with Session() as s:
            for m in dispatch(s, cfg):
                typer.echo(f"{m.tracking_id} {m.status} {m.error or ''}")
        if once:
            return
        time.sleep(interval)


@app.command()
def status(ctx: typer.Context, cycle: Optional[str] = typer.Option(None, "--cycle", help="Show one cycle in detail.")) -> None:
    """List recent cycles, or show one."""
    from vmtool.store import repo
    from vmtool.store.db import make_session_factory
    from vmtool.store.models import Cycle

    with make_session_factory(ctx.obj)() as s:
        if cycle:
            c = s.get(Cycle, cycle)
            if c is None:
                typer.echo(f"no cycle {cycle}", err=True)
                raise typer.Exit(EXIT_ERROR)
            msgs = [{"id": m.id, "kind": m.kind, "tracking_id": m.tracking_id, "status": m.status,
                     "dry_run": m.dry_run, "to": m.to_addrs, "processed": m.processed_at, "error": m.error}
                    for m in repo.messages_for_cycle(s, c.id)]
            typer.echo(json.dumps({"id": c.id, "status": c.status, "file": c.source_filename, "sha256": c.file_hash,
                                   "created": str(c.created_at), "finished": str(c.finished_at), **c.summary,
                                   "messages": msgs}, indent=2, default=str))
            return
        rows = repo.recent_cycles(s)
        if not rows:
            typer.echo("no cycles yet")
            return
        typer.echo(f"{'cycle':<12} {'status':<10} {'rows':>5} {'held':>5} {'groups':>6}  file")
        for c in rows:
            typer.echo(f"{c.id:<12} {c.status:<10} {c.row_count or '-':>5} {c.held_count if c.held_count is not None else '-':>5} "
                       f"{c.group_count or '-':>6}  {c.source_filename}")


@app.command("config")
def show_config(ctx: typer.Context) -> None:
    """Print the effective configuration."""
    typer.echo(yaml.safe_dump(json.loads(ctx.obj.model_dump_json()), sort_keys=False))


@app.command()
def watch(ctx: typer.Context, once: bool = typer.Option(False, "--once", help="Run one tick and exit.")) -> None:
    """Run the inbox watcher and the scheduled track/remind jobs."""
    from vmtool.scheduler.loop import Scheduler

    cfg: Config = ctx.obj
    sched = Scheduler(cfg)
    if once:
        out = sched.tick()
        for ev in out["events"]:
            typer.echo(f"{ev.file}: {ev.action} {ev.detail}".rstrip())
        typer.echo(f"tracked: {out['tracked']}  reminded: {out['reminded']}")
        return
    if not cfg.watcher.enabled:
        typer.echo("note: watcher.enabled is false; only tracking and reminders will run", err=True)
    try:
        sched.run_forever(echo=typer.echo)
    except LockBusy as e:
        typer.echo(f"another watcher is running: {e}", err=True)
        raise typer.Exit(EXIT_BUSY)
    except KeyboardInterrupt:
        typer.echo("stopped")


@app.command()
def web(ctx: typer.Context, host: Optional[str] = typer.Option(None, help="Default: web.host from config."),
        port: Optional[int] = typer.Option(None, help="Default: web.port from config.")) -> None:
    """Run the web UI."""
    import uvicorn

    from vmtool.web.app import create_app

    cfg: Config = ctx.obj
    h, p = host or cfg.web.host, port or cfg.web.port
    typer.echo(f"{APP_NAME} web UI on http://{h}:{p}/  (Ctrl+C to stop)")
    uvicorn.run(create_app(cfg), host=h, port=p, log_level="warning", server_header=False)


PASSWORD = typer.Option(..., prompt=True, hide_input=True, confirmation_prompt=True)


def _users(ctx: typer.Context):
    from vmtool.store.db import make_session_factory

    return make_session_factory(ctx.obj)()


@user_app.command("add")
def user_add(ctx: typer.Context, username: str, password: str = PASSWORD) -> None:
    """Create a VM-team admin user."""
    from vmtool.web import auth

    with _users(ctx) as s:
        try:
            auth.create_user(s, username, password, admin=True)
        except auth.UserError as e:
            typer.echo(str(e), err=True)
            raise typer.Exit(EXIT_ERROR)
    typer.echo(f"user {username.lower()} created")


@user_app.command("passwd")
def user_passwd(ctx: typer.Context, username: str, password: str = PASSWORD) -> None:
    """Set a new password (logs the user out everywhere)."""
    from vmtool.web import auth

    with _users(ctx) as s:
        try:
            auth.set_password(s, username, password)
        except auth.UserError as e:
            typer.echo(str(e), err=True)
            raise typer.Exit(EXIT_ERROR)
    typer.echo("password changed")


@user_app.command("disable")
def user_disable(ctx: typer.Context, username: str,
                 enable: bool = typer.Option(False, "--enable", help="Re-enable instead.")) -> None:
    """Disable (or --enable) a user."""
    from vmtool.web import auth

    with _users(ctx) as s:
        try:
            auth.set_active(s, username, enable)
        except auth.UserError as e:
            typer.echo(str(e), err=True)
            raise typer.Exit(EXIT_ERROR)
    typer.echo(f"user {username.lower()} {'enabled' if enable else 'disabled'}")


@user_app.command("list")
def user_list(ctx: typer.Context) -> None:
    from sqlalchemy import select

    from vmtool.store.models import User

    with _users(ctx) as s:
        for u in s.scalars(select(User).order_by(User.username)):
            typer.echo(f"{u.username:<20} {'admin' if u.is_admin else 'read-only':<10} "
                       f"{'active' if u.active else 'disabled':<9} last login {u.last_login or '-'}")


def _cli_user() -> str:
    import getpass

    try:
        return f"cli:{getpass.getuser()}"
    except Exception:  # noqa: BLE001
        return "cli"


def _review_call(ctx: typer.Context, fn, *args):
    from vmtool.core.review import ReviewError
    from vmtool.store.db import make_session_factory

    with make_session_factory(ctx.obj)() as s:
        try:
            return fn(s, *args)
        except ReviewError as e:
            typer.echo(str(e), err=True)
            raise typer.Exit(EXIT_ERROR)


@review_app.command("list")
def review_list(ctx: typer.Context, cycle: Optional[str] = typer.Option(None, "--cycle")) -> None:
    """Pending suggestions, highest confidence first."""
    from vmtool.core.review import pending

    rows = _review_call(ctx, lambda s: pending(s, cycle))
    if not rows:
        typer.echo("nothing waiting for review")
        return
    for sg in rows:
        if sg.kind == "alias":
            typer.echo(f"#{sg.id:<5} {sg.cycle_id} alias  {sg.level:<6} {sg.confidence:.2f}  "
                       f"'{sg.suggested['variant']}' -> '{sg.suggested['group']}'  ({sg.reason})")
        else:
            v = sg.suggested
            typer.echo(f"#{sg.id:<5} {sg.cycle_id} row {sg.row_number:<4} {sg.features.get('asset')!s:<14} "
                       f"{sg.level:<6} {sg.confidence:.2f}  {v.get('group') or '?'} / {v.get('owner') or '?'} / "
                       f"{v.get('owner_mail') or '?'}  [tier {sg.tier}: {sg.source}] {sg.reason}")


@review_app.command("approve")
def review_approve(ctx: typer.Context, suggestion_id: int) -> None:
    from vmtool.core.review import approve

    d = _review_call(ctx, lambda s: approve(s, ctx.obj, suggestion_id, _cli_user()))
    typer.echo(f"#{suggestion_id} approved: {d.note}")


@review_app.command("reject")
def review_reject(ctx: typer.Context, suggestion_id: int, note: Optional[str] = typer.Option(None, "--note")) -> None:
    from vmtool.core.review import reject

    d = _review_call(ctx, lambda s: reject(s, suggestion_id, _cli_user(), note))
    typer.echo(f"#{suggestion_id} {d.note}")


@review_app.command("correct")
def review_correct(ctx: typer.Context, suggestion_id: int, group: str = typer.Option(..., "--group"),
                   owner: str = typer.Option(..., "--owner"), mail: str = typer.Option(..., "--mail")) -> None:
    from vmtool.core.review import correct

    d = _review_call(ctx, lambda s: correct(s, ctx.obj, suggestion_id, _cli_user(), group, owner, mail))
    typer.echo(f"#{suggestion_id} corrected: {d.note}")


@review_app.command("outcome")
def review_outcome(ctx: typer.Context, suggestion_id: int,
                   outcome: str = typer.Argument(..., help="misrouted | confirmed")) -> None:
    """Record what happened after an inferred owner was used (e.g. the group said it is not theirs)."""
    from vmtool.core.review import set_outcome

    d = _review_call(ctx, lambda s: set_outcome(s, suggestion_id, outcome, _cli_user()))
    typer.echo(f"#{suggestion_id} {d.note}")


@review_app.command("rules")
def review_rules(ctx: typer.Context) -> None:
    """Pattern rules: proposed, active and rejected."""
    from sqlalchemy import select

    from vmtool.store.models import PatternRule

    rules = _review_call(ctx, lambda s: list(s.scalars(select(PatternRule).order_by(PatternRule.status, PatternRule.id))))
    if not rules:
        typer.echo("no pattern rules yet (they are proposed when several approvals share an asset pattern)")
    for r in rules:
        prec = f"{r.precision:.0%}" if r.precision is not None else "-"
        typer.echo(f"#{r.id:<4} {r.status:<9} {r.pattern:<16} -> {r.group:<28} support {r.support}, precision {prec}")


@review_app.command("rule-accept")
def review_rule_accept(ctx: typer.Context, rule_id: int) -> None:
    from vmtool.core.review import decide_rule

    r = _review_call(ctx, lambda s: decide_rule(s, rule_id, True, _cli_user()))
    typer.echo(f"rule #{r.id} {r.pattern} -> {r.group} is active")


@review_app.command("rule-reject")
def review_rule_reject(ctx: typer.Context, rule_id: int) -> None:
    from vmtool.core.review import decide_rule

    r = _review_call(ctx, lambda s: decide_rule(s, rule_id, False, _cli_user()))
    typer.echo(f"rule #{r.id} rejected")


@review_app.command("accuracy")
def review_accuracy(ctx: typer.Context, cycle: Optional[str] = typer.Option(None, "--cycle")) -> None:
    """Suggestions per tier/source/level and their approval rate."""
    from vmtool.core.review import accuracy

    acc = _review_call(ctx, lambda s: accuracy(s, cycle))
    typer.echo(f"suggestions: {acc['total']}" + (f" (cycle {cycle})" if cycle else " (all cycles)"))
    for title in ("by_tier", "by_source", "by_level", "by_model"):
        if not acc[title]:
            continue
        typer.echo(f"\n{title.replace('_', ' ')}:")
        typer.echo(f"  {'':<28} {'total':>5} {'auto':>5} {'pend':>5} {'appr':>5} {'corr':>5} {'rej':>5} {'inval':>5} "
                   f"{'misr':>5}  approval rate")
        for r in acc[title]:
            rate = f"{r['approval_rate']:.0%}" if r["approval_rate"] is not None else "-"
            typer.echo(f"  {str(r['key']):<28} {r['total']:>5} {r['auto_applied']:>5} {r['pending']:>5} "
                       f"{r['approved']:>5} {r['corrected']:>5} {r['rejected']:>5} {r['invalid']:>5} "
                       f"{r['misrouted']:>5}  {rate}")


@app.command()
def replay(ctx: typer.Context, cycle: str = typer.Option(..., "--cycle"),
           threshold_high: Optional[float] = typer.Option(None, "--threshold-high"),
           threshold_medium: Optional[float] = typer.Option(None, "--threshold-medium"),
           auto_apply_high: Optional[bool] = typer.Option(None, "--auto-apply-high/--no-auto-apply-high"),
           model: Optional[str] = typer.Option(None, "--model", help="Use this LLM model (turns tier 3 on)."),
           llm: Optional[bool] = typer.Option(None, "--llm/--no-llm", help="Force tier 3 on/off."),
           out: Optional[Path] = typer.Option(None, "--out", help="Report path (default: cycle folder/replay/).")) -> None:
    """Re-run owner resolution for a past cycle with other settings and report what would change."""
    from vmtool.core.pipeline import make_llm
    from vmtool.core.replay import ReplayError, default_path, write_replay
    from vmtool.core.replay import replay as do_replay
    from vmtool.store.db import make_session_factory

    cfg: Config = ctx.obj.model_copy(deep=True)
    if threshold_high is not None:
        cfg.resolution.threshold_high = threshold_high
    if threshold_medium is not None:
        cfg.resolution.threshold_medium = threshold_medium
    if auto_apply_high is not None:
        cfg.resolution.auto_apply_high = auto_apply_high
    if model:
        cfg.llm.model, cfg.llm.enabled, cfg.resolution.tier3_enabled = model, True, True
    if llm is not None:
        cfg.resolution.tier3_enabled = llm
        cfg.llm.enabled = llm or cfg.llm.enabled
    with make_session_factory(cfg)() as s:
        try:
            res = do_replay(s, cfg, cycle, make_llm(cfg))
        except ReplayError as e:
            typer.echo(str(e), err=True)
            raise typer.Exit(EXIT_ERROR)
    path = write_replay(res, out or default_path(cfg, cycle))
    typer.echo(f"replay of cycle {cycle} with {res.settings}")
    for k, v in res.summary.items():
        typer.echo(f"  {k:<20} {v}")
    typer.echo(f"report: {path}")


@app.command()
def version() -> None:
    typer.echo(f"{APP_NAME} {__version__}")


@dev_app.command("make-fixtures")
def make_fixtures(out_dir: Path = typer.Argument(Path("tests/fixtures")),
                  rows: int = typer.Option(400), seed: int = typer.Option(7)) -> None:
    """Write the 7-row sample and the synthetic messy master sheet."""
    from vmtool.devtools import synthetic

    paths = synthetic.write_all(out_dir, rows=rows, seed=seed)
    for p in paths:
        typer.echo(str(p))


@dev_app.command("demo")
def demo(out_dir: Path = typer.Argument(Path(".demo"))) -> None:
    """Build a demo data folder: two cycles, fake-sent mail, replies/OOO/bounce, and a demo login.

    Uses FakeProvider only. The demo password is written to <out_dir>/demo-login.txt.
    """
    import secrets

    from vmtool.devtools import synthetic

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "config.yaml").write_text(
        "paths:\n  data_root: data\nmail:\n  provider: fake\n  dry_run: false\n  cc: [vm-team@example.com]\n"
        "  vm_team_alert: [vm-team@example.com]\n", encoding="utf-8")
    cfg = load_config(out_dir / "config.yaml")
    paths = synthetic.write_all(out_dir / "sheets")
    run_pipeline(paths[1], cfg, RunOptions(send=True))
    res = run_pipeline(paths[2], cfg, RunOptions(send=True))
    synthetic.write_demo_mail(cfg, res.cycle_id)
    from vmtool import jobs
    from vmtool.store.db import make_session_factory
    from vmtool.web import auth

    jobs.track(cfg)
    password = secrets.token_urlsafe(12)
    with make_session_factory(cfg)() as s:
        try:
            auth.create_user(s, "demo", password)
        except auth.UserError:
            auth.set_password(s, "demo", password)
    (out_dir / "demo-login.txt").write_text(f"username: demo\npassword: {password}\n", encoding="utf-8")
    typer.echo(f"demo ready: {APP_NAME} -c {out_dir / 'config.yaml'} web   (login in {out_dir / 'demo-login.txt'})")


if __name__ == "__main__":
    app()
