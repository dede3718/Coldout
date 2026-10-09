"""Batch 1 of the fixes from the independent bug review: each test reproduces a confirmed bug."""
import json
from datetime import timedelta

import pytest
from sqlmodel import select

from app.models import Message, utcnow
from app.services import campaigns as camp_svc
from app.services import draft_jobs, drafting, pipeline
from tests.test_drafting import add


def events(response) -> dict:
    return json.loads(response.headers.get("HX-Trigger", "{}"))


# 1. Review card and side panel open together: separate forms, so the right text goes to the right person
def test_review_card_and_panel_forms_have_different_ids(client, session, campaign, writer, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-000000000000000000000")
    _, a = add(session, campaign, first="A", email="a@x.example")
    _, b = add(session, campaign, first="B", email="b@x.example")
    client.post(f"/campaigns/{campaign.id}/bulk", data={"action": "draft", "ids": [str(a.id), str(b.id)]})
    review = client.get(f"/campaigns/{campaign.id}/review").text
    panel = client.get(f"/enrollments/{a.id}/panel").text
    assert 'id="review-draft-form"' in review and 'id="draft-form"' not in review
    assert 'data-form="review-draft-form"' in review and 'id="review-save-state"' in review
    assert 'id="draft-form"' in panel and 'id="review-draft-form"' not in panel


# 2. A bulk run must not overwrite a draft you made or used after it started, nor write to people who declined
def test_bulk_run_leaves_a_draft_made_meanwhile_alone(session, campaign, engine, writer):
    _, e = add(session, campaign)
    assert draft_jobs.eligible(session, [e])[0] == [e]  # eligible when the run starts...
    mine = drafting.generate_draft(session, e, writer)  # ...then you draft and use it yourself
    mine.body, mine.status = "My carefully edited text", "approved"
    session.add(mine)
    session.commit()
    job = draft_jobs.start(engine, campaign.id, [e.id], writer, inline=True)
    session.expire_all()
    mine = session.get(Message, mine.id)
    assert (mine.body, mine.status) == ("My carefully edited text", "approved")
    assert (job.done, job.skipped) == (0, 1)


def test_bulk_run_skips_someone_who_declined_meanwhile(session, campaign, engine, writer):
    _, e = add(session, campaign)
    pipeline.move_enrollments(session, [e], pipeline.role_stage(session, campaign.id, "lost").id)
    session.commit()
    job = draft_jobs.start(engine, campaign.id, [e.id], writer, inline=True)
    assert writer.calls == [] and job.skipped == 1


def test_banner_mentions_skipped_contacts(client, session, campaign):
    job = draft_jobs.DraftJob(campaign.id, [1, 2], done=1, skipped=1, finished=True)
    draft_jobs._jobs[campaign.id] = job
    r = client.get(f"/campaigns/{campaign.id}/draft-job")
    assert "1 skipped: they changed meanwhile" in events(r)["toast"]["message"]


# 5. Undo never puts someone back on a deleted stage (the campaign page used to crash)
def test_undo_onto_a_deleted_stage_keeps_the_page_working(client, session, campaign):
    warm = camp_svc.add_stage(session, campaign.id, "Warm intro")
    _, e = add(session, campaign)
    pipeline.move_enrollments(session, [e], warm.id)
    session.commit()
    _, token = pipeline.move_enrollments(session, [e], pipeline.role_stage(session, campaign.id, "contacted").id)
    session.commit()
    camp_svc.delete_stage(session, warm)
    client.post(f"/undo/{token}")
    session.expire_all()
    assert e.stage_id == pipeline.role_stage(session, campaign.id, "contacted").id
    assert client.get(f"/campaigns/{campaign.id}").status_code == 200


def test_wrong_kind_of_undo_token_is_refused_not_a_crash(client, session, campaign):
    from app.services import undo
    token = undo.register("contacts_delete", [{"id": 1}])
    r = client.post(f"/undo/{token}")
    assert r.status_code == 200 and "Too late" in events(r)["toast"]["message"]


# 6. Only requests addressed to this PC are answered (DNS rebinding)
@pytest.mark.parametrize("host,status", [("evil.example:8420", 400), ("127.0.0.1:8420", 200),
                                         ("localhost:8421", 200), ("[::1]:8420", 200)])
def test_only_local_hosts_are_answered(client, host, status):
    assert client.get("/healthz", headers={"Host": host}).status_code == status


def test_rebinding_post_is_refused(client, session, campaign):
    _, e = add(session, campaign)
    r = client.post(f"/enrollments/{e.id}/remove",
                    headers={"Host": "evil.example:8420", "Origin": "http://evil.example:8420"})
    assert r.status_code == 400
    session.expire_all()
    assert e.archived_at is None
