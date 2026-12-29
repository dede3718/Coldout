"""Batch 2 of the fixes from the independent bug review: each test reproduces a confirmed bug."""
import json
import threading
from datetime import timedelta

import pytest
from sqlmodel import select

from app.models import AiCall, Contact, Enrollment, Meeting, Message, MailEvent, Referral, utcnow
from app.services import calendar_sync, draft_jobs, drafting, importer, mail_sync, pipeline, settings_store
from app.services import campaigns as camp_svc
from app.services import contacts as csvc
from app.services.contacts import ContactForm
from app.services.drafting import DraftResult
from app.services.outlook import CalendarMeeting, ReceivedEmail, SentEmail
from tests.test_drafting import add


@pytest.fixture(autouse=True)
def has_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-000000000000000000000")


def events(response) -> dict:
    return json.loads(response.headers.get("HX-Trigger", "{}"))


def role(session, campaign, name):
    return pipeline.role_stage(session, campaign.id, name).id


def move(session, campaign, e, name, now=None):
    _, token = pipeline.move_enrollments(session, [e], role(session, campaign, name), now=now)
    return token


def sent(key, at, subject="Interview request", to="ana@roastery.example"):
    return SentEmail(external_id=key, sent_at=at, subject=subject, recipients=[to])


def received(key, at, subject="Re: Interview request", sender="ana@roastery.example", body="Happy to help."):
    return ReceivedEmail(external_id=key, received_at=at, subject=subject, sender=sender, body=body)


def delete(session, contact):
    contact.archived_at = utcnow()
    session.add(contact)
    session.commit()


# ---- Deleted contacts and their email address ------------------------------------------------------

def test_adding_a_referral_who_was_deleted_brings_them_back(client, session, campaign):
    _, ana = add(session, campaign)
    ben = csvc.apply_to_contact(session, Contact(), ContactForm(first_name="Ben", email="ben@x.example",
                                                                notes="Met in Zurich").validate())
    delete(session, ben)
    referral = Referral(enrollment_id=ana.id, email="ben@x.example", first_name="Ben")
    session.add(referral)
    session.commit()
    r = client.post(f"/referrals/{referral.id}/add")
    assert r.status_code == 200
    session.expire_all()
    assert ben.archived_at is None and ben.notes == "Met in Zurich"
    assert session.exec(select(Enrollment).where(Enrollment.contact_id == ben.id)).one().campaign_id == campaign.id


def test_a_deleted_contacts_email_can_be_given_to_someone_else(client, session, campaign):
    old, _ = add(session, campaign, first="Old", email="shared@x.example")
    new, e = add(session, campaign, first="New", email="new@x.example")
    delete(session, old)
    r = client.post(f"/enrollments/{e.id}/contact", data={"first_name": "New", "email": "shared@x.example"})
    assert events(r)["toast"]["message"] == "Contact saved."
    session.expire_all()
    assert new.email == "shared@x.example" and old.email is None
    assert "shared@x.example" in old.extra.values()  # nothing is lost if the old contact is restored
    assert client.post(f"/contacts/{old.id}/restore").status_code == 200


def test_an_active_contacts_email_is_still_refused(client, session, campaign):
    add(session, campaign, first="Old", email="shared@x.example")
    _, e = add(session, campaign, first="New", email="new@x.example")
    assert "already uses this email" in client.post(
        f"/enrollments/{e.id}/contact", data={"first_name": "New", "email": "shared@x.example"}).text


# ---- Drafts that no longer fit the conversation -------------------------------------------------------

@pytest.mark.parametrize("stage", ["new", "follow_up"])
def test_an_unsent_draft_is_not_offered_as_a_reply(client, session, campaign, writer, stage):
    _, e = add(session, campaign)
    if stage == "follow_up":
        move(session, campaign, e, "contacted", utcnow() - timedelta(days=6))
        move(session, campaign, e, "follow_up", utcnow() - timedelta(days=1))
    old = drafting.generate_draft(session, e, writer)
    mail_sync.sync_emails(session, [received("r1", utcnow())])
    assert drafting.draft_mode(session, e) == "reply" and drafting.current_draft(session, e) is None
    assert draft_jobs.drafts_to_review(session, campaign.id) == []
    html = client.get(f"/enrollments/{e.id}/panel").text
    assert "Draft reply" in html and "Reply draft" not in html
    reply = drafting.generate_draft(session, e, writer)  # a new draft: the old text isn't overwritten
    assert reply.id != old.id and drafting.current_draft(session, e).id == reply.id


def test_the_draft_comes_back_when_they_are_moved_back(session, campaign, writer):
    _, e = add(session, campaign)
    draft = drafting.generate_draft(session, e, writer)
    mail_sync.sync_emails(session, [received("r1", utcnow())])
    assert drafting.current_draft(session, e) is None
    move(session, campaign, e, "new")
    assert drafting.current_draft(session, e).id == draft.id


