"""Web UI routes. Server-rendered; every page except /login and /healthz needs a session."""

from __future__ import annotations

import io
import json
import re
import zipfile
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote

import yaml
from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from types import SimpleNamespace

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from vmtool import APP_NAME, __version__
from vmtool.config import Config
from vmtool.core import metrics, portal, stats
from vmtool.core.pipeline import EXIT_BUSY, RunOptions, run_pipeline
from vmtool.core.tracking import group_states
from vmtool.core.text import norm_key
from vmtool.store import repo
from vmtool.store.db import make_session_factory
from vmtool.store.models import (Cycle, Finding, InboundMessage, OutboundMessage, PatternRule, Suggestion,
                                 SupportGroup, User)
from vmtool.web import auth, charts

HERE = Path(__file__).resolve().parent
COOKIE = f"{APP_NAME}_session"
CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; object-src 'none'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
# Generated report files (our own HTML, inline styles, no scripts).
FILES_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'none'"


def _followup_rows(s: Session, cfg: Config, cyc: Cycle, pairs: list[tuple[str, str]]) -> tuple[list[dict], dict]:
    """Per assigned group, its follow-up status in this run; plus a totals summary for the member."""
    states = {st.group_key: st for st in group_states(s, cfg, cyc.id)}
    nums = stats.metrics_all(s, cfg, cyc.id, cyc.created_at.date())
    pending = dict(s.execute(
        select(Finding.group_key, func.count()).select_from(Suggestion)
        .join(Finding, Finding.id == Suggestion.finding_id)
        .where(Suggestion.cycle_id == cyc.id, Suggestion.status == "pending", Suggestion.kind == "owner")
        .group_by(Finding.group_key)).all())
    rows: list[dict] = []
    summ = {"groups": len(pairs), "chasing": 0, "open": 0, "overdue": 0, "replied": 0, "pending": 0}
    for key, name in pairs:
        st = states.get(key)
        m = nums.get(key)
        open_, overdue = (m.open, m.overdue) if m else (0, 0)
        pend = int(pending.get(key, 0))
        state = st.state if st else "not mailed"
        replied = bool(st and st.replied_at)
        awaiting = state in ("sent", "reminded")
        chase = awaiting or overdue > 0 or pend > 0
        rows.append({"name": name, "code": st.code if st else "", "state": state, "open": open_, "overdue": overdue,
                     "pending": pend, "chase": chase, "replied": replied,
                     "next_due": st.next_reminder_due if st else None})
        summ["open"] += open_
        summ["overdue"] += overdue
        summ["pending"] += pend
        summ["replied"] += int(replied)
        summ["chasing"] += int(chase)
    rows.sort(key=lambda r: (not r["chase"], -r["overdue"], (r["name"] or "").casefold()))
    return rows, summ


class NeedLogin(Exception):
    pass


@dataclass
class Ctx:
    user: User
    csrf: str


