import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel

from app.db import make_engine
from app.main import create_app
from app.services import campaigns as svc


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, monkeypatch):
    """Never read or write the real data/settings.json during tests."""
    from app.services import mail_sync
    monkeypatch.setattr(mail_sync, "SETTINGS_FILE", tmp_path / "settings.json")


@pytest.fixture
def engine():
    # One shared in-memory database per test (StaticPool keeps the single connection alive).
    engine = make_engine("sqlite://", poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def session(engine):
    with Session(engine) as s:
        yield s


@pytest.fixture
def client(engine):
    app = create_app(engine, migrate=False)
    with TestClient(app) as c:
        yield c


@pytest.fixture
def campaign(session):
    return svc.create_campaign(session, {"name": "Coffee chain interviews", "the_ask": "A 30-min call"})
