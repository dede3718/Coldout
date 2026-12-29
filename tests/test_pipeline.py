import json
import re
from datetime import timedelta

import pytest
from sqlmodel import select

from app.models import Contact, Enrollment, StageChange, utcnow
from app.services import campaigns as camp_svc
from app.services import contacts as csvc
from app.services import pipeline
from app.services.campaigns import ValidationError
from app.services.contacts import ContactForm


def add(session, campaign, name="Ana", **extra):
    clean = ContactForm.from_mapping({"first_name": name, **extra}).validate()
    contact = csvc.apply_to_contact(session, Contact(), clean, "overwrite")
    enrollment, _ = csvc.enroll(session, campaign.id, contact)
    session.commit()
    return contact, enrollment


def stage(session, campaign, role):
    return pipeline.role_stage(session, campaign.id, role)


def events(response) -> dict:
    return json.loads(response.headers.get("hx-trigger", "{}"))


# ---- Move rules ------------------------------------------------------------------------------

def test_moving_to_contacted_records_date_and_follow_ups(session, campaign):
    _, e = add(session, campaign)
    t0 = utcnow()
    pipeline.move_enrollments(session, [e], stage(session, campaign, "contacted").id, now=t0)
    assert e.last_contacted_at == t0 and e.follow_up_count == 0
    pipeline.move_enrollments(session, [e], stage(session, campaign, "follow_up").id)
    t1 = t0 + timedelta(days=6)
    pipeline.move_enrollments(session, [e], stage(session, campaign, "contacted").id, now=t1)
    session.refresh(e)
    assert e.last_contacted_at == t1 and e.follow_up_count == 1


def test_move_to_same_stage_is_noop_and_foreign_stage_rejected(session, campaign):
    _, e = add(session, campaign)
    moved, token = pipeline.move_enrollments(session, [e], e.stage_id)
    assert moved == [] and token is None
    other = camp_svc.create_campaign(session, {"name": "Other"})
    with pytest.raises(ValidationError):
        pipeline.move_enrollments(session, [e], stage(session, other, "contacted").id)


def test_undo_move_restores_everything_and_drops_history(session, campaign):
    _, e = add(session, campaign)
    before = (e.stage_id, e.stage_entered_at, e.last_contacted_at, e.follow_up_count)
    history_before = len(session.exec(select(StageChange)).all())
    _, token = pipeline.move_enrollments(session, [e], stage(session, campaign, "contacted").id)
    assert pipeline.apply_undo(session, token).restored == 1
    session.refresh(e)
    assert (e.stage_id, e.stage_entered_at, e.last_contacted_at, e.follow_up_count) == before
    assert len(session.exec(select(StageChange)).all()) == history_before
    assert pipeline.apply_undo(session, token) is None  # a token works once


def test_undo_remove_restores_membership_and_stage(session, campaign):
    _, e = add(session, campaign)
    pipeline.move_enrollments(session, [e], stage(session, campaign, "contacted").id)
    token = pipeline.remove_enrollments(session, [e])
    assert e.archived_at is not None
    pipeline.apply_undo(session, token)
    session.refresh(e)
    assert e.archived_at is None and e.stage_id == stage(session, campaign, "contacted").id


def test_reenrolling_after_removal_resets_counters(session, campaign):
    contact, e = add(session, campaign)
    pipeline.move_enrollments(session, [e], stage(session, campaign, "contacted").id)
    pipeline.remove_enrollments(session, [e])
    csvc.enroll(session, campaign.id, contact)
    session.commit()
    session.refresh(e)
    assert e.last_contacted_at is None and e.follow_up_count == 0


# ---- Follow-up rule ----------------------------------------------------------------------------

def contacted_days_ago(session, campaign, days, name="Ana", follow_ups=0):
    contact, e = add(session, campaign, name)
    sent = utcnow() - timedelta(days=days)
    pipeline.move_enrollments(session, [e], stage(session, campaign, "contacted").id, now=sent)
    e.follow_up_count = follow_ups
    session.add(e)
    session.commit()
    return contact, e


def test_follow_up_rule_moves_only_overdue_contacts(session, campaign):
    _, due = contacted_days_ago(session, campaign, 5.5, "Due")      # follow_up_days = 5 (default)
    _, fresh = contacted_days_ago(session, campaign, 3, "Fresh")
    _, waiting = add(session, campaign, "Not contacted")           # 'To contact' is never touched
    assert pipeline.apply_follow_up_rule(session, campaign) == 1
    for e in (due, fresh, waiting):
        session.refresh(e)
    assert due.stage_id == stage(session, campaign, "follow_up").id
    assert fresh.stage_id == stage(session, campaign, "contacted").id
    assert waiting.stage_id == stage(session, campaign, "new").id
    last = session.exec(select(StageChange).where(StageChange.enrollment_id == due.id)
                        .order_by(StageChange.id.desc())).first()
    assert last.source == "rule"
    assert pipeline.apply_follow_up_rule(session, campaign) == 0  # idempotent