def create_app(cfg: Config) -> FastAPI:
    app = FastAPI(title=APP_NAME, docs_url=None, redoc_url=None, openapi_url=None)
    SessionLocal = make_session_factory(cfg)
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.globals.update(app_name=APP_NAME, version=__version__, hbar=charts.hbar,
                                 stacked=charts.stacked_columns, sev_class=charts.css_class)
    templates.env.filters["dt"] = lambda d: d.strftime("%Y-%m-%d %H:%M") if d else ""
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    throttle = auth.Throttle()
    app.state.cfg = cfg

    @app.middleware("http")
    async def headers(request: Request, call_next):
        resp: Response = await call_next(request)
        resp.headers.setdefault("Content-Security-Policy", CSP)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["X-Frame-Options"] = "DENY"
        if not request.url.path.startswith("/static/"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.exception_handler(NeedLogin)
    async def need_login(request: Request, _: NeedLogin):
        nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(f"/login?next={quote(nxt)}", status_code=303)

    def db() -> Iterator[Session]:
        with SessionLocal() as s:
            yield s

    def ctx(request: Request, s: Session = Depends(db)) -> Ctx:
        found = auth.load_session(s, request.cookies.get(COOKIE))
        if not found:
            raise NeedLogin()
        return Ctx(found[0], found[1].csrf)

    def check_csrf(c: Ctx, token: str) -> None:
        if not token or token != c.csrf:
            raise NeedLogin()  # stale or forged form: make the user log in again

    def page(request: Request, name: str, c: Ctx | None, nav: str = "", **data: Any) -> HTMLResponse:
        return templates.TemplateResponse(request, name, {"ctx": c, "nav": nav, "cfg": cfg, **data})

    # --- auth ---------------------------------------------------------------
    @app.get("/healthz", response_class=PlainTextResponse)
    def healthz() -> PlainTextResponse:
        # The config file name lets `start` tell "this same setup is already running" from "some other copy".
        return PlainTextResponse("ok", headers={"X-App": APP_NAME, "X-Config-Id": _config_id(cfg)})

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, next: str = "/", s: Session = Depends(db)):
        no_users = s.scalar(select(func.count(User.id))) == 0
        return page(request, "login.html", None, next=_safe_next(next), no_users=no_users, error=None)

    @app.post("/login")
    def login(request: Request, username: str = Form(""), password: str = Form(""), next: str = Form("/"),
              s: Session = Depends(db)):
        key = username.strip().lower()
        if throttle.blocked(key):
            return page(request, "login.html", None, next=_safe_next(next), no_users=False,
                        error="Too many failed attempts. Wait a few minutes and try again.")
        u = auth.authenticate(s, username, password)
        if u is None:
            throttle.fail(key)
            repo.add_event(s, None, "web_login_failed", level="warn", username=key)
            s.commit()
            return page(request, "login.html", None, next=_safe_next(next), no_users=False,
                        error="Wrong username or password.")
        throttle.reset(key)
        token, _ = auth.start_session(s, u, cfg.web.session_hours)
        repo.add_event(s, None, "web_login", username=u.username)
        s.commit()
        resp = RedirectResponse(_safe_next(next), status_code=303)
        resp.set_cookie(COOKIE, token, httponly=True, samesite="strict", secure=cfg.web.cookie_secure,
                        max_age=int(cfg.web.session_hours * 3600), path="/")
        return resp

    @app.post("/logout")
    def logout(request: Request, csrf: str = Form(""), c: Ctx = Depends(ctx), s: Session = Depends(db)):
        check_csrf(c, csrf)
        auth.end_session(s, request.cookies.get(COOKIE))
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(COOKIE, path="/")
        return resp

    # --- dashboards ------------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    def overview(request: Request, cycle: str | None = None, c: Ctx = Depends(ctx), s: Session = Depends(db)):
        cyc = _pick_cycle(s, cycle)
        if cyc is None:
            return page(request, "empty.html", c, "overview")
        d = _cycle_data(s, cfg, cyc)
        return page(request, "overview.html", c, "overview", **d, cycles=_cycle_choices(s))

    @app.get("/groups/{code}", response_class=HTMLResponse)
    def group_page(request: Request, code: str, cycle: str | None = None, c: Ctx = Depends(ctx),
                   s: Session = Depends(db)):
        g = s.scalars(select(SupportGroup).where(SupportGroup.code == code.upper())).first()
        cyc = _pick_cycle(s, cycle)
        if g is None or cyc is None:
            return page(request, "notfound.html", c, what=f"group {code}")
        as_of = cyc.created_at.date()
        snap = stats.get_snapshot(s, cfg, cyc)
        prev_id = snap["diff"]["overall"].get("previous_cycle")
        state = next((st for st in group_states(s, cfg, cyc.id) if st.group_key == g.key), None)
        flt = request.query_params.get("show", "")
        try:
            pg = max(1, int(request.query_params.get("page", "1")))
        except ValueError:
            pg = 1
        rows, total = _open_findings_page(s, cfg, cyc.id, g.key, as_of, flt, pg)
        return page(
            request, "group.html", c, "overview", group=g, cycle=cyc, cycles=_cycle_choices(s),
            m=stats.snap_metrics(snap, g.key),
            diff=stats.as_diff(snap["diff"]["groups"].get(g.key), prev_id),
            state=state, findings=rows, findings_total=total, page_no=pg, page_size=PAGE_SIZE,
            show=flt if flt in SHOW_FILTERS else "", show_label=SHOW_FILTERS.get(flt, ""), show_filters=SHOW_FILTERS,
            as_of=as_of, overdue={f.id for f in rows if metrics.is_overdue(f, cfg, as_of)},
            outbound=list(s.scalars(select(OutboundMessage).where(OutboundMessage.cycle_id == cyc.id,
                                                                  OutboundMessage.group_key == g.key)
                                    .order_by(OutboundMessage.id))),
            inbound=list(s.scalars(select(InboundMessage).where(InboundMessage.cycle_id == cyc.id,
                                                                InboundMessage.group_key == g.key)
                                   .order_by(InboundMessage.received_at))),
            trend=_trend(s, cfg, cyc, g.key),
        )

    # --- cycles ---------------------------------------------------------------
    @app.get("/cycles", response_class=HTMLResponse)
    def cycles(request: Request, c: Ctx = Depends(ctx), s: Session = Depends(db)):
        return page(request, "cycles.html", c, "cycles", cycles=repo.recent_cycles(s, limit=200))

    @app.get("/cycles/{cid}", response_class=HTMLResponse)
    def cycle_detail(request: Request, cid: str, c: Ctx = Depends(ctx), s: Session = Depends(db)):
        cyc = s.get(Cycle, cid)
        if cyc is None:
            return page(request, "notfound.html", c, what=f"cycle {cid}")
        held_q = select(Finding).where(Finding.cycle_id == cid, Finding.held_reason.is_not(None))
        mism_q = stats.mismatch_query(cid)
        if cyc.status in ("completed", "closed"):  # counts come from the stored snapshot
            snap = stats.get_snapshot(s, cfg, cyc)
            held_total, mism_total = stats.snap_metrics(snap).held, snap.get("mismatches", 0)
        else:  # stopped runs have no findings stored: counting is instant
            held_total = s.scalar(select(func.count()).select_from(held_q.subquery())) or 0
            mism_total = s.scalar(select(func.count()).select_from(mism_q.subquery())) or 0
        held = list(s.scalars(held_q.order_by(Finding.row_number).limit(LIST_LIMIT))) if held_total else []
        mism = list(s.scalars(mism_q.order_by(Finding.row_number).limit(LIST_LIMIT))) if mism_total else []
        states = group_states(s, cfg, cid) if cyc.status in ("completed", "closed") else []
        groups = {g.key: g for g in s.scalars(select(SupportGroup))}
        d = cfg.cycles_dir / cid
        files = sorted(p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file()) if d.is_dir() else []
        from vmtool.core.pipeline import input_copy_path

        can_rerun = (cyc.status == "hard_stop" and cyc.hard_stop_code == "anomaly"
                     and input_copy_path(cfg, cid, cyc.source_filename).is_file()
                     and repo.completed_cycle_with_hash(s, cyc.file_hash) is None)
        return page(request, "cycle.html", c, "cycles", cycle=cyc, summary=cyc.summary or {}, held=held,
                    held_total=held_total, mismatches=mism, mism_total=mism_total, list_limit=LIST_LIMIT,
                    states=states, groups=groups, files=files, can_rerun=can_rerun, drafts=len(_cycle_drafts(s, cid)),
                    messages=repo.messages_for_cycle(s, cid), msg=request.query_params.get("msg"))

    def _cycle_drafts(s: Session, cid: str) -> list[tuple[str, Path]]:
        """The .eml files written for this run (local 'fake' mail mode), named by group/kind for the zip."""
        rows = s.scalars(select(OutboundMessage).where(
            OutboundMessage.cycle_id == cid, OutboundMessage.provider == "fake",
            OutboundMessage.status.in_(("drafted", "sent")), OutboundMessage.provider_ref.is_not(None))
            .order_by(OutboundMessage.id))
        out: list[tuple[str, Path]] = []
        seen: set[str] = set()
        for m in rows:
            path = Path(m.provider_ref)
            if path.suffix.lower() != ".eml" or not path.is_file():
                continue
            base = re.sub(r"[^A-Za-z0-9._-]+", "_", (m.tracking_id or m.kind or "message").strip("[] ")) or "message"
            if m.kind == "reminder" and m.reminder_no:
                base += f"_reminder{m.reminder_no}"
            name, n = f"{base}.eml", 2
            while name in seen:
                name, n = f"{base}_{n}.eml", n + 1
            seen.add(name)
            out.append((name, path))
        return out

    @app.get("/cycles/{cid}/drafts.zip")
    def cycle_drafts(cid: str, c: Ctx = Depends(ctx), s: Session = Depends(db)):
        if not re.fullmatch(r"[0-9]{8}-[0-9]{2}", cid):
            return PlainTextResponse("not found", status_code=404)
        items = _cycle_drafts(s, cid)
        if not items:
            return PlainTextResponse("No draft e-mails for this run.", status_code=404)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for name, path in items:
                z.write(path, arcname=name)
        resp = Response(content=buf.getvalue(), media_type="application/zip")
        resp.headers["Content-Disposition"] = f'attachment; filename="{cid}_drafts.zip"'
        resp.headers["Content-Security-Policy"] = FILES_CSP
        return resp

    @app.post("/cycles/{cid}/rerun")
    def cycle_rerun(cid: str, csrf: str = Form(""), c: Ctx = Depends(ctx), s: Session = Depends(db)):
        from vmtool.core.pipeline import rerun_accepting_anomaly

        check_csrf(c, csrf)
        repo.add_event(s, cid, "web_rerun_accept_anomaly", username=c.user.username)
        s.commit()
        res = rerun_accepting_anomaly(cfg, cid)
        if res.cycle_id is None:
            err = res.message if res.exit_code != EXIT_BUSY else "Another run is in progress. Try again shortly."
            return RedirectResponse(f"/cycles/{cid}?msg={quote(err)}", status_code=303)
        return RedirectResponse(f"/cycles/{res.cycle_id}?msg={quote(res.message)}", status_code=303)

    @app.get("/files/{cid}/{path:path}")
    def files(cid: str, path: str, c: Ctx = Depends(ctx)):
        if not re.fullmatch(r"[0-9]{8}-[0-9]{2}", cid):
            return PlainTextResponse("not found", status_code=404)
        base = (cfg.cycles_dir / cid).resolve()
        target = (base / path).resolve()
        if not target.is_relative_to(base) or not target.is_file():
            return PlainTextResponse("not found", status_code=404)
        inline = target.suffix.lower() == ".html"
        resp = FileResponse(target, filename=target.name, content_disposition_type="inline" if inline else "attachment")
        resp.headers["Content-Security-Policy"] = FILES_CSP
        return resp

    # --- follow-up (VM team members own groups) --------------------------------
    @app.get("/followup", response_class=HTMLResponse)
    def followup(request: Request, c: Ctx = Depends(ctx), s: Session = Depends(db)):
        cyc = repo.last_completed_cycle(s)
        mine = repo.groups_for_user(s, c.user.username)
        rows, summ = (_followup_rows(s, cfg, cyc, mine) if cyc and mine else ([], None))
        team = editor = None
        if c.user.is_admin:
            by_user = repo.assignments_by_user(s)
            if cyc:
                team = [{"user": u, **_followup_rows(s, cfg, cyc, pairs)[1]} for u, pairs in sorted(by_user.items())]
            users = [u.username for u in s.scalars(select(User).where(User.active.is_(True)).order_by(User.username))]
            editor = {"users": users, "groups": repo.known_groups(s),
                      "assigned": {u: [k for k, _ in by_user.get(u, [])] for u in users}}
        return page(request, "followup.html", c, "followup", cyc=cyc, rows=rows, summ=summ, mine=mine, team=team,
                    editor=editor, msg=request.query_params.get("msg"), error=request.query_params.get("error"))

    @app.post("/followup/assign")
    def followup_assign(username: str = Form(""), groups: list[str] = Form([]), csrf: str = Form(""),
                        c: Ctx = Depends(ctx), s: Session = Depends(db)):
        check_csrf(c, csrf)
        if not c.user.is_admin:
            return PlainTextResponse("admin only", status_code=403)
        known = dict(repo.known_groups(s))
        pairs = [(k, known[k]) for k in groups if k in known]
        if username:
            repo.set_user_groups(s, username, pairs)
        return RedirectResponse(f"/followup?msg={quote(f'{username}: {len(pairs)} group(s) assigned')}",
                                status_code=303)

    # --- run now ---------------------------------------------------------------
    @app.get("/run", response_class=HTMLResponse)
    def run_form(request: Request, c: Ctx = Depends(ctx)):
        return page(request, "run.html", c, "run", error=None)

    @app.post("/run", response_class=HTMLResponse)
    def run_now(request: Request, file: UploadFile = File(...), mode: str = Form("run"), real_send: str = Form(""),
                force: str = Form(""), accept_anomaly: str = Form(""), csrf: str = Form(""),
                c: Ctx = Depends(ctx), s: Session = Depends(db)):
        check_csrf(c, csrf)
        name = Path(file.filename or "upload.xlsx").name
        if not name.lower().endswith((".xlsx", ".csv")):
            return page(request, "run.html", c, "run", error="Upload an .xlsx or .csv file.")
        limit = cfg.web.max_upload_mb * 1024 * 1024
        data = file.file.read(limit + 1)
        if len(data) > limit:
            return page(request, "run.html", c, "run", error=f"File is larger than {cfg.web.max_upload_mb} MB.")
        up = cfg.data_root / "uploads"
        up.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name)
        dest = up / f"{datetime.now():%Y%m%d-%H%M%S}_{safe}"
        dest.write_bytes(data)
        opts = RunOptions(force=bool(force), accept_anomaly=bool(accept_anomaly), send=(mode == "run"),
                          dry_run=False if (real_send and not cfg.mail.dry_run) else True)
        repo.add_event(s, None, "web_run", username=c.user.username, file=safe, mode=mode, real_send=not opts.dry_run)
        s.commit()
        res = run_pipeline(dest, cfg, opts)
        if res.cycle_id is None:
            err = res.message if res.exit_code != EXIT_BUSY else "Another run is in progress. Try again shortly."
            return page(request, "run.html", c, "run", error=err)
        return RedirectResponse(f"/cycles/{res.cycle_id}?msg={quote(res.message)}", status_code=303)

    # --- other ----------------------------------------------------------------
    @app.get("/review", response_class=HTMLResponse)
    def review(request: Request, cycle: str | None = None, msg: str | None = None, error: str | None = None,
               c: Ctx = Depends(ctx), s: Session = Depends(db)):
        from vmtool.core import review as rv

        try:
            pg = max(1, int(request.query_params.get("page", "1")))
        except ValueError:
            pg = 1
        total = rv.pending_count(s, cycle or None)
        items = rv.pending(s, cycle or None, limit=PAGE_SIZE, offset=(pg - 1) * PAGE_SIZE)
        recent = list(s.scalars(select(Suggestion).where(Suggestion.status.in_(
            ("approved", "corrected", "rejected", "auto_applied"))).order_by(Suggestion.id.desc()).limit(40)))
        rules = list(s.scalars(select(PatternRule).where(PatternRule.status.in_(("proposed", "active")))
                               .order_by(PatternRule.status.desc(), PatternRule.id)))
        groups = sorted({g.name for g in s.scalars(select(SupportGroup))}, key=str.casefold)
        owners = sorted(s.scalars(select(Finding.owner).where(Finding.owner.is_not(None),
                                                              Finding.held_reason.is_(None)).distinct().limit(2000)),
                        key=str.casefold)
        return page(request, "review.html", c, "review", items=items, total=total, page_no=pg,
                    pages=max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE), recent=recent, rules=rules, groups=groups,
                    owners=owners, acc=rv.accuracy(s, cycle or None), cycle=cycle or "", msg=msg, error=error,
                    cycles=_cycle_choices(s))

    @app.post("/review/{sid}/{action}")
    def review_action(sid: int, action: str, background: BackgroundTasks, csrf: str = Form(""), group: str = Form(""), owner: str = Form(""),
                      mail: str = Form(""), note: str = Form(""), back: str = Form(""),
                      c: Ctx = Depends(ctx), s: Session = Depends(db)):
        from vmtool.core import review as rv

        check_csrf(c, csrf)
        user = c.user.username
        try:
            if action == "approve":
                d = rv.approve(s, cfg, sid, user)
            elif action == "reject":
                d = rv.reject(s, sid, user, note or None)
            elif action == "correct":
                d = rv.correct(s, cfg, sid, user, group, owner, mail)
            elif action in ("misrouted", "confirmed"):
                d = rv.set_outcome(s, sid, action, user)
            else:
                return PlainTextResponse("unknown action", status_code=400)
            if action in ("approve", "correct"):  # after the response, so a big group does not delay the click
                background.add_task(portal.refresh_for_suggestion, cfg, sid)
            dest = f"/review?msg={quote(f'#{sid}: {d.note}')}"
        except rv.ReviewError as e:
            dest = f"/review?error={quote(f'#{sid}: {e}')}"
        if back:
            dest += f"&cycle={quote(back)}"
        return RedirectResponse(dest, status_code=303)

    @app.post("/rules/{rid}/{action}")
    def rule_action(rid: int, action: str, csrf: str = Form(""), c: Ctx = Depends(ctx), s: Session = Depends(db)):
        from vmtool.core import review as rv

        check_csrf(c, csrf)
        if action not in ("accept", "reject"):
            return PlainTextResponse("unknown action", status_code=400)
        try:
            r = rv.decide_rule(s, rid, action == "accept", c.user.username)
            dest = f"/review?msg={quote(f'rule {r.pattern} -> {r.group}: {r.status}')}"
        except rv.ReviewError as e:
            dest = f"/review?error={quote(str(e))}"
        return RedirectResponse(dest, status_code=303)

    @app.get("/settings", response_class=HTMLResponse)
    def settings(request: Request, c: Ctx = Depends(ctx), s: Session = Depends(db)):
        from vmtool.scheduler.loop import read_state

        text = yaml.safe_dump(json.loads(cfg.model_dump_json()), sort_keys=False)
        users = list(s.scalars(select(User).order_by(User.username)))
        sched = read_state(cfg)
        stale = None
        if sched.get("heartbeat"):
            age = (datetime.now() - datetime.fromisoformat(sched["heartbeat"])).total_seconds()
            stale = age > max(300, 3 * cfg.watcher.poll_seconds)
        return page(request, "settings.html", c, "settings", config_text=text, users=users, sched=sched, stale=stale,
                    msg=request.query_params.get("msg"), error=request.query_params.get("error"))

    @app.post("/settings/reset")
    def settings_reset(scope: str = Form(""), confirm: str = Form(""), csrf: str = Form(""),
                       c: Ctx = Depends(ctx), s: Session = Depends(db)):
        check_csrf(c, csrf)
        if not c.user.is_admin:
            return PlainTextResponse("admin only", status_code=403)
        if scope not in ("runs", "all"):
            return RedirectResponse("/settings?error=unknown+reset+scope", status_code=303)
        want = "RESET" if scope == "all" else "DELETE"
        if confirm.strip() != want:
            return RedirectResponse(f"/settings?error={quote(f'type {want} to confirm; nothing was removed')}",
                                    status_code=303)
        counts = repo.clear_data(s, cfg, wipe_learned=(scope == "all"))
        repo.add_event(s, None, "web_reset", username=c.user.username, scope=scope, removed=counts)
        s.commit()
        done = f"removed {counts.get('cycles', 0)} run(s) and their files"
        if scope == "all":
            done += f"; wiped {counts.get('mappings', 0)} owner mapping(s) and {counts.get('pattern_rules', 0)} rule(s)"
        return RedirectResponse(f"/settings?msg={quote(done)}", status_code=303)

    return app


