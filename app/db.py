"""Database engine, sessions and migrations."""
from collections.abc import Iterator

from fastapi import Request
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlmodel import Session, create_engine

from app.config import BASE_DIR, DATA_DIR, DB_URL


def make_engine(url: str = DB_URL, **kwargs) -> Engine:
    if url.startswith("sqlite:///") and ":memory:" not in url:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
    # timeout: bulk drafting (3 threads) and the Outlook sync can write at the same moment; wait up to 30 s
    # for the other writer instead of failing with "database is locked" after SQLite's default 5 s.
    engine = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30}, **kwargs)

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys = ON")  # SQLite ignores foreign keys unless asked
        cur.close()

    return engine


def run_migrations(url: str = DB_URL) -> None:
    """Bring the database schema up to date (creates it on first run)."""
    from alembic import command
    from alembic.config import Config

    if url.startswith("sqlite:///") and ":memory:" not in url:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
    cfg = Config(str(BASE_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BASE_DIR / "migrations"))
    # Alembic's ini parser treats "%" specially; URL-encoded paths (C%3A/...) must be escaped.
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    cfg.attributes["configure_logger"] = False
    command.upgrade(cfg, "head")


def get_session(request: Request) -> Iterator[Session]:
    with Session(request.app.state.engine) as session:
        yield session
