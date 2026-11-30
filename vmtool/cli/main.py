"""Command line interface.

Exit codes: 0 success, 1 error, 2 hard stop (nothing sent), 3 another run in progress.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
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
    except FileNotFoundError as e:
        if ctx.invoked_subcommand != "setup":
            typer.echo(f"{e}\nRun `{APP_NAME} setup` first - it creates the config file.", err=True)
            raise typer.Exit(EXIT_ERROR)
        from vmtool.config import Config as _Config
        from vmtool.config import _resolve_paths

        target = Path(config or os.environ.get(CONFIG_ENV_VAR) or "config.yaml").resolve()
        cfg = _resolve_paths(_Config(), target.parent)  # setup creates the file
    except Exception as e:  # noqa: BLE001
        typer.echo(f"config error: {e}", err=True)
        raise typer.Exit(EXIT_ERROR)
    _setup_logging(cfg, verbose)
    ctx.obj = cfg
    ctx.meta["config_path"] = Path(config or os.environ.get(CONFIG_ENV_VAR) or "config.yaml").resolve()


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
            from vmtool.core import portal as group_portal

            group_portal.refresh(s, cfg, c.id)  # the dashboards show "sent"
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
            processed = dispatch(s, cfg)
            for m in processed:
                typer.echo(f"{m.tracking_id} {m.status} {m.error or ''}")
            if processed and cfg.portal.enabled:
                from vmtool.core import portal as group_portal

                for cid in {m.cycle_id for m in processed if m.cycle_id}:
                    group_portal.refresh(s, cfg, cid)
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


class _Stopped(Exception):
    pass


def _port_busy_message(cfg: Config, url: str) -> str:
    """Say who holds the dashboard port: this same setup, another vmtool, or another program."""
    import urllib.request

    from vmtool.web.app import _config_id

    port = cfg.web.port
    fix = f"close that window, or move this copy to another port with:  {APP_NAME} setup --port {port + 1}"
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url + "healthz", timeout=2) as r:
            app_name, cid = r.headers.get("X-App"), r.headers.get("X-Config-Id")
    except Exception:  # noqa: BLE001
        app_name = cid = None
    if app_name == APP_NAME and cid == _config_id(cfg):
        return f"{APP_NAME} is already running with these settings (another window). Open {url}"
    if app_name == APP_NAME:
        return (f"Port {port} is used by a different {APP_NAME} copy (another data folder, e.g. the demo). "
                f"Either {fix}")
    return f"Port {port} is used by another program. Either {fix}"


def _ask_bool(value: bool | None, question: str, default: bool, yes: bool) -> bool:
    if value is not None:
        return value
    return default if yes else typer.confirm(question, default=default)


def _ask_text(value: str | None, question: str, default: str, yes: bool) -> str:
    if value is not None:
        return value
    return default if yes else typer.prompt(question, default=default, show_default=bool(default))


@app.command()
def setup(
    ctx: typer.Context,
    yes: bool = typer.Option(False, "--yes", help="Use the defaults for anything not given; ask nothing."),
    outlook: Optional[bool] = typer.Option(None, "--outlook/--no-outlook", help="Send through classic Outlook."),
    sending_account: Optional[str] = typer.Option(None, help="Outlook account that sends."),
    shared_mailbox: Optional[str] = typer.Option(None, help="Shared mailbox to send from (optional)."),
    report_to: Optional[str] = typer.Option(None, help="VM team address(es) for reports and alerts, comma-separated."),
    cc_team: Optional[bool] = typer.Option(None, "--cc-team/--no-cc-team", help="CC the VM team on group e-mails."),
    test_mode: Optional[bool] = typer.Option(None, "--test-mode/--live", help="Drafts only (test) or really send."),
    inbox: Optional[str] = typer.Option(None, help="Folder where master sheets are dropped."),
    port: Optional[int] = typer.Option(None, help="Dashboard port (default 8080); use if 8080 is taken."),
    portal_folder: Optional[str] = typer.Option(None, help="Folder for support-group dashboards ('' = off)."),
    username: Optional[str] = typer.Option(None, help="Dashboard login to create."),
    password: Optional[str] = typer.Option(None, hidden=True),
    shortcuts: Optional[bool] = typer.Option(None, "--shortcuts/--no-shortcuts", help="Create desktop shortcuts."),
    autostart: Optional[bool] = typer.Option(None, "--autostart/--no-autostart", help="Start when you log on."),
    start_now: Optional[bool] = typer.Option(None, "--start/--no-start", help="Start the tool when setup is done."),
    desktop: Optional[Path] = typer.Option(None, hidden=True),
    startup: Optional[Path] = typer.Option(None, hidden=True),
) -> None:
    """One-time setup: a few questions, then everything is configured. Run again to change answers."""
    from vmtool import setup_wizard as sw
    from vmtool.store.db import make_session_factory
    from vmtool.web import auth

    old: Config = ctx.obj
    cfg_path: Path = ctx.meta["config_path"]
    say = typer.echo
    say(f"\n{APP_NAME} setup - answer a few questions (press Enter to keep the value in brackets).\n")

    say("1. E-mail")
    use_outlook = _ask_bool(outlook, "   Send e-mails through classic Outlook on this PC?", old.mail.provider == "outlook"
                            or os.name == "nt", yes)
    account = shared = None
    accounts = sw.outlook_accounts() if use_outlook else None
    if use_outlook and accounts == []:
        say("   Classic Outlook has no mail account on this PC. The tool can only send through classic Outlook\n"
            "   (the 'new Outlook' cannot be automated), so on this PC it would not be able to send.")
        use_outlook = not _ask_bool(None if outlook is None else not outlook,
                                    "   Use test mode instead (e-mails saved as files, nothing sent)?", True, yes)
        if use_outlook:
            say("   OK - set up classic Outlook with the sending account before the first run.")
    if use_outlook:
        if accounts:
            say("   Outlook accounts on this PC: " + ", ".join(accounts))
        account = _ask_text(sending_account, "   Account that sends (blank = Outlook's default)",
                            old.mail.sending_account or (accounts[0] if accounts and len(accounts) == 1
                                                         and "@" in accounts[0] else ""), yes) or None
        shared = _ask_text(shared_mailbox, "   Shared mailbox to send from (blank = none)",
                           old.mail.send_on_behalf_of or "", yes) or None
    team = _ask_text(report_to, "   VM team address(es) for run reports and alerts (comma-separated)",
                     ", ".join(old.mail.vm_team_alert), yes)
    team_list = [x.strip() for x in team.replace(";", ",").split(",") if x.strip()]
    from vmtool.core.text import parse_emails

    bad = [x for x in team_list if not parse_emails(x)[0]]
    if bad:
        say(f"   Not an e-mail address: {', '.join(bad)}", err=True)
        raise typer.Exit(EXIT_ERROR)
    cc = _ask_bool(cc_team, "   CC the VM team on every group e-mail?", bool(old.mail.cc) or not old.mail.vm_team_alert,
                   yes) if team_list else False
    test = _ask_bool(test_mode, "   Start in TEST mode (e-mails only created as drafts, nothing sent)?",
                     old.mail.dry_run, yes)

    say("\n2. Inbox folder")
    default_inbox = str(old.paths.inbox or "")
    inbox_ans = _ask_text(inbox, "   Folder where you will drop master sheets (blank = data\\inbox here)",
                          default_inbox, yes) or None

    say("\n   Support-group dashboards: one Excel file per group, for example in a SharePoint library\n"
        "   synced to this PC. Each group's folder must be shared with that group only.")
    current = str(old.portal.folder or "") if old.portal.enabled else ""
    portal_ans = _ask_text(portal_folder, "   Folder for group dashboards (blank = off)", current, yes)
    answers = sw.Answers(outlook=use_outlook, sending_account=account, shared_mailbox=shared, report_to=team_list,
                         cc_team=cc, test_mode=test, inbox=inbox_ans, port=port, portal=portal_ans.strip().strip('"'))
    try:
        cfg = sw.write_config(cfg_path, answers)
    except Exception as e:  # noqa: BLE001
        say(f"   Could not save the settings: {e}", err=True)
        raise typer.Exit(EXIT_ERROR)
    cfg.inbox_dir.mkdir(parents=True, exist_ok=True)
    ctx.obj = cfg

    say("\n3. Dashboard login")
    with make_session_factory(cfg)() as s:
        from sqlalchemy import func, select

        from vmtool.store.models import User

        n_users = s.scalar(select(func.count(User.id))) or 0
        name = username
        if name is None and not yes:
            name = typer.prompt("   Username to create (blank = skip)", default="" if n_users else "admin",
                                show_default=not n_users) or None
        if name:
            if s.scalars(select(User).where(User.username == name.strip().lower())).first():
                say(f"   User {name} already exists - kept.")
            else:
                pw = password or typer.prompt("   Password (min 10 characters)", hide_input=True,
                                              confirmation_prompt=True)
                try:
                    auth.create_user(s, name, pw)
                    say(f"   Created user {name.strip().lower()}.")
                except auth.UserError as e:
                    say(f"   {e}. Create it later with: {APP_NAME} user add <name>", err=True)
        elif not n_users:
            say(f"   Skipped. Create one later with: {APP_NAME} user add <name>")

    say("\n4. Shortcuts and auto-start")
    project_dir = Path.cwd()
    launcher = sw.write_launcher(project_dir, cfg_path)
    made: list[Path] = []
    if _ask_bool(shortcuts, "   Put shortcuts on the desktop (Dashboard, Inbox, Start)?", True, yes):
        made = sw.make_shortcuts(desktop or sw.desktop_dir(), cfg, launcher)
    auto = _ask_bool(autostart, "   Start automatically when you log on to Windows?", True, yes)
    auto_path = sw.install_autostart(startup or sw.startup_dir(), launcher) if auto else None
    if not auto:
        sw.remove_autostart(startup or sw.startup_dir())

    say(f"\nDone. Settings saved in {cfg_path}")
    say(f"  Drop master sheets in:  {cfg.inbox_dir}")
    say(f"  Dashboard:              {sw.dashboard_url(cfg)}")
    say(f"  Mode:                   {'TEST (drafts only)' if test else 'LIVE (e-mails are sent)'}")
    if made:
        say("  Desktop shortcuts:      " + ", ".join(p.name for p in made))
    say(f"  Auto-start at logon:    {'yes' if auto_path else 'no'}")
    if test:
        say(f"  When the drafts look right, run `{APP_NAME} setup` again and answer 'no' to TEST mode.")
    if _ask_bool(start_now, "\nStart it now?", True, yes):
        start(ctx, open_browser=True, banner=True)


@app.command()
def start(ctx: typer.Context, open_browser: bool = typer.Option(False, "--open", help="Open the dashboard in the browser."),
          banner: bool = typer.Option(True, hidden=True)) -> None:
    """Run everything: inbox watching, reply checks, reminders and the dashboard. Leave the window open."""
    import threading
    import webbrowser

    import uvicorn

    from vmtool.scheduler.loop import Scheduler
    from vmtool.setup_wizard import EXIT_ALREADY_RUNNING, dashboard_url
    from vmtool.web.app import create_app

    cfg: Config = ctx.obj
    stop = threading.Event()
    notes: list[str] = []

    def sleeper(seconds: float) -> None:
        if stop.wait(seconds):
            raise _Stopped

    def worker() -> None:
        try:
            Scheduler(cfg).run_forever(sleep=sleeper, echo=lambda line: None if line.startswith(f"{APP_NAME} watch:")
                                       else typer.echo(line))
        except _Stopped:
            pass
        except LockBusy:
            notes.append("busy")
            typer.echo("note: another window is already processing the inbox; this one only serves the dashboard",
                       err=True)
        except Exception as e:  # noqa: BLE001
            typer.echo(f"background jobs stopped: {e} (see the log)", err=True)

    url = dashboard_url(cfg)
    if banner:
        mode = "TEST - e-mails are only created as drafts" if cfg.mail.dry_run else "LIVE - e-mails are sent"
        mail = (f"Outlook ({cfg.mail.sending_account or 'default account'})" if cfg.mail.provider == "outlook"
                else f"test files in {cfg.data_root / 'outbox'}")
        typer.echo(f"\n  {APP_NAME} is running.\n"
                   f"  Dashboard:              {url}\n"
                   f"  Drop master sheets in:  {cfg.inbox_dir}\n"
                   f"  Mode:                   {mode}\n"
                   f"  E-mail:                 {mail}\n"
                   + ("" if cfg.watcher.enabled else "  NOTE: inbox watching is off (watcher.enabled: false)\n")
                   + "\n  Keep this window open (you can minimise it). Close it or press Ctrl+C to stop.\n")
    t = threading.Thread(target=worker, daemon=True, name=f"{APP_NAME}-jobs")
    t.start()
    if open_browser:
        threading.Timer(1.5, webbrowser.open, [url]).start()
    try:
        uvicorn.run(create_app(cfg), host=cfg.web.host, port=cfg.web.port, log_level="warning", server_header=False,
                    **_tls_kwargs(cfg))
    except SystemExit:
        stop.set()
        typer.echo(_port_busy_message(cfg, url), err=True)
        raise typer.Exit(EXIT_ALREADY_RUNNING)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        t.join(timeout=10)
    typer.echo("stopped")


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


def _tls_kwargs(cfg: Config, cert: "Optional[Path]" = None, key: "Optional[Path]" = None) -> dict:
    """uvicorn ssl kwargs from the --ssl-* options or config; empty dict means plain HTTP.

    Raises typer.Exit if only one of cert/key is given (both are needed for HTTPS).
    """
    cert = cert or cfg.web.ssl_certfile
    key = key or cfg.web.ssl_keyfile
    if cert and key:
        return {"ssl_certfile": str(cert), "ssl_keyfile": str(key)}
    if cert or key:
        typer.echo("HTTPS needs both an SSL certificate and a key (ssl_certfile and ssl_keyfile)", err=True)
        raise typer.Exit(EXIT_ERROR)
    return {}


@app.command()
def web(ctx: typer.Context, host: Optional[str] = typer.Option(None, help="Default: web.host from config."),
        port: Optional[int] = typer.Option(None, help="Default: web.port from config."),
        ssl_certfile: Optional[Path] = typer.Option(None, help="PEM certificate to serve HTTPS (needs --ssl-keyfile)."),
        ssl_keyfile: Optional[Path] = typer.Option(None, help="PEM private key for HTTPS.")) -> None:
    """Run the web UI."""
    import uvicorn

    from vmtool.web.app import create_app

    cfg: Config = ctx.obj
    h, p = host or cfg.web.host, port or cfg.web.port
    tls = _tls_kwargs(cfg, ssl_certfile, ssl_keyfile)
    scheme = "https" if tls else "http"
    typer.echo(f"{APP_NAME} web UI on {scheme}://{h}:{p}/  (Ctrl+C to stop)")
    uvicorn.run(create_app(cfg), host=h, port=p, log_level="warning", server_header=False, **tls)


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


def _refresh_dashboard(cfg: Config, suggestion_id: int) -> None:
    from vmtool.core.portal import refresh_for_suggestion

    res = refresh_for_suggestion(cfg, suggestion_id)
    if res:
        typer.echo(res.summary())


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
    _refresh_dashboard(ctx.obj, suggestion_id)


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
    _refresh_dashboard(ctx.obj, suggestion_id)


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
def portal(ctx: typer.Context, cycle: Optional[str] = typer.Option(None, "--cycle", help="Default: latest run."),
           group: Optional[list[str]] = GROUP) -> None:
    """(Re)write the support-group dashboards for a run."""
    from sqlalchemy import select

    from vmtool.core.lock import run_lock
    from vmtool.core.portal import portal_dir, write_dashboards
    from vmtool.core.text import norm_key
    from vmtool.store import repo
    from vmtool.store.db import make_session_factory
    from vmtool.store.models import SupportGroup

    cfg: Config = ctx.obj
    try:
        with run_lock(cfg.data_root / f"{APP_NAME}.lock", cfg.run.stale_lock_hours), make_session_factory(cfg)() as s:
            c = cycle or getattr(repo.last_completed_cycle(s), "id", None)
            if not c:
                typer.echo("no completed run yet", err=True)
                raise typer.Exit(EXIT_ERROR)
            keys = None
            if group:
                all_groups = list(s.scalars(select(SupportGroup)))
                keys = []
                for sel in group:
                    k = norm_key(sel)
                    hit = [g.key for g in all_groups if k in (g.key, norm_key(g.code), g.slug)]
                    if not hit:
                        typer.echo(f"--group '{sel}' matches no group", err=True)
                        raise typer.Exit(EXIT_ERROR)
                    keys += hit
            res = write_dashboards(s, cfg, c, keys)
    except LockBusy as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(EXIT_BUSY)
    typer.echo(f"run {c}: {res.summary()} in {portal_dir(cfg)}")
    for name, why in res.failed.items():
        typer.echo(f"  failed: {name}: {why}", err=True)
    if not cfg.portal.enabled:
        typer.echo("note: automatic updates are off (portal.enabled). Turn them on with `vmtool setup`.")
    raise typer.Exit(EXIT_ERROR if res.failed else EXIT_OK)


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
