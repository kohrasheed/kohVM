from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from vmtool.config import Config
from vmtool.store.models import Base


def make_engine(cfg: Config) -> Engine:
    cfg.data_root.mkdir(parents=True, exist_ok=True)
    engine = create_engine(cfg.database_url)
    # Phase 1 creates tables directly; switch to Alembic migrations once the schema settles.
    Base.metadata.create_all(engine)
    return engine


def make_session_factory(cfg: Config) -> sessionmaker[Session]:
    return sessionmaker(make_engine(cfg), expire_on_commit=False)
