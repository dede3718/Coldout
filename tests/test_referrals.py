"""Step 5: referral suggestions ("talk to my colleague X") and quiet conversations."""
import json
from datetime import timedelta

import pytest
from sqlmodel import select

from app.models import Contact, Enrollment, Referral, utcnow
from app.services import mail_sync, pipeline, referrals
from app.services.reply_sorting import JevSorter, Verdict
from tests.test_mail_sync import add, role
from tests.test_reply_sorting import FakeSorter, contacted, fake_network, jev_response, reply


def events(response) -> dict:
    return json.loads(response.headers.get("HX-Trigger", "{}"))


# ---- Finding addresses and guessing names (plain code) ------------------------------------------------

def test_candidate_emails_skip_sender_and_your_own():
    text = ("Please write to Maria.Gomez@coop.example. Copying info@coop.example and me (ana@coop.example).\n"
            "Maria.Gomez@coop.example again; my boss is dany@unisg.example")
    assert referrals.candidate_emails(text, exclude={"ana@coop.example", "dany@unisg.example"}) == \
        ["maria.gomez@coop.example", "info@coop.example"]


@pytest.mark.parametrize("email,name", [
    ("maria.gomez@coop.example", ("Maria", "Gomez")),
    ("jean-luc_picard@x.example", ("Jean", "Luc Picard")),
    ("info@coop.example", ("", "")),
    ("m123@x.example", ("", "")),
])
def test_name_guess(email, name):
    assert referrals.guess_name(email) == name


# ---- The Jev question (real SDK, fake network) ---------------------------------------------------------

