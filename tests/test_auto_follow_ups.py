"""Follow-ups that go out by themselves. Every mailbox here is fake: nothing is really sent."""
from datetime import timedelta

import pytest
from sqlmodel import select

from app.models import Contact, MailEvent, Message, Outgoing, utcnow
from app.services import auto_follow_ups, email_texts, mail_sync, pipeline, sending
from app.services.outlook import ReceivedEmail, SentEmail
from tests.test_mail_sync import add
from tests.test_sending import ME, Mailer, drain, statuses


def checked(at):
    mail_sync.save_settings({"last_sync": at.isoformat(), "last_error": None})


@pytest.fixture
def silent(session, campaign):
    """Ana and Bo got the first email six days ago and never answered; the campaign follows up after five."""
    sending.stopped_at = None
    mail_sync.use_account(session, "outlook", ME)
    campaign.follow_up_days, campaign.max_follow_ups, campaign.auto_follow_up = 5, 1, True
    email_texts.store(campaign, "Hello", "Dear [first name]", ["Hi [first name], did you see this?"])
    session.add(campaign)
    sent = utcnow() - timedelta(days=6)
    people = []
    for name in ("Ana", "Bo"):
        _, e = add(session, campaign, name, f"{name.lower()}@coop.example")
        e.created_at = sent - timedelta(days=1)
        people.append(e)
    session.commit()
    mail_sync.sync_emails(session, [SentEmail(f"<{n}>", sent, "Hello", [f"{n}@coop.example"]) for n in ("ana", "bo")])
    session.expire_all()
    assert [e.last_contacted_at is not None for e in people] == [True, True]
    checked(utcnow())
    return people


def test_silent_contacts_get_the_campaigns_follow_up_once(session, campaign, silent):
    now, mailer = utcnow(), Mailer()
    assert auto_follow_ups.run(session, now) == 2 and auto_follow_ups.run(session, now) == 0
    drain(session, mailer, now + timedelta(seconds=30))
    assert mailer.sent == [], "there is a minute to undo"
    checked(now + timedelta(seconds=30))
    drain(session, mailer, now + sending.UNDO_TIME)
    assert [(e.to, e.subject, e.body, e.original_id) for e in mailer.sent] == [
        ("ana@coop.example", "Re: Hello", "Hi Ana, did you see this?", "<ana>"),
        ("bo@coop.example", "Re: Hello", "Hi Bo, did you see this?", "<bo>")]
    assert auto_follow_ups.run(session, now) == 0, "not again before the sync has found them"
    mail_sync.sync_emails(session, [SentEmail("<ana2>", now, "Re: Hello", ["ana@coop.example"])])
    session.expire_all()
    assert silent[0].follow_up_count == 1
    assert silent[0].stage_id == pipeline.role_stage(session, campaign.id, "follow_up").id
    later = now + timedelta(days=30)
    checked(later)
    assert auto_follow_ups.run(session, later) == 0, "one follow-up is this campaign's maximum"


def test_off_by_default_and_nothing_before_the_days_are_over(session, campaign, silent):
    campaign.auto_follow_up = False
    session.commit()
    assert auto_follow_ups.run(session) == 0
    campaign.auto_follow_up, campaign.follow_up_days = True, 7
    session.commit()
    assert auto_follow_ups.run(session) == 0 and statuses(session) == []


def test_an_answer_in_the_last_minute_stops_it(session, campaign, silent):
    now, mailer = utcnow(), Mailer()
    auto_follow_ups.run(session, now)
    mail_sync.sync_emails(session, [ReceivedEmail("<r>", now, "Re: Hello", "ana@coop.example", body="Yes, gladly")])
    checked(now + timedelta(seconds=30))
    drain(session, mailer, now + sending.UNDO_TIME)
    assert [e.to for e in mailer.sent] == ["bo@coop.example"]
    assert statuses(session) == ["sent"] and sending.view(session, campaign.id).problems == []


def test_nothing_goes_out_when_the_mailbox_cannot_be_checked(session, campaign, silent):
    now, mailer = utcnow(), Mailer()
    auto_follow_ups.run(session, now)
    mail_sync.save_settings({"last_error": "No internet"})
    assert auto_follow_ups.run(session, now) == 0
    drain(session, mailer, now + timedelta(minutes=30))
    assert mailer.sent == [] and statuses(session) == []
    assert session.exec(select(Message).where(Message.status != "sent")).all() == [], "written again later"
    later = utcnow() + auto_follow_ups.REST + timedelta(minutes=1)
    checked(later)
    assert auto_follow_ups.run(session, later) == 2


