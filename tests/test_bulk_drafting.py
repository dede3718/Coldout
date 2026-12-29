"""M5b: bulk drafting in the background (run inline in tests) and the one-at-a-time review screen."""
import json
import threading

import pytest
from sqlmodel import select

from app.models import AiCall, Message
from app.services import draft_jobs, drafting, email_texts, pipeline
from app.services.drafting import DraftError, DraftResult, FatalDraftError
from tests.test_drafting import add


def events(response) -> dict:
    return json.loads(response.headers.get("HX-Trigger", "{}"))


def people(session, campaign, n, **kw):
    return [add(session, campaign, first=f"P{i}", email=f"p{i}@x.example", **kw)[1] for i in range(n)]


def personal_email(session, campaign):
    """The campaign has its email already, with one part Claude writes per person."""
    email_texts.store(campaign, "Interview", "Dear [first name],\n\n[one sentence on their work]", [])
    session.add(campaign)
    session.commit()


def bulk(client, campaign, enrollments, action="draft"):
    return client.post(f"/campaigns/{campaign.id}/bulk", data={"action": action, "ids": [str(e.id) for e in enrollments]})


@pytest.fixture(autouse=True)
def has_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-000000000000000000000")


# ---- Starting a run -------------------------------------------------------------------------------

def test_bulk_draft_writes_one_draft_each(client, session, campaign, writer):
    es = people(session, campaign, 4)
    r = bulk(client, campaign, es)
    assert "Claude is writing 4 drafts" in events(r)["toast"]["message"] and events(r)["draftJobChanged"]
    assert len(writer.calls) == 1  # the campaign's email, written once and reused for everyone
    assert len(draft_jobs.drafts_to_review(session, campaign.id)) == 4
    assert sorted(c.purpose for c in session.exec(select(AiCall))) == ["draft"] * 4 + ["template"]
    job = draft_jobs.current(campaign.id)
    assert (job.done, job.failed, job.finished) == (4, 0, True)


def test_skips_people_with_a_draft_a_reply_or_no_email(client, session, campaign, writer):
    fresh, drafted, replied = people(session, campaign, 3)
    _, no_email = add(session, campaign, first="Nomail", email="")
    client.post(f"/enrollments/{drafted.id}/draft")
    pipeline.move_enrollments(session, [replied], pipeline.role_stage(session, campaign.id, "replied").id)
    session.commit()
    writer.calls.clear()
    r = bulk(client, campaign, [fresh, drafted, replied, no_email])
    message = events(r)["toast"]["message"]
    assert "writing 1 draft." in message
    assert "Skipped: 1 has a draft, 1 already replied, 1 no email address." in message
    assert writer.calls == []  # nothing left to write: the campaign's email exists since the first draft


def test_more_than_fifty_is_refused(client, session, campaign, writer):
    es = people(session, campaign, 101)
    r = bulk(client, campaign, es)
    assert "at most 100" in events(r)["toast"]["message"] and writer.calls == []


def test_no_key_no_run(client, session, campaign, monkeypatch):
    from app.main import create_app
    from fastapi.testclient import TestClient
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    es = people(session, campaign, 2)
    real = create_app(session.get_bind(), migrate=False)  # real ClaudeWriter, no key
    with TestClient(real) as c:
        r = bulk(c, campaign, es)
    assert "Add your Anthropic API key" in events(r)["toast"]["message"]
    assert draft_jobs.current(campaign.id) is None


def test_fatal_error_stops_the_run(client, session, campaign, writer):
    es = people(session, campaign, 5)
    writer.error = FatalDraftError("Your Anthropic account is out of credit. Add credit at console.anthropic.com.")
    bulk(client, campaign, es)
    job = draft_jobs.current(campaign.id)
    assert job.stopped.startswith("Your Anthropic account is out of credit")
    assert len(writer.calls) == 1  # stopped after the first, not 5 failures


def test_one_bad_draft_does_not_stop_the_others(client, session, campaign):
    class Flaky:
        def __init__(self):
            self.n = 0

        def fill(self, model, system, user):
            self.n += 1
            if self.n == 2:
                raise DraftError("Claude's answer was cut off. Try again.")
            return DraftResult("", "", model, 600, 60, parts={1: "Your work matters here."})
    personal_email(session, campaign)
    es = people(session, campaign, 3)
    job = draft_jobs.start(client.app.state.engine, campaign.id, [e.id for e in es], Flaky(), inline=True)
    assert (job.done, job.failed) == (2, 1) and "cut off" in job.errors[0]


