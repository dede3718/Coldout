"""The migration scripts must build exactly the schema the models describe."""
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect
from sqlmodel import SQLModel

from app.db import make_engine, run_migrations


def test_migrations_match_models(tmp_path):
    url = f"sqlite:///{(tmp_path / 'm.db').as_posix()}"
    run_migrations(url)
    engine = make_engine(url)
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), SQLModel.metadata)
    engine.dispose()
    assert diff == [], f"Models changed without a migration: {diff}"


def test_app_startup_migrates_absolute_windows_path(tmp_path):
    """Regression: the URL of an absolute path (C:/...) gets encoded as C%3A, which broke Alembic."""
    from fastapi.testclient import TestClient

    from app.main import create_app

    folder = tmp_path / "with space"
    folder.mkdir()
    engine = make_engine(f"sqlite:///{(folder / 'app.db').as_posix()}")
    with TestClient(create_app(engine, migrate=True)) as client:
        assert client.get("/campaigns").status_code == 200
    assert "campaign" in inspect(engine).get_table_names()
    engine.dispose()


def test_migrations_are_idempotent_and_create_all_tables(tmp_path):
    url = f"sqlite:///{(tmp_path / 'm.db').as_posix()}"
    run_migrations(url)
    run_migrations(url)  # second run on an up-to-date database must be a no-op
    engine = make_engine(url)
    tables = set(inspect(engine).get_table_names())
    engine.dispose()
    assert {"campaign", "company", "contact", "stage", "enrollment", "stagechange",
            "message", "judgment", "alembic_version"} <= tables


def test_migrated_stagechange_allows_sync_source(tmp_path):
    """The hand-written CHECK change (autogenerate can't see it) must really be applied."""
    import sqlite3
    path = tmp_path / "m.db"
    run_migrations(f"sqlite:///{path.as_posix()}")
    c = sqlite3.connect(path)
    sql = c.execute("SELECT sql FROM sqlite_master WHERE name = 'stagechange'").fetchone()[0]
    c.close()
    assert "'sync'" in sql and "ck_stagechange_source" in sql