def test_no_reply_is_offered_once_you_answered(client, session, campaign):
    _, e = add(session, campaign)
    now = utcnow()
    mail_sync.sync_emails(session, [sent("s1", now + timedelta(minutes=1)), received("r1", now + timedelta(minutes=2)),
                                    sent("s2", now + timedelta(minutes=3), "RE: Interview request")])
    assert e.stage_id == role(session, campaign, "their_turn")
    assert drafting.draft_mode(session, e) is None
    assert "Draft reply" not in client.get(f"/enrollments/{e.id}/panel").text
    assert "already answered" in events(client.post(f"/enrollments/{e.id}/draft"))["toast"]["message"]
    mail_sync.sync_emails(session, [received("r2", now + timedelta(minutes=4))])
    session.expire_all()
    assert drafting.draft_mode(session, e) == "reply"  # they wrote again


def test_rewriting_a_used_draft_keeps_the_text_you_may_have_sent(session, campaign, writer):
    _, e = add(session, campaign)
    used = drafting.generate_draft(session, e, writer)
    used.status = "approved"
    session.add(used)
    session.commit()
    rewritten = drafting.generate_draft(session, e, writer)
    assert rewritten.id != used.id and used.status == "approved"
    # It turns out the first version had been sent: that one is recorded and the rewrite leaves the queue.
    mail_sync.sync_emails(session, [sent("s1", utcnow(), used.subject)])
    session.expire_all()
    assert used.status == "sent" and draft_jobs.drafts_to_review(session, campaign.id) == []


def test_french_reply_prefix_is_recognised(session, campaign, writer):
    _, e = add(session, campaign)
    mail_sync.sync_emails(session, [received("r1", utcnow(), "RE\u00a0: Interview request")])
    assert drafting.reply_subject(session, e) == "RE\u00a0: Interview request"
    draft = drafting.generate_draft(session, e, writer)  # not marked as used, so only the subject can match
    draft.subject = "Re: Interview request"
    session.add(draft)
    session.commit()
    mail_sync.sync_emails(session, [sent("s1", utcnow(), "RE : Interview request")])
    session.expire_all()
    assert draft.status == "sent"


def test_cost_estimate_uses_the_campaigns_own_model(session, campaign):
    for model, cost in (("claude-opus-5-5", 0.05), (campaign.model, 0.01)):
        session.add(AiCall(campaign_id=campaign.id, model=model, cost_usd=cost))
    session.commit()
    assert drafting.estimate_draft_cost(session, campaign) == pytest.approx(0.01)


# ---- Meetings ------------------------------------------------------------------------------------------

def meetings(session, campaign, *specs):
    _, e = add(session, campaign)
    e.created_at = utcnow() - timedelta(days=30)
    session.add(e)
    session.commit()
    now = utcnow()
    found = [CalendarMeeting(external_id=g, start=now + timedelta(days=d), end=now + timedelta(days=d, minutes=30),
                             subject="Interview", attendees=["ana@roastery.example"]) for g, d in specs]
    sync(session, found, now)
    return e, found, now


def sync(session, found, now):
    calendar_sync.sync_meetings(session, found, now - calendar_sync.WINDOW_BACK, now + calendar_sync.WINDOW_AHEAD, now)
    session.expire_all()


def test_the_first_of_two_meetings_does_not_mark_them_done(session, campaign):
    e, _, now = meetings(session, campaign, ("A", 1), ("B", 5))
    calendar_sync.apply_meetings_done(session, now + timedelta(days=2))
    assert e.stage_id == role(session, campaign, "meeting")
    calendar_sync.apply_meetings_done(session, now + timedelta(days=6))
    assert e.stage_id == role(session, campaign, "won")


def test_cancelling_the_second_meeting_after_the_first_took_place_means_done(session, campaign):
    e, found, now = meetings(session, campaign, ("A", 1), ("B", 5))
    later = now + timedelta(days=2)
    calendar_sync.apply_meetings_done(session, later)
    found[1].cancelled = True
    sync(session, found, later)
    assert e.stage_id == role(session, campaign, "won")


# ---- Emails that turn up late ----------------------------------------------------------------------------

def waiting_for_choice(session, campaign, e, direction, at):
    event = MailEvent(external_id=f"{direction}:late|{e.contact_id}", contact_id=e.contact_id, direction=direction,
                      mail_at=at, subject="Interview request", status="needs_review", candidates=[e.id],
                      body="Tell me more" if direction == "in" else None)
    session.add(event)
    session.commit()
    return event


def test_an_old_reply_does_not_undo_your_later_answer(session, campaign):
    _, e = add(session, campaign)
    now = utcnow()
    mail_sync.sync_emails(session, [received("r1", now + timedelta(minutes=5)), sent("s1", now + timedelta(minutes=9))])
    assert e.stage_id == role(session, campaign, "their_turn")
    action = mail_sync.resolve_review(session, waiting_for_choice(session, campaign, e, "in", now + timedelta(minutes=2)), e.id)
    assert e.stage_id == role(session, campaign, "their_turn") and "recorded" in action


