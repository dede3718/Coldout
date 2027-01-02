"""Pages with a long list must not ask the database one question per contact."""
import pytest
from sqlalchemy import event
from sqlmodel import select

from app.models import AiCall, Company, Contact, Enrollment, Message
from app.services import campaigns, contacts, importer


def add_drafts(session, campaign, count):
    stage = contacts.stage_for_role(session, campaign.id, "new")
    for i in range(count):
        contact = Contact(first_name=f"Person {i}")
        session.add(contact)
        session.flush()
        enrollment = Enrollment(campaign_id=campaign.id, contact_id=contact.id, stage_id=stage.id)
        session.add(enrollment)
        session.flush()
        draft = Message(enrollment_id=enrollment.id, subject="Hello", body="Hi")
        session.add(draft)
        session.flush()
        session.add(AiCall(campaign_id=campaign.id, message_id=draft.id, model="m"))
    session.commit()


@pytest.mark.parametrize("page", ["", "/rows", "/review", "/sending"])
def test_more_drafts_dont_mean_more_queries(client, session, engine, page):
    queries = []
    event.listen(engine, "before_cursor_execute", lambda *args: queries.append(args[2]))
    counts = []
    for size in (2, 30):
        campaign = campaigns.create_campaign(session, {"name": f"With {size}", "the_ask": "A call"})
        add_drafts(session, campaign, size)
        queries.clear()
        assert client.get(f"/campaigns/{campaign.id}{page}").status_code == 200
        counts.append(len(queries))
    assert counts[0] == counts[1]


def test_an_import_reuses_companies_whatever_their_spelling(session, campaign):
    session.add(Company(name="Café Zürich"))
    session.commit()
    upload = importer.parse_csv("First name;Company\nAna;cafe zurich\nBen;CAFÉ ZÜRICH\nCleo;New Co\nDora;new co".encode())
    analysis = importer.analyse(session, campaign.id, upload, importer.guess_mapping(upload["headers"]))
    assert importer.commit(session, campaign.id, analysis, "fill").created == 4
    assert [c.name for c in session.exec(select(Company).order_by(Company.id))] == ["Café Zürich", "New Co"]
