from __future__ import annotations

import logging

from sqlalchemy import create_engine, event, inspect, select, text, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from vmtool.config import Config
from vmtool.store.models import AppMeta, Base, Finding

log = logging.getLogger(__name__)

_ENGINES: dict[str, Engine] = {}


def make_engine(cfg: Config) -> Engine:
    url = cfg.database_url
    if url in _ENGINES:
        return _ENGINES[url]
    cfg.data_root.mkdir(parents=True, exist_ok=True)
    engine = create_engine(url)
    if url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_conn, _record):  # pragma: no cover - trivial
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")  # readers (dashboard) don't block the weekly run
            cur.execute("PRAGMA synchronous=NORMAL")
            # A big run holds the write lock while it commits; other writers (an activity-log entry,
            # an owner approval) must wait for it rather than fail with "database is locked".
            cur.execute("PRAGMA busy_timeout=30000")
            cur.close()
    Base.metadata.create_all(engine)
    migrate(engine)
    _ENGINES[url] = engine
    return engine


def make_session_factory(cfg: Config) -> sessionmaker[Session]:
    return sessionmaker(make_engine(cfg), expire_on_commit=False)


def migrate(engine: Engine) -> None:
    """Additive schema upgrades: add missing nullable columns and indexes, then one-time backfills.

    create_all() makes missing tables but never changes existing ones; this covers the rest
    without a migration framework. It only ever ADDS - nothing is dropped or rewritten.
    """
    insp = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            have = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name not in have and col.nullable:
                    ddl = f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {col.type.compile(engine.dialect)}'
                    conn.execute(text(ddl))
                    log.info("database: added column %s.%s", table.name, col.name)
            idx_have = {i["name"] for i in insp.get_indexes(table.name)}
            for idx in table.indexes:
                if idx.name not in idx_have:
                    idx.create(conn, checkfirst=True)
                    log.info("database: added index %s", idx.name)
    _backfill_finding_columns(engine)


def _backfill_finding_columns(engine: Engine) -> None:
    key = "backfill_finding_summary_v1"
    with Session(engine) as s:
        if s.get(AppMeta, key):
            return
        last = 0
        while True:
            rows = s.execute(select(Finding.id, Finding.data).where(Finding.id > last)
                             .order_by(Finding.id).limit(5000)).all()
            if not rows:
                break
            for fid, data in rows:
                d = data or {}
                vals = {k: _int(d.get(k)) for k in ("n_critical", "n_high", "n_medium", "n_low")}
                vals["sheet_group"] = _str(d.get("support_group"))
                vals["cmdb_group"] = _str(d.get("support_group_cmdb"))
                s.execute(update(Finding).where(Finding.id == fid).values(**vals))
            last = rows[-1][0]
        s.add(AppMeta(key=key, value="done"))
        s.commit()


def _int(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return int(f) if f.is_integer() else None


def _str(v):
    return None if v in (None, "") else str(v)[:256]