def test_an_old_sent_email_does_not_count_as_an_answer(session, campaign):
    _, e = add(session, campaign)
    now = utcnow()
    mail_sync.sync_emails(session, [received("r1", now + timedelta(minutes=5))])
    action = mail_sync.resolve_review(session, waiting_for_choice(session, campaign, e, "out", now + timedelta(minutes=2)), e.id)
    assert e.stage_id == role(session, campaign, "replied") and "recorded" in action


# ---- CSV import --------------------------------------------------------------------------------------------

def run_import(session, campaign, *rows):
    upload = {"headers": ["First", "Last", "Company", "Email"], "rows": [list(r) for r in rows]}
    analysis = importer.analyse(session, campaign.id, upload, ["first_name", "last_name", "company", "email"])
    importer.commit(session, campaign.id, analysis, "fill")
    return sorted((c.email or "") for c in session.exec(select(Contact)))


def test_import_keeps_namesakes_with_different_emails_apart(session, campaign):
    add(session, campaign, first="Ana", last_name="Lopez", company="Coop", email="ana1@coop.example")
    assert run_import(session, campaign, ("Ana", "Lopez", "Coop", "ana2@coop.example")) == [
        "ana1@coop.example", "ana2@coop.example"]


def test_import_gives_a_contact_without_email_to_one_row_only(session, campaign):
    add(session, campaign, first="Ana", last_name="Lopez", company="Coop", email="")
    assert run_import(session, campaign, ("Ana", "Lopez", "Coop", "ana1@coop.example"),
                      ("Ana", "Lopez", "Coop", "ana2@coop.example")) == ["ana1@coop.example", "ana2@coop.example"]


def test_adding_a_namesake_by_hand_with_another_email(client, session, campaign):
    add(session, campaign, first="Ana", last_name="Lopez", company="Coop", email="ana1@coop.example")
    r = client.post(f"/campaigns/{campaign.id}/contacts", data={
        "first_name": "Ana", "last_name": "Lopez", "company": "Coop", "email": "ana2@coop.example"})
    assert "added to the campaign" in events(r)["toast"]["message"]


# ---- Undo ---------------------------------------------------------------------------------------------------

def test_undo_leaves_someone_who_moved_again_alone(client, session, campaign):
    _, a = add(session, campaign, first="A", email="a@x.example")
    _, b = add(session, campaign, first="B", email="b@x.example")
    _, token = pipeline.move_enrollments(session, [a, b], role(session, campaign, "contacted"))
    mail_sync.sync_emails(session, [received("r1", utcnow(), sender="a@x.example")])
    r = client.post(f"/undo/{token}")
    session.expire_all()
    assert a.stage_id == role(session, campaign, "replied") and a.last_contacted_at is not None
    assert b.stage_id == role(session, campaign, "new")
    assert "1 changed since" in events(r)["toast"]["message"]


def test_undo_says_so_when_everyone_moved_again(client, session, campaign):
    _, e = add(session, campaign)
    token = move(session, campaign, e, "contacted")
    move(session, campaign, e, "agreed")
    r = client.post(f"/undo/{token}")
    assert events(r)["toast"]["kind"] == "error" and "changed since" in events(r)["toast"]["message"]


# ---- Panel edits ----------------------------------------------------------------------------------------------

def test_a_form_that_came_back_with_errors_still_counts_as_unsaved(client, session, campaign):
    contact, e = add(session, campaign)
    bad = {"first_name": "Ana", "email": "not-an-email"}
    for url in (f"/enrollments/{e.id}/contact", f"/contacts/{contact.id}", f"/campaigns/{campaign.id}/contacts"):
        assert "data-dirty" in client.post(url, data=bad).text, url
    assert "data-dirty" not in client.get(f"/enrollments/{e.id}/panel").text
    assert "data-dirty" in client.post(f"/campaigns/{campaign.id}/settings", data={"name": ""}).text


# ---- Settings file ----------------------------------------------------------------------------------------------

def test_settings_survive_reading_and_saving_at_the_same_time():
    errors, stop = [], threading.Event()

    def read():
        while not stop.is_set():
            try:
                settings_store.load("a", {})
            except Exception as e:
                errors.append(e)

    def write(section):
        try:
            for n in range(100):
                settings_store.save(section, {f"k{n}": n}, {})
        except Exception as e:
            errors.append(e)

    readers = [threading.Thread(target=read) for _ in range(3)]
    writers = [threading.Thread(target=write, args=(s,)) for s in ("a", "b")]
    for t in readers + writers:
        t.start()
    for t in writers:
        t.join()
    stop.set()
    for t in readers:
        t.join()
    assert errors == []
    assert len(settings_store.load("a", {})) == len(settings_store.load("b", {})) == 100


def test_an_unreadable_settings_file_is_kept_aside_not_overwritten():
    settings_store.PATH.write_text('{"profile": {"sender_name": "Sam"', encoding="utf-8")  # cut off
    settings_store.save("outlook_sync", {"enabled": True}, {})
    kept = list(settings_store.PATH.parent.glob("settings.damaged-*.json"))
    assert len(kept) == 1 and "Sam" in kept[0].read_text(encoding="utf-8")
    assert settings_store.load("outlook_sync", {}) == {"enabled": True}
