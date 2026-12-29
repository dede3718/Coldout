"""Step 3: Jev sorts replies (fake Jev, plus the real SDK against a fake network) and the "Needs you" page."""
import re
import json
from datetime import timedelta

import httpx2
import pytest
from sqlmodel import select

from app.models import AiCall, Judgment, MailEvent, Message, StageChange, utcnow
from app.services import drafting, jev, mail_sync, pipeline
from app.services.outlook import ReceivedEmail
from app.services.reply_sorting import JevSorter, Verdict, decide
from tests.test_mail_sync import add, role

ALL_ROLES = {"new", "contacted", "follow_up", "replied", "your_turn", "their_turn", "agreed", "meeting", "won", "lost"}


def v(outcome="agrees", outcome_p=0.93, language="english", language_p=0.98, stop_p=0.02):
    return Verdict(language=language, language_p=language_p, outcome=outcome, outcome_p=outcome_p, stop_p=stop_p,
                   input_tokens=600)


# ---- The rules (plain code) -------------------------------------------------------------------------

@pytest.mark.parametrize("verdict,auto,role,reason_part", [
    (v(), True, "agreed", "Jev: agrees (93%)"),
    (v("question"), True, "your_turn", "asks something"),
    (v("later"), True, "your_turn", "not now"),
    (v("referral"), True, "your_turn", "refers you"),
    (v("declines"), True, "lost", "declines"),
    (v("out_of_office"), True, None, "out-of-office"),
    (v(language="french"), True, "agreed", "agrees (93%)"),
    (v("declines", language="german"), True, "lost", "declines"),
    (v(outcome_p=0.79, language="french"), False, "replied", "Jev isn't sure (79%)"),
    (v(language="other"), False, "replied", "written in another language"),
    (v(language_p=0.5), True, "agreed", "agrees"),  # half English, half French: what they answer is what counts
    (v(outcome_p=0.6), False, "replied", "Jev isn't sure (60%)"),
    (v(stop_p=0.9), True, "lost", "asked not to be contacted"),
    (v(stop_p=0.5), False, "replied", "may be asking not to be contacted"),
    (v("unclear"), False, "replied", "unclear"),
    (v(stop_p=0.95, language="french"), True, "lost", "asked not to be contacted"),
    (v(stop_p=0.5, language="german"), False, "replied", "may be asking not to be contacted"),
])
def test_decision_rules(verdict, auto, role, reason_part):
    decision = decide(verdict, ALL_ROLES)
    assert (decision.auto, decision.role) == (auto, role) and reason_part in decision.reason


def test_no_auto_move_when_the_campaign_lacks_the_stage():
    decision = decide(v(), ALL_ROLES - {"agreed"})
    assert not decision.auto and "no stage for that" in decision.reason


def test_without_jev_the_reply_waits_for_you():
    assert decide(None, ALL_ROLES).reason.startswith("Jev isn't set up")
    assert decide(None, ALL_ROLES, "Jev failed: can't reach TypeSafe").reason == "Jev failed: can't reach TypeSafe"


# ---- The real SDK, fake network ------------------------------------------------------------------------

def jev_response(outcome="agrees", outcome_p=0.9, language="english", stop=0.02):
    outcomes = ["question", "agrees", "later", "referral", "declines", "out_of_office", "unclear"]
    rest = (1 - outcome_p) / (len(outcomes) - 1)
    return {"model": "jev-1.13.0", "usage": {"input_tokens": 700, "output_tokens": 20}, "answers": {
        "language": {"type": "choice", "choice": language, "confidence": 0.9,
                     "probabilities": {k: (0.97 if k == language else 0.01) for k in ("english", "french", "german", "other")}},
        "outcome": {"type": "choice", "choice": outcome, "confidence": 0.8,
                    "probabilities": {k: (outcome_p if k == outcome else rest) for k in outcomes}},
        "stop": {"type": "noul", "noul": stop}}}