# ---------------------------------------------------------------------------
# helpers


def _config_id(cfg: Config) -> str:
    """Short, non-revealing id of the data folder (hash), so two copies can be told apart."""
    import hashlib

    return hashlib.sha256(str(cfg.data_root).lower().encode()).hexdigest()[:12]


def _safe_next(nxt: str) -> str:
    return nxt if nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt else "/"


def _pick_cycle(s: Session, cid: str | None) -> Cycle | None:
    if cid:
        return s.get(Cycle, cid)
    q = select(Cycle).where(Cycle.status.in_(("completed", "closed"))).order_by(Cycle.created_at.desc(), Cycle.id.desc())
    return s.scalars(q.limit(1)).first()


def _cycle_choices(s: Session) -> list[Cycle]:
    q = select(Cycle).where(Cycle.status.in_(("completed", "closed"))).order_by(Cycle.created_at.desc(), Cycle.id.desc())
    return list(s.scalars(q.limit(52)))


def _previous_cycle(s: Session, cyc: Cycle) -> Cycle | None:
    q = (select(Cycle).where(Cycle.status.in_(("completed", "closed")), Cycle.id != cyc.id,
                             (Cycle.created_at < cyc.created_at) | ((Cycle.created_at == cyc.created_at) & (Cycle.id < cyc.id)))
         .order_by(Cycle.created_at.desc(), Cycle.id.desc()))
    return s.scalars(q.limit(1)).first()


