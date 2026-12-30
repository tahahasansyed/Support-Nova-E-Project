"""SQLAlchemy 2.0 engine and session management for SupportNova."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Generator

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "database" / "supportnova.db"
_raw_db_url = os.getenv("DATABASE_URL", "").strip()
if not _raw_db_url:
    DATABASE_URL = f"sqlite:///{DEFAULT_DB_PATH.as_posix()}"
elif _raw_db_url.startswith("sqlite:///./"):
    DATABASE_URL = f"sqlite:///{(BASE_DIR / _raw_db_url[len('sqlite:///./'):]).resolve().as_posix()}"
else:
    DATABASE_URL = _raw_db_url

connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}

engine = create_engine(DATABASE_URL, connect_args=connect_args, future=True)

if DATABASE_URL.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.close()


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine, future=True)


class Base(DeclarativeBase):
    pass


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    DEFAULT_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    from database import models  # noqa: F401
    Base.metadata.create_all(bind=engine)
    # Safe additive migration for SQLite notifications scoping columns
    if DATABASE_URL.startswith("sqlite"):
        from sqlalchemy import text
        with engine.begin() as conn:
            cols = {row[1] for row in conn.execute(text("PRAGMA table_info(notifications)")).fetchall()}
            if "target_role" not in cols:
                conn.execute(text("ALTER TABLE notifications ADD COLUMN target_role VARCHAR(32) DEFAULT 'staff'"))
            if "target_user_id" not in cols:
                conn.execute(text("ALTER TABLE notifications ADD COLUMN target_user_id INTEGER NULL"))
