"""Step 5: referral suggestions ("talk to my colleague X") and quiet conversations."""
import json
from datetime import timedelta

import pytest
from sqlmodel import select

from app.models import Contact, Enrollment, MailEvent, Referral, Stage, utcnow
from app.services import contacts as csvc
from app.services import mail_sync, pipeline, referrals
from app.services.reply_sorting import JevSorter, Verdict
from tests.test_mail_sync import add, role
from tests.test_reply_sorting import FakeSorter, contacted, fake_network, jev_response, reply


def events(response) -> dict:
    return json.loads(response.headers.get("HX-Trigger", "{}"))


# ---- Finding addresses and guessing names (plain code) ------------------------------------------------

def test_candidate_emails_skip_sender_and_your_own():
    text = ("Please write to Maria.Gomez@coop.example. Copying info@coop.example and me (ana@coop.example).\n"
            "Maria.Gomez@coop.example again; my boss is sam@uni.example")
    assert referrals.candidate_emails(text, exclude={"ana@coop.example", "sam@uni.example"}) == \
        ["maria.gomez@coop.example", "info@coop.example"]


@pytest.mark.parametrize("email,name", [
    ("maria.gomez@coop.example", ("Maria", "Gomez")),
    ("jean-luc_picard@x.example", ("Jean", "Luc Picard")),
    ("info@coop.example", ("", "")),
    ("m123@x.example", ("", "")),
])
def test_name_guess(email, name):
    assert referrals.guess_name(email) == name


@pytest.mark.parametrize("text,names", [
    ("Please contact my colleague Maria Gomez at maria@coop.example.", ["Maria Gomez"]),
    ("Contact Thomas de Vries instead.", ["Thomas de Vries", "Contact Thomas de Vries"]),
    ("Ask Ms. Keller there. Thanks, talk in October", ["Keller"]),
    ("Écrivez à Élise Müller-Roth", ["Élise Müller-Roth"]),
    ("You should talk to our head of sourcing instead.", []),
    ("Hi Sam,\nask Peter Lang.\nBest regards,\nAna Rochat", ["Peter Lang"]),  # not you, not the sender
])
def test_candidate_names(text, names):
    assert referrals.candidate_names(text, exclude=["Ana Rochat", "Sam"]) == names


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