PAGE_SIZE = 100  # findings per page on a group page
LIST_LIMIT = 200  # rows shown in long lists on a run's page (the full list is in its files)
SHOW_FILTERS = {"overdue": "Overdue", "critical": "Critical", "noticket": "No ticket", "external": "External"}


def _open_findings_page(s: Session, cfg: Config, cycle_id: str, group_key: str, as_of, flt: str,
                        page_no: int) -> tuple[list[Finding], int]:
    """One page of a group's open findings, worst first, with an optional filter. Sorted and cut in the database."""
    q = select(Finding).where(Finding.cycle_id == cycle_id, Finding.group_key == group_key, stats._open(cfg))
    if flt == "overdue":
        q = q.where(stats._overdue(cfg, as_of))
    elif flt == "critical":
        q = q.where(func.lower(func.trim(Finding.severity)) == "critical")
    elif flt == "noticket":
        q = q.where((Finding.ticket_ref.is_(None)) | (Finding.ticket_ref == ""))
    elif flt == "external":
        q = q.where(func.lower(Finding.exposure).like("external%"))
    total = s.scalar(select(func.count()).select_from(q.subquery())) or 0
    rank = case(*[(func.lower(func.trim(Finding.severity)) == norm_key(x), i)
                  for i, x in enumerate(cfg.data.severities)], else_=99)
    rows = list(s.scalars(q.order_by(rank, Finding.worst_qds.desc(), Finding.asset)
                          .limit(PAGE_SIZE).offset((page_no - 1) * PAGE_SIZE)))
    return rows, total