def test_a_second_run_waits_for_the_first(session, campaign, engine):
    gate = threading.Event()

    class Slow:
        def write(self, model, system, user):
            gate.wait(5)
            return DraftResult("S", "B", model, 1000, 300)
    # Read before the thread starts: both sides share one in-memory connection.
    campaign_id, (one, two) = campaign.id, [e.id for e in people(session, campaign, 2)]
    first = draft_jobs.start(engine, campaign_id, [one], Slow())
    with pytest.raises(DraftError, match="still writing"):
        draft_jobs.start(engine, campaign_id, [two], Slow())
    gate.set()
    import time
    deadline = time.time() + 10
    while first.running and time.time() < deadline:  # let the background thread finish before the test ends
        time.sleep(0.02)
    assert first.finished


def test_first_draft_runs_alone_to_warm_the_cache(session, campaign, engine):
    order = []

    class Recorder:
        def fill(self, model, system, user):
            order.append(threading.current_thread().name)
            return DraftResult("", "", model, 600, 60, parts={1: "Your work matters here."})
    personal_email(session, campaign)
    es = people(session, campaign, 4)
    draft_jobs.start(engine, campaign.id, [e.id for e in es], Recorder(), inline=True)
    assert len(order) == 4 and order[0] == threading.current_thread().name  # first one before the pool starts


# ---- Progress banner and rows ---------------------------------------------------------------------------

def test_banner_and_draft_chips(client, session, campaign):
    es = people(session, campaign, 2)
    bulk(client, campaign, es)
    r = client.get(f"/campaigns/{campaign.id}/draft-job")
    assert "2 drafts</strong> ready" in r.text and f'href="/campaigns/{campaign.id}/review"' in r.text
    assert events(r)["toast"]["message"] == "2 drafts ready to review."
    assert "toast" not in events(client.get(f"/campaigns/{campaign.id}/draft-job"))  # announced once
    rows = client.get(f"/campaigns/{campaign.id}/rows").text
    assert rows.count('class="tag"') == 2
    page = client.get(f"/campaigns/{campaign.id}").text
    assert "data-bulk-draft" in page and "data-draft-cost" not in page and "$" not in page.split("<main")[1]


def test_banner_while_running_polls(client, session, campaign):
    job = draft_jobs.DraftJob(campaign.id, [1, 2, 3], done=1)
    draft_jobs._jobs[campaign.id] = job
    r = client.get(f"/campaigns/{campaign.id}/draft-job")
    assert 'hx-trigger="every 2s"' in r.text and "1 of 3" in r.text


def test_estimate_uses_your_average_or_a_typical_draft(session, campaign):
    assert drafting.estimate_draft_cost(session, campaign) == pytest.approx((1100 * 2 + 320 * 10) / 1_000_000)
    session.add(AiCall(campaign_id=campaign.id, purpose="draft", model="claude-sonnet-5-5", cost_usd=0.004))
    session.add(AiCall(campaign_id=campaign.id, purpose="reply_sort", model="jev", cost_usd=1.0))  # ignored
    session.commit()
    assert drafting.estimate_draft_cost(session, campaign) == pytest.approx(0.004)


# ---- Review one at a time ---------------------------------------------------------------------------

def drafts(session):
    session.expire_all()
    return session.exec(select(Message).where(Message.direction == "out").order_by(Message.id)).all()


