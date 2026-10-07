"""The database itself must refuse inconsistent data, not only the app code."""
import time

import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from app.models import Campaign, Contact, Enrollment, Judgment, Stage
from app.services import campaigns as svc


def _first_stage(session, campaign_id) -> Stage:
    return svc.get_stages(session, campaign_id)[0]


def test_contact_email_is_unique(session):
    session.add(Contact(first_name="A", email="a@x.ch"))
    session.commit()
    session.add(Contact(first_name="B", email="a@x.ch"))
    with pytest.raises(IntegrityError):
        session.commit()


def test_several_contacts_may_have_no_email(session):
    session.add_all([Contact(first_name="A"), Contact(first_name="B")])
    session.commit()  # NULL emails don't collide


def test_contact_enrolled_once_per_campaign(session, campaign):
    contact = Contact(first_name="A")
    session.add(contact)
    session.commit()
    stage = _first_stage(session, campaign.id)
    session.add(Enrollment(campaign_id=campaign.id, contact_id=contact.id, stage_id=stage.id))
    session.commit()
    session.add(Enrollment(campaign_id=campaign.id, contact_id=contact.id, stage_id=stage.id))
    with pytest.raises(IntegrityError):
        session.commit()


def test_same_contact_can_join_two_campaigns(session, campaign):
    other = svc.create_campaign(session, {"name": "Partnerships"})
    contact = Contact(first_name="A")
    session.add(contact)
    session.commit()
    for c in (campaign, other):
        session.add(Enrollment(campaign_id=c.id, contact_id=contact.id,
                               stage_id=_first_stage(session, c.id).id))
    session.commit()


def test_enrollment_stage_must_belong_to_same_campaign(session, campaign):
    other = svc.create_campaign(session, {"name": "Other"})
    contact = Contact(first_name="A")
    session.add(contact)
    session.commit()
    foreign_stage = _first_stage(session, other.id)
    session.add(Enrollment(campaign_id=campaign.id, contact_id=contact.id, stage_id=foreign_stage.id))
    with pytest.raises(IntegrityError):
        session.commit()


def test_foreign_keys_are_enforced(session):
    session.add(Stage(campaign_id=9999, name="Ghost"))
    with pytest.raises(IntegrityError):
        session.commit()


def test_stage_kind_is_checked(session, campaign):
    session.add(Stage(campaign_id=campaign.id, name="Weird", kind="maybe"))
    with pytest.raises(IntegrityError):
        session.commit()


def test_judgment_needs_a_subject(session):
    session.add(Judgment(question_key="reply_intent", answer="interested"))
    with pytest.raises(IntegrityError):
        session.commit()


def test_timestamps_are_utc_aware_and_updated(engine, campaign):
    with Session(engine) as s:
        c = s.get(Campaign, campaign.id)
        assert c.created_at.tzinfo is not None
        before = c.updated_at
        time.sleep(0.01)
        c.name = "Renamed"
        s.add(c)
        s.commit()
        s.refresh(c)
        assert c.updated_at > before