def _trend(s: Session, cfg: Config, upto: Cycle, group_key: str | None = None, n: int = 12) -> dict[str, Any]:
    """Open findings by severity for the last n runs, read from each run's stored snapshot."""
    q = (select(Cycle).where(Cycle.status.in_(("completed", "closed")), Cycle.created_at <= upto.created_at)
         .order_by(Cycle.created_at.desc(), Cycle.id.desc()).limit(n))
    cycles = list(reversed(list(s.scalars(q))))
    snaps = [stats.get_snapshot(s, cfg, c)["open_by_sev"].get(group_key or "__all__", {}) for c in cycles]
    series = {sev: [snap.get(sev, 0) for snap in snaps] for sev in cfg.data.severities}
    return {"labels": [c.id for c in cycles], "series": series}


def _cycle_data(s: Session, cfg: Config, cyc: Cycle) -> dict[str, Any]:
    as_of = cyc.created_at.date()
    snap = stats.get_snapshot(s, cfg, cyc)
    prev_id = snap["diff"]["overall"].get("previous_cycle")
    groups = {g.key: g for g in s.scalars(select(SupportGroup))}
    states = {st.group_key: st for st in group_states(s, cfg, cyc.id)}
    lines = []
    for key in snap.get("metrics", {}):
        if key == stats.ALL:
            continue
        v = stats.line_of(stats.snap_metrics(snap, key))
        g = groups.get(key)
        if g is None:
            continue
        m = SimpleNamespace(open=v["open"], overdue=v["overdue"], no_ticket=v["no_ticket"],
                            by_severity={"Critical": v["critical"], "High": v["high"]},
                            exposure={"External": v["external"]})
        lines.append({"g": g, "m": m, "st": states.get(key),
                      "diff": stats.as_diff(snap["diff"]["groups"].get(key), prev_id)})
    lines.sort(key=lambda x: (-x["m"].by_severity.get("Critical", 0), -x["m"].open, x["g"].name.casefold()))
    email = Counter(st.state for st in states.values())
    mailed = [st for st in states.values() if st.state not in ("not mailed", "draft only")]
    return {
        "cycle": cyc, "as_of": as_of, "m": stats.snap_metrics(snap),
        "diff": stats.as_diff(snap["diff"]["overall"], prev_id),
        "lines": lines, "email": dict(email), "mailed": len(mailed),
        "replied": sum(1 for st in mailed if st.replied_at),
        "reminders": sum(st.reminders_sent for st in states.values()),
        "bounced": sorted({a for st in states.values() for a in st.bounced}),
        "trend": _trend(s, cfg, cyc),
        "pending_review": s.scalar(select(func.count(Suggestion.id)).where(
            Suggestion.cycle_id == cyc.id, Suggestion.status == "pending")) or 0,
    }
