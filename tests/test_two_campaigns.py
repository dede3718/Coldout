"""Someone in two campaigns: the conversation of one never leaks into the other."""
from datetime import timedelta

import pytest
from sqlmodel import select

from app.models import MailEvent, Message
from app.services import campaigns as svc
from app.services import contacts as csvc
from app.services import drafting, email_texts, mail_sync, pipeline
from tests.test_mail_sync import after_join, mail, reply
from tests.test_drafting import add

ANA = "ana@roastery.example"


def role(session, campaign, name):
    return pipeline.role_stage(session, campaign.id, name).id


@pytest.fixture
def both(session, campaign):
    """Ana is talking with you in `campaign` and was just added to a new one."""
    contact, old = add(session, campaign)
    out = mail(ANA, mid="<1>")
    out.subject, out.sent_at = "Interview", after_join(old, 1)
    back = reply(ANA, after_join(old, 2), mid="<2>")
    back.subject, back.body = "Re: Interview", "Yes, SECRET details."
    mail_sync.sync_emails(session, [out, back])
    new_campaign = svc.create_campaign(session, {"name": "New", "the_ask": "A partnership"})
    new, _ = csvc.enroll(session, new_campaign.id, contact)
    session.commit()
    return old, new, new_campaign


@pytest.mark.parametrize("stage", ["replied", "agreed", "their_turn"])
def test_the_old_conversation_goes_on_without_touching_the_new_campaign(session, campaign, writer, both, stage):
    old, new, new_campaign = both
    pipeline.move_enrollments(session, [old], role(session, campaign, stage))
    session.commit()
    answer = mail(ANA, mid="<3>")
    answer.subject, answer.sent_at = "Re: Interview", after_join(new, 1)
    again = reply(ANA, after_join(new, 2), mid="<4>")
    again.subject = "RE: Interview"
    mail_sync.sync_emails(session, [answer, again])
    session.refresh(new)
    assert new.stage_id == role(session, new_campaign, "new")
    assert session.exec(select(Message).where(Message.enrollment_id == new.id)).all() == []
    assert len(session.exec(select(Message).where(Message.enrollment_id == old.id)).all()) == 4
    assert drafting.draft_mode(session, new) == "first"
    email_texts.store(new_campaign, "Partners", "Dear [first name],\n\n[one sentence on their work]", [])
    drafting.generate_draft(session, new, writer)
    assert "SECRET" not in str(writer.calls) and "Interview" not in writer.calls[-1]["user"]


def test_a_reply_to_an_archived_campaign_does_not_move_them_in_the_new_one(session, campaign, both):
    old, new, new_campaign = both
    svc.set_archived(session, campaign, True)
    late = reply(ANA, after_join(new, 1), mid="<5>")
    late.subject = "Re: Interview"
    mail_sync.sync_emails(session, [late])
    session.refresh(new)
    event = session.exec(select(MailEvent).order_by(MailEvent.id.desc())).first()
    assert new.stage_id == role(session, new_campaign, "new") and "another campaign" in event.action


def test_the_new_campaigns_first_email_counts_for_the_new_campaign(session, campaign, writer, both):
    old, new, new_campaign = both
    email_texts.store(new_campaign, "Partners", "Dear [first name], hello.", [])
    drafting.generate_draft(session, new, writer)
    first = mail(ANA, mid="<6>")
    first.subject, first.sent_at = "Partners", after_join(new, 1)
    mail_sync.sync_emails(session, [first])
    session.refresh(new)
    session.refresh(old)
    assert new.stage_id == role(session, new_campaign, "contacted") and old.stage_id == role(session, campaign, "replied")
