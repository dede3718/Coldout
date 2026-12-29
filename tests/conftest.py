import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel

from app.db import make_engine
from app.main import create_app
from app.services import campaigns as svc


@pytest.fixture(autouse=True)
def no_real_outlook(monkeypatch):
    """A mistake in a test must never reach the real Outlook on this PC: importing its connector fails. Tests that
    need Outlook put their own fake in place."""
    import sys
    for module in ("win32com", "win32com.client", "pythoncom"):
        monkeypatch.setitem(sys.modules, module, None)


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, monkeypatch):
    """Never read or write the real data/settings.json or .env during tests, nor use a real API key."""
    from app.services import keys, settings_store
    monkeypatch.setattr(settings_store, "PATH", tmp_path / "settings.json")
    monkeypatch.setattr(keys, "ENV_FILE", tmp_path / ".env")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    from app.services import draft_jobs
    draft_jobs._jobs.clear()  # bulk-drafting progress lives in memory: don't leak between tests
    from app import config
    monkeypatch.setattr(config, "TRUSTED_HOSTS", config.TRUSTED_HOSTS | {"testserver"})  # TestClient's host


class FakeWriter:
    """Stands in for Claude: records each request and returns a canned draft (no network, no cost)."""

    def __init__(self):
        self.calls = []
        self.error = None

    def write(self, model, system, user):
        from app.services.drafting import DraftResult
        self.calls.append({"model": model, "system": system, "user": user})
        if self.error:
            raise self.error
        n = len(self.calls)
        return DraftResult(subject=f"Interview request {n}", body=f"Dear Ana,\n\nDraft number {n}.\n\nBest,\nSam",
                           model=model, input_tokens=1000, output_tokens=500)


    def fill(self, model, system, user):
        """The marked parts only: answers every task listed in the request."""
        import re
        from app.services.drafting import DraftResult
        self.calls.append({"model": model, "system": system, "user": user, "fill": True})
        if self.error:
            raise self.error
        numbers = [int(n) for n in re.findall(r"^⟦(\d+)⟧ ", user.split("Tasks:\n", 1)[1], re.M)]
        return DraftResult("", "", model, input_tokens=600, output_tokens=60,
                           parts={n: f"Written part {n}." for n in numbers})


class FakeCompose:
    """Stands in for Outlook's compose window."""

    def __init__(self):
        self.opened = []
        self.error = None

    def __call__(self, to, subject, body, address=None):
        if self.error:
            raise self.error
        self.opened.append((to, subject, body))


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
def writer():
    return FakeWriter()


@pytest.fixture
def compose():
    return FakeCompose()


@pytest.fixture
def client(engine, writer, compose):
    app = create_app(engine, migrate=False, draft_writer=writer, compose=compose)
    with TestClient(app) as c:
        yield c


@pytest.fixture
def campaign(session):
    return svc.create_campaign(session, {"name": "Coffee chain interviews", "the_ask": "A 30-min call"})
