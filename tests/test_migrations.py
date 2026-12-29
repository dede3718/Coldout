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


def test_renaming_stages_keeps_contacts_where_they_are(tmp_path):
    """Old campaigns get "Needs reply" and "Awaiting reply"; own names stay, and downgrading undoes it."""
    from alembic import command
    from alembic.config import Config
    from sqlmodel import Session, select

    from app.db import BASE_DIR
    from app.models import Contact, Enrollment, PipelineTemplate, Stage
    from app.services import campaigns, contacts

    url = f"sqlite:///{(tmp_path / 'm.db').as_posix()}"
    run_migrations(url)
    engine = make_engine(url)
    with Session(engine) as s:
        old, own = (campaigns.create_campaign(s, {"name": n}) for n in ("Old", "Own names"))
        contact = Contact(first_name="Ana")
        s.add(contact)
        s.flush()
        enrollment, _ = contacts.enroll(s, old.id, contact)
        waiting = contacts.stage_for_role(s, old.id, "their_turn")
        contacts.move_stage(s, enrollment, waiting.id)
        contacts.stage_for_role(s, own.id, "your_turn").name = "My turn"
        s.add(PipelineTemplate(name="Mine", stages=[{"name": "Needs reply", "kind": "open", "color": "pink", "role": "your_turn"}]))
        s.commit()
        ids = (old.id, own.id, enrollment.id, waiting.id)

    def names():
        with Session(engine) as s:
            assert s.get(Enrollment, ids[2]).stage_id == ids[3]
            return ({c: [x.name for x in s.exec(select(Stage).where(Stage.campaign_id == c).order_by(Stage.position))][4:6]
                     for c in ids[:2]}, s.exec(select(PipelineTemplate)).one().stages[0]["name"])

    new = ({ids[0]: ["Needs reply", "Awaiting reply"], ids[1]: ["My turn", "Awaiting reply"]}, "Needs reply")
    assert names() == new
    cfg = Config(str(BASE_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BASE_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    cfg.attributes["configure_logger"] = False
    command.downgrade(cfg, "c3d4e5f6a7b9")
    assert names() == ({ids[0]: ["Get back to them", "Waiting on them"], ids[1]: ["My turn", "Waiting on them"]},
                       "Get back to them")
    run_migrations(url)
    assert names() == new
    engine.dispose()


def test_follow_up_due_becomes_follow_up_sent_and_nobody_is_lost(tmp_path):
    from alembic import command
    from alembic.config import Config
    from sqlmodel import Session

    from app.db import BASE_DIR
    from app.models import Contact, Enrollment, Stage
    from app.services import campaigns, contacts

    url = f"sqlite:///{(tmp_path / 'm.db').as_posix()}"
    run_migrations(url)
    cfg = Config(str(BASE_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BASE_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    cfg.attributes["configure_logger"] = False
    engine = make_engine(url)
    with Session(engine) as s:
        campaign = campaigns.create_campaign(s, {"name": "Old"})
        sent, contacted = (contacts.stage_for_role(s, campaign.id, r).id for r in ("follow_up", "contacted"))
        ids = []
        for count in (0, 1):  # due for the first follow-up / had one, due for the second
            contact = Contact(first_name=f"C{count}")
            s.add(contact)
            s.flush()
            e, _ = contacts.enroll(s, campaign.id, contact)
            e.stage_id, e.follow_up_count = sent, count
            s.add(e)
            ids.append(e.id)
        s.commit()
    command.stamp(cfg, "e5f6a7b8c9d1")
    with engine.begin() as db:
        db.exec_driver_sql("UPDATE stage SET name = 'Follow-up due' WHERE system_role = 'follow_up'")
    run_migrations(url)
    with Session(engine) as s:
        assert s.get(Stage, sent).name == "Follow-up sent"
        assert [s.get(Enrollment, i).stage_id for i in ids] == [contacted, sent]
    engine.dispose()