def test_referral_question_only_when_the_reply_has_addresses(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k" * 30)
    body = jev_response("referral", 0.95)
    body["answers"]["referral_email"] = {"type": "choice", "choice": "address_2", "confidence": 0.9,
                                         "probabilities": {"address_1": 0.04, "address_2": 0.94, "none": 0.02}}
    transport, seen = fake_network(body=body)
    verdict = JevSorter(transport).sort("Ask Maria", "Re: x", "ask", None, ["info@coop.example", "maria@coop.example"])
    question = json.loads(seen[0].content)["questions"]["referral_email"]
    assert question["criteria"]["address_1"] == "info@coop.example" and "none" in question["criteria"]
    assert (verdict.referral_email, verdict.referral_p) == ("maria@coop.example", 0.94)
    transport, seen = fake_network()
    verdict = JevSorter(transport).sort("No addresses here", "Re: x", "ask", None, [])
    assert "referral_email" not in json.loads(seen[0].content)["questions"] and verdict.referral_email is None


def test_none_means_no_referral(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k" * 30)
    body = jev_response("question", 0.9)
    body["answers"]["referral_email"] = {"type": "choice", "choice": "none", "confidence": 0.9,
                                         "probabilities": {"address_1": 0.05, "none": 0.95}}
    transport, _ = fake_network(body=body)
    assert JevSorter(transport).sort("cc info@x.example", "s", "a", None, ["info@x.example"]).referral_email is None


# ---- Suggestions through the sync -----------------------------------------------------------------------

def referral_verdict(email="maria.gomez@coop.example", p=0.92, outcome="referral"):
    return Verdict("english", 0.98, outcome, 0.95, 0.02, input_tokens=500, referral_email=email, referral_p=p)


REPLY = "I'm not the right person, please contact my colleague Maria at maria.gomez@coop.example."


def test_referral_reply_creates_a_suggestion_and_one_click_adds_the_person(client, session, campaign):
    e = contacted(session, campaign)  # Ana, ana@coop.example
    referrer = session.get(Contact, e.contact_id)
    sorter = FakeSorter(referral_verdict())
    mail_sync.sync_emails(session, [reply(body=REPLY)], sorter=sorter)
    assert sorter.calls[0]["candidates"] == ["maria.gomez@coop.example"]  # sender's own address excluded
    suggestion = session.exec(select(Referral)).one()
    assert (suggestion.email, suggestion.first_name, suggestion.last_name, suggestion.status) == \
        ("maria.gomez@coop.example", "Maria", "Gomez", "pending")
    html = client.get("/inbox").text
    assert "People you were referred to (1)" in html and "Suggested by Ana" in html
    assert 'id="needs-you-count" >1</span>' in html
    r = client.post(f"/referrals/{suggestion.id}/add")
    assert events(r)["toast"]["message"] == "Maria Gomez added to “Coffee chain interviews” (To contact)."
    session.expire_all()
    maria = session.exec(select(Contact).where(Contact.email == "maria.gomez@coop.example")).one()
    assert "Referred by Ana" in maria.notes and maria.company_id == referrer.company_id
    enrollment = session.exec(select(Enrollment).where(Enrollment.contact_id == maria.id)).one()
    assert enrollment.campaign_id == campaign.id and enrollment.stage_id == role(session, campaign, "new").id
    assert session.get(Referral, suggestion.id).status == "added"
    assert client.post(f"/referrals/{suggestion.id}/add").status_code == 404


def test_existing_contact_is_reused_not_duplicated(client, session, campaign):
    from app.services import campaigns as camp_svc
    other = camp_svc.create_campaign(session, {"name": "Other"})
    add(session, other, "Maria", "maria.gomez@coop.example")
    contacted(session, campaign)
    mail_sync.sync_emails(session, [reply(body=REPLY)], sorter=FakeSorter(referral_verdict()))
    client.post(f"/referrals/{session.exec(select(Referral)).one().id}/add")
    session.expire_all()
    assert len(session.exec(select(Contact).where(Contact.email == "maria.gomez@coop.example")).all()) == 1


@pytest.mark.parametrize("verdict", [referral_verdict(p=0.4), referral_verdict(outcome="question")])
def test_no_suggestion_when_unsure_or_not_a_referral(session, campaign, verdict):
    contacted(session, campaign)
    mail_sync.sync_emails(session, [reply(body=REPLY)], sorter=FakeSorter(verdict))
    assert session.exec(select(Referral)).all() == []


def test_dismiss_and_panel_buttons(client, session, campaign):
    e = contacted(session, campaign)
    mail_sync.sync_emails(session, [reply(body=REPLY)], sorter=FakeSorter(referral_verdict()))
    panel = client.get(f"/enrollments/{e.id}/panel").text
    assert "Referred you to" in panel and "Add as contact" in panel
    suggestion = session.exec(select(Referral)).one()
    r = client.post(f"/referrals/{suggestion.id}/dismiss?where=panel")
    assert r.text == "" and events(r)["toast"]["message"] == "Suggestion dismissed."
    assert "People you were referred to" not in client.get("/inbox").text
    assert "Referred you to" not in client.get(f"/enrollments/{e.id}/panel").text


# ---- Quiet conversations -----------------------------------------------------------------------------------

def waiting_on_them(session, campaign, days):
    _, e = add(session, campaign, "Ana", "ana@coop.example")
    pipeline.move_enrollments(session, [e], role(session, campaign, "their_turn").id,
                              now=utcnow() - timedelta(days=days))
    session.commit()
    return e


def test_quiet_after_the_follow_up_delay(client, session, campaign):
    waiting_on_them(session, campaign, days=6)  # campaign follow-up delay: 5 days
    status = pipeline.pipeline_status(session, campaign)
    assert status.quiet == 1
    html = client.get(f"/campaigns/{campaign.id}").text
    assert "1 conversation quiet" in html and "no reply for 5+ days" in html
    their_turn = role(session, campaign, "their_turn")
    rows = client.get(f"/campaigns/{campaign.id}/rows?stage={their_turn.id}").text
    assert "Quiet for 6 days" in rows


def test_not_quiet_yet(client, session, campaign):
    waiting_on_them(session, campaign, days=2)
    assert pipeline.pipeline_status(session, campaign).quiet == 0
    assert "quiet" not in client.get(f"/campaigns/{campaign.id}").text.lower().replace("quietly", "")
