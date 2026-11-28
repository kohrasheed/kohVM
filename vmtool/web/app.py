"""Web UI routes. Server-rendered; every page except /login and /healthz needs a session."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote

import yaml
from fastapi import Depends, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from vmtool import APP_NAME, __version__
from vmtool.config import Config
from vmtool.core import metrics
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
        rows = list(s.scalars(select(Finding).where(Finding.cycle_id == cyc.id, Finding.group_key == g.key)))
        as_of = cyc.created_at.date()
        prev = _previous_cycle(s, cyc)
        prev_rows = (list(s.scalars(select(Finding).where(Finding.cycle_id == prev.id, Finding.group_key == g.key)))
                     if prev else None)
        state = next((st for st in group_states(s, cfg, cyc.id) if st.group_key == g.key), None)
        open_rows = sorted((f for f in rows if metrics.is_open(f, cfg)), key=lambda f: _sev_sort(f, cfg))
        return page(
            request, "group.html", c, "overview", group=g, cycle=cyc, cycles=_cycle_choices(s),
            m=metrics.compute(rows, cfg, as_of), diff=metrics.diff(prev_rows, rows, cfg, prev.id if prev else None),
            state=state, findings=open_rows, as_of=as_of,
            overdue={f.id for f in open_rows if metrics.is_overdue(f, cfg, as_of)},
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
        rows = repo.findings_for_cycle(s, cid)
        held = sorted((f for f in rows if f.held_reason), key=lambda f: f.row_number)
        mism = [f for f in rows if (f.data or {}).get("support_group") and (f.data or {}).get("support_group_cmdb")
                and norm_key(f.data["support_group"]) != norm_key(f.data["support_group_cmdb"])]
        states = group_states(s, cfg, cid) if cyc.status in ("completed", "closed") else []
        groups = {g.key: g for g in s.scalars(select(SupportGroup))}
        d = cfg.cycles_dir / cid
        files = sorted(p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file()) if d.is_dir() else []
        from vmtool.core.pipeline import input_copy_path

        can_rerun = (cyc.status == "hard_stop" and cyc.hard_stop_code == "anomaly"
                     and input_copy_path(cfg, cid, cyc.source_filename).is_file()
                     and repo.completed_cycle_with_hash(s, cyc.file_hash) is None)
        return page(request, "cycle.html", c, "cycles", cycle=cyc, summary=cyc.summary or {}, held=held,
                    mismatches=mism, states=states, groups=groups, files=files, can_rerun=can_rerun,
                    messages=repo.messages_for_cycle(s, cid), msg=request.query_params.get("msg"))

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
        if not name.lower().endswith(".xlsx"):
            return page(request, "run.html", c, "run", error="Upload an .xlsx file.")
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

        items = rv.pending(s, cycle or None)
        recent = list(s.scalars(select(Suggestion).where(Suggestion.status.in_(
            ("approved", "corrected", "rejected", "auto_applied"))).order_by(Suggestion.id.desc()).limit(40)))
        rules = list(s.scalars(select(PatternRule).where(PatternRule.status.in_(("proposed", "active")))
                               .order_by(PatternRule.status.desc(), PatternRule.id)))
        groups = sorted({g.name for g in s.scalars(select(SupportGroup))}, key=str.casefold)
        owners = sorted({f.owner for f in s.scalars(select(Finding).where(Finding.owner.is_not(None),
                                                                          Finding.held_reason.is_(None)).limit(5000))},
                        key=str.casefold)
        return page(request, "review.html", c, "review", items=items, recent=recent, rules=rules, groups=groups,
                    owners=owners, acc=rv.accuracy(s, cycle or None), cycle=cycle or "", msg=msg, error=error,
                    cycles=_cycle_choices(s))

    @app.post("/review/{sid}/{action}")
    def review_action(sid: int, action: str, csrf: str = Form(""), group: str = Form(""), owner: str = Form(""),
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
        return page(request, "settings.html", c, "settings", config_text=text, users=users, sched=sched, stale=stale)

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


def _sev_sort(f: Finding, cfg: Config) -> tuple:
    order = {norm_key(x): i for i, x in enumerate(cfg.data.severities)}
    return (order.get(norm_key(f.severity), 99), -(f.worst_qds or 0), f.asset or "")


def _trend(s: Session, cfg: Config, upto: Cycle, group_key: str | None = None, n: int = 12) -> dict[str, Any]:
    q = (select(Cycle).where(Cycle.status.in_(("completed", "closed")), Cycle.created_at <= upto.created_at)
         .order_by(Cycle.created_at.desc(), Cycle.id.desc()).limit(n))
    cycles = list(reversed(list(s.scalars(q))))
    ids = [c.id for c in cycles]
    fq = select(Finding.cycle_id, Finding.severity, Finding.status).where(Finding.cycle_id.in_(ids))
    if group_key:
        fq = fq.where(Finding.group_key == group_key)
    open_st = {norm_key(x) for x in cfg.data.email_statuses}
    counts: Counter = Counter()
    for cid, sev, st in s.execute(fq):
        if norm_key(st) in open_st:
            counts[(cid, sev)] += 1
    series = {sev: [counts[(cid, sev)] for cid in ids] for sev in cfg.data.severities}
    return {"labels": ids, "series": series}


def _cycle_data(s: Session, cfg: Config, cyc: Cycle) -> dict[str, Any]:
    rows = repo.findings_for_cycle(s, cyc.id)
    as_of = cyc.created_at.date()
    prev = _previous_cycle(s, cyc)
    prev_rows = repo.findings_for_cycle(s, prev.id) if prev else None
    groups = {g.key: g for g in s.scalars(select(SupportGroup))}
    states = {st.group_key: st for st in group_states(s, cfg, cyc.id)}
    by_group: dict[str, list[Finding]] = {}
    for f in rows:
        if f.group_key:
            by_group.setdefault(f.group_key, []).append(f)
    prev_by_group: dict[str, list[Finding]] = {}
    for f in prev_rows or []:
        if f.group_key:
            prev_by_group.setdefault(f.group_key, []).append(f)
    lines = []
    for key, items in by_group.items():
        g = groups.get(key)
        if g is None:
            continue
        m = metrics.compute(items, cfg, as_of)
        dd = metrics.diff(prev_by_group.get(key, []) if prev_rows is not None else None, items, cfg,
                          prev.id if prev else None)
        lines.append({"g": g, "m": m, "st": states.get(key), "diff": dd})
    lines.sort(key=lambda x: (-x["m"].by_severity.get("Critical", 0), -x["m"].open, x["g"].name.casefold()))
    email = Counter(st.state for st in states.values())
    mailed = [st for st in states.values() if st.state not in ("not mailed", "draft only")]
    return {
        "cycle": cyc, "as_of": as_of, "m": metrics.compute(rows, cfg, as_of),
        "diff": metrics.diff(prev_rows, rows, cfg, prev.id if prev else None),
        "lines": lines, "email": dict(email), "mailed": len(mailed),
        "replied": sum(1 for st in mailed if st.replied_at),
        "reminders": sum(st.reminders_sent for st in states.values()),
        "bounced": sorted({a for st in states.values() for a in st.bounced}),
        "trend": _trend(s, cfg, cyc),
        "pending_review": s.scalar(select(func.count(Suggestion.id)).where(
            Suggestion.cycle_id == cyc.id, Suggestion.status == "pending")) or 0,
    }