def test_review_walks_through_drafts(client, session, campaign):
    es = people(session, campaign, 3)
    bulk(client, campaign, es)
    first, second, third = drafts(session)
    page = client.get(f"/campaigns/{campaign.id}/review").text
    assert "Draft 1 of 3" in page and "P0" in page and "data-review-open" in page
    # Open in Outlook & next: saves edits, marks used, shows the next draft
    r = client.post(f"/campaigns/{campaign.id}/review/{first.id}/opened", data={"subject": "Edited", "body": "Mine"})
    assert "Draft 1 of 2" in r.text and "P1" in r.text
    first = drafts(session)[0]
    assert (first.status, first.subject, first.body) == ("approved", "Edited", "Mine")
    # Skip keeps the draft and moves on; Discard removes it
    r = client.get(f"/campaigns/{campaign.id}/review/card?after={second.id}")
    assert "Draft 2 of 2" in r.text and "P2" in r.text
    r = client.post(f"/campaigns/{campaign.id}/review/{third.id}/discard")
    assert "You've reached the end" in r.text and "1 draft not sent yet" in r.text
    r = client.get(f"/campaigns/{campaign.id}/review")
    assert "Draft 1 of 1" in r.text and "P1" in r.text


def test_rewrite_in_review_keeps_the_same_draft_on_screen(client, session, campaign, writer):
    es = people(session, campaign, 2)
    bulk(client, campaign, es)
    first = drafts(session)[0]
    r = client.post(f"/campaigns/{campaign.id}/review/{first.id}/rewrite", data={"instruction": "shorter"})
    assert "Draft 1 of 2" in r.text and "P0" in r.text and "Interview request 2" in r.text
    assert "shorter" in writer.calls[-1]["user"]


def test_review_when_nothing_is_left(client, session, campaign):
    r = client.get(f"/campaigns/{campaign.id}/review")
    assert "No drafts left to review" in r.text


def test_review_rejects_drafts_from_another_campaign(client, session, campaign):
    from app.services import campaigns as camp_svc
    es = people(session, campaign, 1)
    bulk(client, campaign, es)
    other = camp_svc.create_campaign(session, {"name": "Other"})
    first = drafts(session)[0]
    assert client.post(f"/campaigns/{other.id}/review/{first.id}/discard").status_code == 404


def test_three_threads_on_a_real_database_file(tmp_path):
    """How it runs on your PC: a SQLite file, 3 drafts at a time. Every draft must be saved."""
    import time
    from sqlmodel import Session, SQLModel
    from app.db import make_engine
    from app.services import campaigns as camp_svc

    file_engine = make_engine(f"sqlite:///{(tmp_path / 'coldout.db').as_posix()}")
    SQLModel.metadata.create_all(file_engine)
    with Session(file_engine) as s:
        campaign = camp_svc.create_campaign(s, {"name": "Threads", "the_ask": "A call"})
        ids = [add(s, campaign, first=f"T{i}", email=f"t{i}@x.example")[1].id for i in range(12)]
        campaign_id = campaign.id

    written = []

    class SlowishWriter:
        def write(self, model, system, user):
            time.sleep(0.2)
            written.append(user)
            return DraftResult("S", "Dear [first name],\n\n[one sentence on their work]", model, 1000, 300)

        def fill(self, model, system, user):
            time.sleep(0.02)
            return DraftResult("", "", model, 600, 60, parts={1: "Your work matters here."})
    job = draft_jobs.start(file_engine, campaign_id, ids, SlowishWriter(), concurrency=3)
    deadline = time.time() + 20
    while job.running and time.time() < deadline:
        time.sleep(0.05)
    assert (job.done, job.failed, job.finished) == (12, 0, True), job.errors
    with Session(file_engine) as s:
        assert len(draft_jobs.drafts_to_review(s, campaign_id)) == 12
        assert len(s.exec(select(AiCall).where(AiCall.purpose == "draft")).all()) == 12
    assert len(written) == 1  # the campaign's email is written once, not once per thread
    file_engine.dispose()


def test_a_run_that_ends_while_the_banner_is_built_is_still_followed(client, session, campaign, monkeypatch):
    job = draft_jobs._jobs[campaign.id] = draft_jobs.DraftJob(campaign.id, [1])
    real = draft_jobs.drafts_to_review

    def ends_meanwhile(*args):
        job.done, job.finished = 1, True
        return real(*args)
    monkeypatch.setattr(draft_jobs, "drafts_to_review", ends_meanwhile)
    try:
        assert "every 2s" in client.get(f"/campaigns/{campaign.id}/draft-job").text, "it asks again"
        assert events(client.get(f"/campaigns/{campaign.id}/draft-job"))["toast"]["message"] == "1 draft ready to review."
    finally:
        draft_jobs._jobs.clear()
