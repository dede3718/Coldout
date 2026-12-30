"""Coldout's own window: it stops when the window closes, and links go to the default browser."""
import pytest
from fastapi.testclient import TestClient

from app import presence
from app.main import create_app
from app.services import draft_jobs


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(presence, "_pages", 0)
    presence.expect_page()


def seconds_until_closed(limit=500):
    return next((n for n in range(1, limit) if presence.closed_after_one_more_second()), None)


def test_a_slow_browser_gets_time_to_open():
    assert seconds_until_closed() == presence.FIRST_PAGE_SECONDS


def test_stops_soon_after_the_last_page_closes(monkeypatch):
    monkeypatch.setattr(presence, "_seen_page", True)
    monkeypatch.setattr(presence, "_pages", 1)
    assert seconds_until_closed() is None
    monkeypatch.setattr(presence, "_pages", 0)
    assert seconds_until_closed() == presence.CLOSED_SECONDS


def test_waits_for_drafts_being_written(monkeypatch):
    monkeypatch.setattr(presence, "_seen_page", True)
    job = draft_jobs._jobs[1] = draft_jobs.DraftJob(1, [1])
    assert seconds_until_closed() is None
    job.finished = True
    assert seconds_until_closed() == presence.CLOSED_SECONDS


def test_opening_a_window_again_restarts_the_wait(client, monkeypatch):
    monkeypatch.setattr(presence, "_seen_page", True)
    monkeypatch.setattr(presence, "_idle", presence.CLOSED_SECONDS - 1)
    client.get("/healthz")
    assert presence._idle == presence.CLOSED_SECONDS - 1
    client.get("/healthz?opening=1")
    assert seconds_until_closed() == presence.FIRST_PAGE_SECONDS


def test_only_web_links_are_opened(engine):
    opened = []
    with TestClient(create_app(engine, migrate=False, open_link=opened.append)) as client:
        assert client.post("/open-link", data={"url": "https://example.com/a"}).status_code == 204
        for bad in ("file:///C:/Windows/notepad.exe", "javascript:alert(1)", "C:\\x.exe"):
            assert client.post("/open-link", data={"url": bad}).status_code == 400
        blocked = client.post("/open-link", data={"url": "https://example.com"}, headers={"origin": "https://evil.example"})
        assert blocked.status_code == 403
    assert opened == ["https://example.com/a"]


def test_pages_let_go_of_their_connection_when_left(client):
    """Past pages kept theirs in the browser's memory: after 5 clicks every page took 12 s to load."""
    page = client.get("/campaigns").text
    assert page.index('new EventSource("/presence")') < page.index("htmx.min.js")
    assert 'addEventListener("pagehide", () => presence.close())' in page


def test_pages_open_in_the_real_browser_even_when_started_by_a_launcher(monkeypatch):
    """A launcher can set BROWSER to a helper of its own, which swallowed Google's sign-in page."""
    from app import links
    opened = []
    monkeypatch.setenv("BROWSER", "launcher-browser.cmd")
    monkeypatch.setattr(links.sys, "platform", "win32")
    monkeypatch.setattr(links.os, "startfile", opened.append, raising=False)
    links.open_link("https://accounts.google.com/x?a=1&b=2")
    assert opened == ["https://accounts.google.com/x?a=1&b=2"]
    with pytest.raises(ValueError):
        links.open_link("C:/Windows/notepad.exe")