def test_follow_up_rule_respects_campaign_delay(session, campaign):
    campaign.follow_up_days = 10
    session.add(campaign)
    session.commit()
    contacted_days_ago(session, campaign, 6)
    assert pipeline.apply_follow_up_rule(session, campaign) == 0
    assert pipeline.apply_follow_up_rule(session, campaign, now=utcnow() + timedelta(days=5)) == 1


def test_follow_up_rule_stops_after_max_follow_ups(session, campaign):
    _, e = contacted_days_ago(session, campaign, 30, follow_ups=2)   # max_follow_ups = 2 (default)
    assert pipeline.apply_follow_up_rule(session, campaign) == 0
    status = pipeline.pipeline_status(session, campaign)
    assert status.exhausted == 1 and status.follow_ups_due == 0
    assert pipeline.card_status(e, stage(session, campaign, "contacted"), campaign)["exhausted"]


def test_follow_up_rule_ignores_removed_and_deleted_contacts(session, campaign):
    _, removed = contacted_days_ago(session, campaign, 9, "Removed")
    deleted, _ = contacted_days_ago(session, campaign, 9, "Deleted")
    pipeline.remove_enrollments(session, [removed])
    deleted.archived_at = utcnow()
    session.add(deleted)
    session.commit()
    assert pipeline.apply_follow_up_rule(session, campaign) == 0


def test_history_reads_like_a_timeline(session, campaign):
    _, e = add(session, campaign)
    pipeline.move_enrollments(session, [e], stage(session, campaign, "contacted").id)
    events_ = pipeline.history(session, e)
    assert events_[0]["text"] == "Moved from “To contact” to “Contacted”" and events_[0]["by"] == "by you"
    assert events_[-1]["text"] == "Added to the campaign in “To contact”"


# ---- Routes ----------------------------------------------------------------------------------

def test_drag_move_route_with_undo(client, session, campaign):
    _, e = add(session, campaign)
    contacted = stage(session, campaign, "contacted")
    r = client.post(f"/enrollments/{e.id}/move", data={"stage_id": contacted.id})
    ev = events(r)
    assert ev["toast"]["message"] == "Moved Ana to “Contacted”." and ev["contactsChanged"]
    undo_url = ev["toast"]["action"]["url"]
    session.refresh(e)
    assert e.stage_id == contacted.id
    r = client.post(undo_url)
    assert events(r)["toast"]["message"] == "Undone."
    session.refresh(e)
    assert e.stage_id == stage(session, campaign, "new").id
    assert events(client.post(undo_url))["toast"]["message"] == "Too late to undo that."


def test_bulk_move_and_bulk_remove_with_undo(client, session, campaign):
    es = [add(session, campaign, n)[1] for n in ("Ana", "Bo", "Cy")]
    other = camp_svc.create_campaign(session, {"name": "Other"})
    _, foreign = add(session, other, "Foreign")
    contacted = stage(session, campaign, "contacted")
    ids = [e.id for e in es[:2]] + [foreign.id]  # a foreign id must be ignored
    r = client.post(f"/campaigns/{campaign.id}/bulk", data={"action": "move", "stage_id": contacted.id, "ids": ids})
    ev = events(r)
    assert ev["toast"]["message"] == "Moved 2 contacts to “Contacted”." and ev["selectionDone"]
    for e in es + [foreign]:
        session.refresh(e)
    assert [e.stage_id == contacted.id for e in es] == [True, True, False]
    assert foreign.stage_id == stage(session, other, "new").id

    r = client.post(f"/campaigns/{campaign.id}/bulk", data={"action": "remove", "ids": [e.id for e in es]})
    assert "3 contacts removed" in events(r)["toast"]["message"]
    client.post(events(r)["toast"]["action"]["url"])
    for e in es:
        session.refresh(e)
    assert all(e.archived_at is None for e in es)
    assert [e.stage_id == contacted.id for e in es] == [True, True, False]  # stages kept


def test_bulk_requires_selection_and_stage(client, campaign):
    assert "Select at least one" in events(client.post(f"/campaigns/{campaign.id}/bulk", data={"action": "move"}))["toast"]["message"]