def test_name_question_only_when_the_reply_has_names(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k" * 30)
    body = jev_response("referral", 0.95)
    body["answers"]["referral_name"] = {"type": "choice", "choice": "name_1", "confidence": 0.9,
                                        "probabilities": {"name_1": 0.93, "none": 0.07}}
    transport, seen = fake_network(body=body)
    verdict = JevSorter(transport).sort("Ask Peter Lang", "Re: x", "ask", None, [], ["Peter Lang"])
    questions = json.loads(seen[0].content)["questions"]
    assert questions["referral_name"]["criteria"]["name_1"] == "Peter Lang" and "referral_email" not in questions
    assert (verdict.referral_name, verdict.referral_name_p) == ("Peter Lang", 0.93)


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


def referred_people(session, campaign):
    return {csvc.display_name(c): (c, e, stage) for c, e, stage in session.exec(
        select(Contact, Enrollment, Stage).join(Enrollment, Enrollment.contact_id == Contact.id)
        .join(Stage, Stage.id == Enrollment.stage_id)
        .where(Enrollment.campaign_id == campaign.id, Enrollment.archived_at.is_(None)))}


def stage_of(session, enrollment):
    session.refresh(enrollment)
    return session.get(Stage, enrollment.stage_id).system_role


def test_a_clear_referral_lands_in_to_contact_by_itself(client, session, campaign):
    e = contacted(session, campaign)  # Ana, ana@coop.example
    referrer = session.get(Contact, e.contact_id)
    sorter = FakeSorter(referral_verdict())
    mail_sync.sync_emails(session, [reply(body=REPLY)], sorter=sorter)
    assert sorter.calls[0]["candidates"] == ["maria.gomez@coop.example"]  # sender's own address excluded
    assert sorter.calls[0]["names"] == ["Maria"]
    maria, enrollment, stage = referred_people(session, campaign)["Maria Gomez"]
    assert stage_of(session, e) == "lost"  # Ana's conversation is over
    assert stage.system_role == "new" and "Referred by Ana" in maria.notes and maria.company_id == referrer.company_id
    assert session.exec(select(Referral)).one().status == "added"
    assert "added Maria Gomez to To contact" in session.exec(select(MailEvent)).one().action
    assert pipeline.history(session, enrollment)[-1]["by"] == "by Jev"
    # You see where they came from, on both sides, and nothing is left to decide.
    assert "Referred by Ana" in client.get(f"/campaigns/{campaign.id}/rows").text
    assert "Referred by" in client.get(f"/enrollments/{enrollment.id}/panel").text
    panel = client.get(f"/enrollments/{e.id}/panel").text
    assert "Referred you to" in panel and "Maria Gomez</button>" in panel and "Add as contact" not in panel
    assert "referred you to" not in client.get(f"/campaigns/{campaign.id}").text
    # The same reply seen again (overlapping sync) changes nothing.
    mail_sync.sync_emails(session, [reply(body=REPLY)], sorter=sorter)
    assert len(session.exec(select(Referral)).all()) == 1


@pytest.mark.parametrize("language", ["english", "french", "german"])
def test_someone_named_without_an_address_is_added_too(client, session, campaign, language):
    e = contacted(session, campaign)
    verdict = Verdict(language, 0.98, "referral", 0.95, 0.02, referral_name="Peter Lang", referral_name_p=0.9)
    sorter = FakeSorter(verdict)
    mail_sync.sync_emails(session, [reply(body="You should talk to Peter Lang, our head of sourcing.")], sorter=sorter)
    assert sorter.calls[0]["names"] == ["Peter Lang"]
    peter, enrollment, stage = referred_people(session, campaign)["Peter Lang"]
    assert stage_of(session, e) == "lost"
    assert peter.email is None and stage.system_role == "new" and "Referred by Ana" in peter.notes
    rows = client.get(f"/campaigns/{campaign.id}/rows").text
    assert "Referred by Ana" in rows
    assert client.get(f"/enrollments/{enrollment.id}/panel").status_code == 200
    # Someone else naming him doesn't create a second Peter.
    _, bo = add(session, campaign, "Bo", "bo@other.example")
    pipeline.move_enrollments(session, [bo], role(session, campaign, "contacted").id)
    mail_sync.sync_emails(session, [reply("bo@other.example", "Ask Peter Lang.", "<r2@x>")], sorter=sorter)
    assert [r.contact_id for r in session.exec(select(Referral))] == [peter.id, peter.id]
    assert stage_of(session, bo) == "lost"


def test_a_referral_to_nobody_in_particular_needs_your_reply(session, campaign):
    e = contacted(session, campaign)
    mail_sync.sync_emails(session, [reply(body="You should talk to our head of sourcing.")],
                          sorter=FakeSorter(referral_verdict(email=None, p=0)))
    assert stage_of(session, e) == "your_turn" and session.exec(select(Referral)).all() == []


def test_the_name_in_the_reply_beats_the_one_guessed_from_the_address(session, campaign):
    contacted(session, campaign)
    verdict = Verdict("english", 0.98, "referral", 0.95, 0.02, referral_email="mg@coop.example", referral_p=0.95,
                      referral_name="Maria Gomez", referral_name_p=0.9)
    mail_sync.sync_emails(session, [reply(body="Ask Maria Gomez, mg@coop.example")], sorter=FakeSorter(verdict))
    assert referred_people(session, campaign)["Maria Gomez"][0].email == "mg@coop.example"


@pytest.mark.parametrize("verdict", [
    referral_verdict(p=0.7),  # not sure enough whose address it is
    Verdict("other", 0.98, "referral", 0.95, 0.02, referral_email="maria.gomez@coop.example", referral_p=0.95),
    Verdict("english", 0.98, "referral", 0.7, 0.02, referral_email="maria.gomez@coop.example", referral_p=0.95),
    Verdict("english", 0.98, "referral", 0.95, 0.4, referral_email="maria.gomez@coop.example", referral_p=0.95),
])
def test_a_less_clear_referral_waits_for_one_click(client, session, campaign, verdict):
    e = contacted(session, campaign)
    mail_sync.sync_emails(session, [reply(body=REPLY)], sorter=FakeSorter(verdict))
    assert "Maria Gomez" not in referred_people(session, campaign) and stage_of(session, e) == "replied"
    suggestion = session.exec(select(Referral)).one()
    assert (suggestion.email, suggestion.first_name, suggestion.last_name, suggestion.status) == \
        ("maria.gomez@coop.example", "Maria", "Gomez", "pending")
    html = client.get(f"/campaigns/{campaign.id}").text
    assert "Ana referred you to <strong>Maria Gomez</strong>" in html and f'hx-post="/referrals/{suggestion.id}/add"' in html
    r = client.post(f"/referrals/{suggestion.id}/add")
    assert events(r)["toast"]["message"] == \
        "Maria Gomez added to “Coffee chain interviews” (To contact). Ana moved to Declined."
    session.expire_all()
    assert stage_of(session, e) == "lost"
    assert referred_people(session, campaign)["Maria Gomez"][2].system_role == "new"
    assert session.get(Referral, suggestion.id).status == "added"
    assert client.post(f"/referrals/{suggestion.id}/add").status_code == 404


def test_accepting_a_suggestion_leaves_a_referrer_you_already_moved_on(client, session, campaign):
    e = contacted(session, campaign)
    mail_sync.sync_emails(session, [reply(body=REPLY)], sorter=FakeSorter(referral_verdict(p=0.7)))
    pipeline.move_enrollments(session, [e], role(session, campaign, "agreed").id)
    r = client.post(f"/referrals/{session.exec(select(Referral)).one().id}/add")
    assert "Ana moved" not in events(r)["toast"]["message"]
    session.expire_all()
    assert stage_of(session, e) == "agreed"


def test_someone_you_dismissed_is_not_added_when_named_again(client, session, campaign):
    e = contacted(session, campaign)
    mail_sync.sync_emails(session, [reply(body=REPLY)], sorter=FakeSorter(referral_verdict(p=0.7)))
    client.post(f"/referrals/{session.exec(select(Referral)).one().id}/dismiss")
    session.expire_all()
    assert stage_of(session, e) == "replied"  # dismissing moves nobody
    pipeline.move_enrollments(session, [e], role(session, campaign, "contacted").id)
    mail_sync.sync_emails(session, [reply(body=REPLY, msg_id="<r2@x>")], sorter=FakeSorter(referral_verdict()))
    assert stage_of(session, e) == "replied" and "Maria Gomez" not in referred_people(session, campaign)


@pytest.mark.parametrize("how", ["deleted", "removed"])
def test_people_you_took_out_are_never_put_back_by_themselves(client, session, campaign, how):
    ana = contacted(session, campaign)
    maria, e = add(session, campaign, "Maria", "maria.gomez@coop.example")
    client.post(f"/contacts/{maria.id}/archive" if how == "deleted" else f"/enrollments/{e.id}/remove")
    session.expire_all()
    mail_sync.sync_emails(session, [reply(body=REPLY)], sorter=FakeSorter(referral_verdict()))
    assert session.exec(select(Referral)).one().status == "pending" and stage_of(session, ana) == "replied"
    rows = client.get(f"/campaigns/{campaign.id}/rows").text  # offered as a question, not in the list
    assert "Ana referred you to <strong>Maria Gomez</strong>" in rows and 'data-ctx-name="Maria' not in rows


def test_existing_contact_is_reused_not_duplicated(client, session, campaign):
    from app.services import campaigns as camp_svc
    other = camp_svc.create_campaign(session, {"name": "Other"})
    add(session, other, "Maria", "maria.gomez@coop.example")
    contacted(session, campaign)
    mail_sync.sync_emails(session, [reply(body=REPLY)], sorter=FakeSorter(referral_verdict()))
    assert len(session.exec(select(Contact).where(Contact.email == "maria.gomez@coop.example")).all()) == 1
    assert "Maria" in referred_people(session, campaign)


@pytest.mark.parametrize("verdict", [
    referral_verdict(p=0.4), referral_verdict(outcome="question"),
    # An address nobody is sure about: the name alone isn't used instead.
    Verdict("english", 0.98, "referral", 0.95, 0.02, referral_email="maria.gomez@coop.example", referral_p=0.4,
            referral_name="Maria", referral_name_p=0.95)])
def test_no_suggestion_when_unsure_or_not_a_referral(session, campaign, verdict):
    contacted(session, campaign)
    mail_sync.sync_emails(session, [reply(body=REPLY)], sorter=FakeSorter(verdict))
    assert session.exec(select(Referral)).all() == []


def test_dismiss_and_panel_buttons(client, session, campaign):
    e = contacted(session, campaign)
    mail_sync.sync_emails(session, [reply(body=REPLY)], sorter=FakeSorter(referral_verdict(p=0.7)))
    panel = client.get(f"/enrollments/{e.id}/panel").text
    assert "Referred you to" in panel and "Add as contact" in panel
    suggestion = session.exec(select(Referral)).one()
    r = client.post(f"/referrals/{suggestion.id}/dismiss?where=panel")
    assert r.text == "" and events(r)["toast"]["message"] == "Suggestion dismissed."
    assert "referred you to" not in client.get(f"/campaigns/{campaign.id}").text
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
    assert "1 conversation waiting" in html and "no reply for 5+ days" in html
    their_turn = role(session, campaign, "their_turn")
    rows = client.get(f"/campaigns/{campaign.id}/rows?stage={their_turn.id}").text
    assert "No reply for 6 days" in rows


def test_not_quiet_yet(client, session, campaign):
    waiting_on_them(session, campaign, days=2)
    assert pipeline.pipeline_status(session, campaign).quiet == 0
    assert "quiet" not in client.get(f"/campaigns/{campaign.id}").text.lower().replace("quietly", "")