def fake_network(status=200, body=None):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx2.Response(status, json=body if body is not None else jev_response())
    return httpx2.MockTransport(handler), seen


def test_request_sent_to_jev(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k" * 30)
    transport, seen = fake_network()
    verdict = JevSorter(transport).sort("Happy to help!", "Re: Interview", "A 20-minute interview",
                                        {"subject": "Interview", "text": "Dear Ana"})
    body = json.loads(seen[0].content)
    assert str(seen[0].url) == "https://api.typesafe.ai/v1/systemone" and body["model"] == "jev-latest"
    assert set(body["questions"]) == {"language", "outcome", "stop"}
    assert body["questions"]["stop"]["type"] == "noul"
    assert list(body["questions"]["outcome"]["criteria"])[-1] == "unclear"  # catch-all last
    assert body["state"]["reply"] == {"subject": "Re: Interview", "text": "Happy to help!"}
    assert body["state"]["request_they_are_answering"] == "A 20-minute interview"
    assert body["state"]["earlier_email_from_sender"]["subject"] == "Interview"
    assert (verdict.outcome, verdict.outcome_p, verdict.language, verdict.input_tokens) == ("agrees", 0.9, "english", 700)
    assert verdict.cost_usd == pytest.approx(700 * 0.042 / 1_000_000)


@pytest.mark.parametrize("status,message", [(401, "rejected the key"), (429, "busy"), (500, "had a problem")])
def test_jev_errors_become_short_messages(monkeypatch, status, message):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k" * 30)
    transport, _ = fake_network(status, {"error": {"message": "x"}})
    with pytest.raises(jev.JevError, match=message):
        JevSorter(transport).sort("text", "subject", "ask", None)


# ---- Sync with a fake Jev -----------------------------------------------------------------------------

class FakeSorter:
    def __init__(self, verdict=None, error=None, available=True):
        self.verdict, self.error, self._available, self.calls = verdict or v(), error, available, []

    def available(self):
        return self._available

    def sort(self, reply_text, subject, request, earlier_email, candidates=None, names=None):
        self.calls.append({"text": reply_text, "subject": subject, "request": request, "earlier": earlier_email,
                           "candidates": candidates, "names": names})
        if self.error:
            raise jev.JevError(self.error)
        return self.verdict


def contacted(session, campaign, email="ana@coop.example"):
    _, e = add(session, campaign, "Ana", email)
    pipeline.move_enrollments(session, [e], role(session, campaign, "contacted").id)
    session.add(Message(enrollment_id=e.id, direction="out", status="sent", subject="Interview request",
                        body="Dear Ana, would you have 20 minutes?", sent_at=utcnow(), external_id="out-1"))
    session.commit()
    return e


def reply(email="ana@coop.example", body="Happy to help, when suits you?", msg_id="<r1@x>"):
    return ReceivedEmail(external_id=msg_id, received_at=utcnow() + timedelta(minutes=1), subject="Re: Interview request",
                         sender=email, body=body)


def test_confident_english_reply_is_moved_by_jev(session, campaign):
    e = contacted(session, campaign)
    sorter = FakeSorter(v("agrees", 0.93))
    report = mail_sync.sync_emails(session, [reply()], sorter=sorter)
    session.refresh(e)
    assert e.stage_id == role(session, campaign, "agreed").id
    assert session.exec(select(StageChange).order_by(StageChange.id.desc())).first().source == "ai"
    assert session.exec(select(MailEvent)).one().action == "moved to Scheduling — Jev: agrees (93%)"
    assert "1 reply received (1 sorted by Jev)" in report.summary()
    # Jev saw the reply, what we asked and our last email; its answers and cost are kept.
    assert sorter.calls[0]["text"] == "Happy to help, when suits you?"
    assert sorter.calls[0]["request"] == "A 30-min call"
    assert sorter.calls[0]["earlier"]["text"].startswith("Dear Ana")
    assert {j.question_key for j in session.exec(select(Judgment))} == {"reply_language", "reply_outcome", "reply_stop"}
    call = session.exec(select(AiCall)).one()
    assert call.purpose == "reply_sort" and call.input_tokens == 600
    assert drafting.total_cost(session) == (0, 0)  # Jev isn't counted as Claude drafting
    assert drafting.jev_cost(session)[1] == 1


@pytest.mark.parametrize("language,body", [("french", "Avec plaisir, quand vous voulez."),
                                           ("german", "Gerne, nächste Woche passt mir gut.")])
def test_confident_french_and_german_replies_are_moved_by_jev(session, campaign, language, body):
    e = contacted(session, campaign)
    mail_sync.sync_emails(session, [reply(body=body)], sorter=FakeSorter(v("agrees", 0.95, language=language)))
    session.refresh(e)
    assert e.stage_id == role(session, campaign, "agreed").id


@pytest.mark.parametrize("outcome,target", [("question", "your_turn"), ("agrees", "agreed")])
def test_a_reply_moves_someone_out_of_awaiting_reply(session, campaign, outcome, target):
    e = contacted(session, campaign)
    pipeline.move_enrollments(session, [e], role(session, campaign, "their_turn").id)
    mail_sync.sync_emails(session, [reply(body="Is this for a university or for a company?")],
                          sorter=FakeSorter(v(outcome, 0.95)))
    session.refresh(e)
    assert e.stage_id == role(session, campaign, target).id


def test_reply_in_another_language_waits_for_you_with_jevs_suggestion(client, session, campaign):
    e = contacted(session, campaign)
    mail_sync.sync_emails(session, [reply(body="Volentieri, quando vuole.")],
                          sorter=FakeSorter(v("agrees", 0.95, language="other")))
    session.refresh(e)
    assert e.stage_id == role(session, campaign, "replied").id
    assert session.exec(select(MailEvent)).one().action == \
        "moved to Replied — needs your decision: written in another language"
    html = client.get(f"/campaigns/{campaign.id}?stage={role(session, campaign, 'replied').id}").text
    assert "Volentieri, quando vuole." in html and "Jev: agrees (95%), written in another language." in html
    scheduling = role(session, campaign, "agreed")
    assert re.search(rf'class="btn btn-primary"[^>]*hx-post="/enrollments/{e.id}/move" hx-vals=\'{{"stage_id": "{scheduling.id}"}}\'', html)
    assert "1 reply to sort" in client.get("/campaigns").text


def test_out_of_office_found_by_jev_moves_nobody(session, campaign):
    e = contacted(session, campaign)
    report = mail_sync.sync_emails(session, [reply(body="I am away until 20 October.")],
                                   sorter=FakeSorter(v("out_of_office", 0.95)))
    session.refresh(e)
    assert e.stage_id == role(session, campaign, "contacted").id and report.auto_replies == 1
    assert "nobody moved" in session.exec(select(MailEvent)).one().action


@pytest.mark.parametrize("sorter,reason", [
    (FakeSorter(available=False), "Jev isn't set up"),
    (FakeSorter(error="can't reach TypeSafe"), "Jev failed: can't reach TypeSafe"),
])
def test_reply_waits_for_you_when_jev_is_missing_or_fails(session, campaign, sorter, reason):
    e = contacted(session, campaign)
    mail_sync.sync_emails(session, [reply()], sorter=sorter)
    session.refresh(e)
    assert e.stage_id == role(session, campaign, "replied").id
    assert reason in session.exec(select(MailEvent)).one().action


def test_reply_without_text_keeps_the_plain_rule(session, campaign):
    e = contacted(session, campaign)
    sorter = FakeSorter()
    mail_sync.sync_emails(session, [reply(body=None)], sorter=sorter)
    assert sorter.calls == [] and session.exec(select(MailEvent)).one().action == "moved to Replied"


def test_ambiguous_reply_is_sorted_once_you_pick_the_campaign(session, campaign):
    from app.services import campaigns as camp_svc
    from app.services import contacts as csvc
    other = camp_svc.create_campaign(session, {"name": "Partnerships", "the_ask": "A partnership call"})
    contact, _e1 = add(session, campaign, "Ana", "ana@coop.example")
    e2, _ = csvc.enroll(session, other.id, contact)
    session.commit()
    sorter = FakeSorter(v("question", 0.9))
    mail_sync.sync_emails(session, [reply(body="What is this about?")], sorter=sorter)
    assert sorter.calls == []  # no campaign yet, so nothing to judge against
    mail_sync.resolve_review(session, session.exec(select(MailEvent)).one(), e2.id, sorter=sorter)
    session.refresh(e2)
    assert sorter.calls[0]["request"] == "A partnership call"
    assert e2.stage_id == role(session, other, "your_turn").id


# ---- Sorting replies in "Replied" --------------------------------------------------------------------------------

def test_sorting_a_reply_moves_and_offers_undo(client, session, campaign):
    e = contacted(session, campaign)
    mail_sync.sync_emails(session, [reply(body="Danke, gerne.")], sorter=FakeSorter(v(outcome_p=0.6, language="german")))
    get_back = role(session, campaign, "your_turn")
    r = client.post(f"/enrollments/{e.id}/move", data={"stage_id": str(get_back.id)})
    events = json.loads(r.headers["HX-Trigger"])
    assert events["toast"]["message"] == "Moved Ana to “Reply to them”." and events["toast"]["action"]["label"] == "Undo"
    replied = client.get(f"/campaigns/{campaign.id}/rows?stage={role(session, campaign, 'replied').id}").text
    assert events["contactsChanged"] and "Danke, gerne." not in replied and "No replies to sort" in replied
    session.refresh(e)
    assert e.stage_id == get_back.id
    client.post(events["toast"]["action"]["url"])
    session.refresh(e)
    assert e.stage_id == role(session, campaign, "replied").id


def test_replied_lists_hand_moved_and_unread_replies_too(client, session, campaign):
    _, e = add(session, campaign, "Ben", "ben@x.example")
    pipeline.move_enrollments(session, [e], role(session, campaign, "replied").id)
    session.commit()
    html = client.get(f"/campaigns/{campaign.id}?stage={e.stage_id}").text
    assert "Ben" in html and "moved here manually" in html


def test_ambiguous_campaign_emails_ask_which_campaign(client, session, campaign):
    from app.services import campaigns as camp_svc
    from app.services import contacts as csvc
    other = camp_svc.create_campaign(session, {"name": "Partnerships"})
    contact, _ = add(session, campaign, "Ana", "ana@coop.example")
    csvc.enroll(session, other.id, contact)
    session.commit()
    mail_sync.sync_emails(session, [reply()])
    for page in ("/campaigns", f"/campaigns/{campaign.id}", f"/campaigns/{other.id}"):
        html = client.get(page).text
        assert "Partnerships" in html and 'hx-post="/sync/review/' in html, page


def test_old_needs_you_address_leads_to_campaigns(client):
    assert client.get("/inbox", follow_redirects=False).headers["location"] == "/campaigns"


def test_panel_shows_jevs_reading_of_a_reply(client, session, campaign):
    e = contacted(session, campaign)
    mail_sync.sync_emails(session, [reply(body="Avec plaisir.")], sorter=FakeSorter(v("agrees", 0.9, language="french")))
    html = client.get(f"/enrollments/{e.id}/panel").text
    assert "Jev: agrees (90%) · written in French" in html


def test_unexpected_jev_crash_does_not_break_the_sync(session, campaign):
    class Broken(FakeSorter):
        def sort(self, *args):
            raise KeyError("answers")
    e = contacted(session, campaign)
    mail_sync.sync_emails(session, [reply()], sorter=Broken())
    session.refresh(e)
    assert e.stage_id == role(session, campaign, "replied").id
    assert "Jev failed unexpectedly (KeyError)" in session.exec(select(MailEvent)).one().action