def test_campaign_page_shows_status_banner_and_runs_rule(client, session, campaign):
    contacted_days_ago(session, campaign, 6, "Overdue")
    contacted_days_ago(session, campaign, 1, "Recent")
    contacted_days_ago(session, campaign, 40, "Silent", follow_ups=2)
    page = client.get(f"/campaigns/{campaign.id}").text
    assert "1 follow-up due" in page and "No reply after 2 follow-ups" in page
    contacted = client.get(f"/campaigns/{campaign.id}", params={"stage": stage(session, campaign, "contacted").id}).text
    assert "1 contact has not replied after" in contacted
    assert "1 follow-up due" in client.get("/campaigns").text


def test_stage_tabs_show_counts_and_filter_the_list(client, session, campaign):
    add(session, campaign, "Pending")
    contacted_days_ago(session, campaign, 2, "Older")
    contacted_days_ago(session, campaign, 1, "Newer")
    contacted = stage(session, campaign, "contacted")
    page = client.get(f"/campaigns/{campaign.id}").text
    # All tab active, with total; each stage tab is a drop target with its count
    assert re.search(r'<a [^>]*data-stage-id=""[^>]*aria-current="page"[^>]*>', page)
    assert re.search(rf'data-stage-id="{contacted.id}"[^>]*>\s*<span class="go-text" data-text="Contacted">Contacted</span>\s*<span class="go-count[^"]*">2</span>', page)
    tab = client.get(f"/campaigns/{campaign.id}", params={"stage": contacted.id}).text
    assert "Older" in tab and "Newer" in tab and "Pending" not in tab
    # In Contacted, whoever has waited longest comes first
    assert tab.index("Older") < tab.index("Newer")
    assert '<option value="waiting" selected>' in tab
    # Unknown stage falls back to All
    assert "Pending" in client.get(f"/campaigns/{campaign.id}", params={"stage": 9999}).text


def test_rows_endpoint_refreshes_count_and_sort(client, session, campaign):
    add(session, campaign, "Ana")
    contacted_days_ago(session, campaign, 1, "Bo")
    contacted = stage(session, campaign, "contacted")
    rows = client.get(f"/campaigns/{campaign.id}/rows", params={"stage": contacted.id}).text
    assert "Bo" in rows and "Ana" not in rows
    assert 'id="stage-title" hx-swap-oob="true"' in rows and 'id="sort-select"' in rows
    tabs = client.get(f"/campaigns/{campaign.id}/stage-tabs", params={"stage": contacted.id}).text
    assert re.search(rf'data-stage-id="{contacted.id}"[^>]*aria-current="page"', tabs)


def test_old_table_address_redirects_to_campaign_page(client, campaign):
    r = client.get(f"/campaigns/{campaign.id}/table?stage=2&q=ana", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/campaigns/{campaign.id}?stage=2&q=ana"


def test_context_menu_move_to_data(client, session, campaign):
    _, e = add(session, campaign)
    page = client.get(f"/campaigns/{campaign.id}").text
    assert 'id="stages-data"' in page and '"name": "Follow-up due"' in page
    assert f'data-drag-id="{e.id}" data-stage-id="{e.stage_id}"' in page


def test_panel_shows_history_and_contacted_info(client, session, campaign):
    _, e = contacted_days_ago(session, campaign, 2)
    panel = client.get(f"/enrollments/{e.id}/panel").text
    assert "Activity" in panel and "Moved from “To contact” to “Contacted”" in panel
    assert "Last contacted 2 days ago" in panel
    assert f'data-refresh-url="/enrollments/{e.id}/panel"' in panel


def test_history_time_is_the_move_time(session, campaign):
    _, e = add(session, campaign)
    when = utcnow() - timedelta(days=3)
    pipeline.move_enrollments(session, [e], stage(session, campaign, "contacted").id, now=when)
    move = next(ev for ev in pipeline.history(session, e) if ev["text"].startswith("Moved"))
    assert move["at"] == when


def test_table_has_selection_and_bulk_bar(client, session, campaign):
    _, e = add(session, campaign)
    page = client.get(f"/campaigns/{campaign.id}").text
    assert f'data-select-id="{e.id}"' in page and 'id="bulk-bar"' in page and "data-select-all" in page
    contacted = stage(session, campaign, "contacted")
    assert f'<option value="{contacted.id}" selected>Contacted</option>' in page  # most common bulk target
    # clicking the checkbox cell must not open the panel
    assert re.search(r"click\[!event\.target\.closest\('\.select-cell'\)\]", page)