def test_undo_or_discard_puts_it_in_your_hands(session, campaign, silent):
    now = utcnow()
    auto_follow_ups.run(session, now)
    assert sending.stop(session, campaign.id) == 2
    drafts = session.exec(select(Message).where(Message.status == "draft")).all()
    assert len(drafts) == 2 and auto_follow_ups.run(session, now) == 0
    drafts[0].archived_at = utcnow()
    session.commit()
    assert auto_follow_ups.run(session, now) == 0


def test_switching_off_stops_what_is_scheduled(session, campaign, silent):
    now, mailer = utcnow(), Mailer()
    auto_follow_ups.run(session, now)
    campaign.auto_follow_up = False
    session.commit()
    checked(now + timedelta(seconds=30))
    drain(session, mailer, now + sending.UNDO_TIME)
    assert mailer.sent == [] and statuses(session) == []


@pytest.mark.parametrize("texts", [[], ["Hi [first name], [one sentence on their work]"]])
def test_never_sends_words_nobody_has_seen(session, campaign, silent, texts):
    """No follow-up text, or a part Claude has to write: it stays marked as due."""
    email_texts.store(campaign, "Hello", "Dear [first name]", texts)
    session.commit()
    assert auto_follow_ups.run(session) == 0 and statuses(session) == []
    assert pipeline.pipeline_status(session, campaign).follow_ups_due == 2


def test_any_email_from_them_counts_even_about_another_campaign(session, campaign, silent):
    contact = session.get(Contact, silent[0].contact_id)
    now = utcnow()
    session.add(MailEvent(external_id="in:<x>|1", contact_id=contact.id, direction="in", status="no_action", mail_at=now,
                          action="part of a conversation from another campaign"))
    session.add(MailEvent(external_id="in:<y>|2", contact_id=silent[1].contact_id, direction="in", status="auto_reply",
                          mail_at=now, action="out of office"))
    session.commit()
    assert auto_follow_ups.run(session, now) == 1
    assert session.exec(select(Outgoing)).one().recipient == "bo@coop.example"


# ---- The switch on the Emails page ------------------------------------------------------------------------

def save(client, campaign, **data):
    return client.post(f"/campaigns/{campaign.id}/settings", data={"name": campaign.name, **data}).text


def test_the_switch_says_who_would_get_one_and_can_be_turned_off_again(client, session, campaign, silent):
    campaign.auto_follow_up = False
    session.add(campaign)
    session.commit()
    assert "2 contacts would get one as soon as you save" in client.get(f"/campaigns/{campaign.id}/settings").text
    assert "2 follow-ups go out in a few minutes" in save(client, campaign, auto_follow_up=["", "1"])
    session.refresh(campaign)
    assert campaign.auto_follow_up
    save(client, campaign, auto_follow_up="")
    session.refresh(campaign)
    assert not campaign.auto_follow_up


def test_the_count_leaves_out_follow_ups_claude_must_write_or_that_have_no_text(session, campaign, silent):
    assert auto_follow_ups.ready(session, campaign) == 2
    for texts in (["Hi [first name], [one sentence on their work]"], []):
        email_texts.store(campaign, "Hello", "Dear [first name]", texts)
        session.add(campaign)
        session.commit()
        assert auto_follow_ups.ready(session, campaign) == 0 and len(auto_follow_ups.due(session, campaign)) == 2


def test_a_follow_up_claude_just_wrote_is_not_sent_before_you_read_it(client, session, campaign, silent, writer):
    email_texts.store(campaign, "Hello", "Dear [first name]", [])
    campaign.the_ask = "An interview"
    session.add(campaign)
    session.commit()
    html = client.post(f"/campaigns/{campaign.id}/write-emails", data={"name": campaign.name, "auto_follow_up": ["", "1"]}).text
    session.refresh(campaign)
    assert email_texts.read(campaign).follow_ups and not campaign.auto_follow_up
    assert "switch automatic follow-ups on again" in html and auto_follow_ups.run(session) == 0
