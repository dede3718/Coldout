"""Sending approved emails after the bulk review. Every mailbox here is fake: nothing is really sent."""
import time
from datetime import timedelta

import httpx
import pytest
from sqlmodel import Session, select

from app.db import make_engine, run_migrations
from app.models import Contact, Enrollment, Message, Outgoing, utcnow
from app.services import campaigns as camp_svc, contacts as csvc, gmail, mail_sync, mailbox, outlook, sending
from app.services.oauth import ServiceUnavailable
from app.services.outlook import MaybeSent, OutlookUnavailable, ReceivedEmail, RefusedEmail, SentEmail
from tests.fake_google import draft_email, gmail_message
from tests.test_email_account import google, joined, opened, signed_in, web  # noqa: F401 - fixtures
from tests.test_mail_sync import FakeOutlook, add, role

ME = "sam@x.example"


@pytest.fixture
def three(session, campaign):
    """Three people with a draft each, and an address to send from."""
    mail_sync.use_account(session, "outlook", ME)
    drafts = []
    for name in ("Ana", "Bo", "Cleo"):
        _, e = add(session, campaign, name, f"{name.lower()}@coop.example")
        joined(session, e)
        m = Message(enrollment_id=e.id, direction="out", status="draft", subject=f"Hello {name}", body=f"Dear {name}")
        session.add(m)
        drafts.append(m)
    session.commit()
    return drafts


class Mailer:
    """Stands in for the mailbox when sending."""

    def __init__(self, *problems):
        self.sent, self.problems = [], list(problems)

    def __call__(self, email):
        problem = self.problems.pop(0) if self.problems else None
        if problem:
            raise problem
        self.sent.append(email)


def ready(session, campaign, *drafts):
    """Approve these, press Send, and let the undo time pass with an up-to-date mailbox. Returns that moment."""
    for d in drafts:
        sending.approve(session, d)
    pressed = utcnow()
    sending.send_approved(session, campaign.id, pressed)
    mail_sync.save_settings({"last_sync": (pressed + timedelta(seconds=1)).isoformat(), "last_error": None})
    return pressed + sending.UNDO_TIME


def statuses(session):
    session.expire_all()
    return [r.status for r in session.exec(select(Outgoing).order_by(Outgoing.id))]


def drain(session, mailer, now):
    for _ in range(10):
        if not sending.send_next(session, mailer, now):
            return


def test_review_approve_send_through_the_pages(client, session, campaign, three):
    page = client.get(f"/campaigns/{campaign.id}/review").text
    assert ">Send</button>" in page and "Send all 3" in page and "Open in Outlook" not in page
    a, b, c = three
    r = client.post(f"/campaigns/{campaign.id}/review/{a.id}/send", data={"subject": "Hello Ana!", "body": "Edited"})
    assert "Hello Bo" in r.text
    client.post(f"/campaigns/{campaign.id}/review/{b.id}/send")
    bar = client.get(f"/campaigns/{campaign.id}/sending").text
    assert "Undo" in bar and statuses(session) == ["scheduled", "scheduled"]
    assert client.post(f"/messages/{a.id}/save", data={"body": "Changed later"}).status_code == 409, "on its way as shown"
    mailer = Mailer()
    assert sending.send_next(session, mailer) is False, "nothing leaves during the undo time"
    stopped = client.post(f"/campaigns/{campaign.id}/send/stop")
    session.expire_all()
    assert "reviewChanged" in stopped.headers["hx-trigger"] and statuses(session) == []
    assert [m.status for m in three] == ["draft"] * 3, "Undo makes them drafts again"
    for m in (a, b):
        sending.approve(session, m)
    mail_sync.save_settings({"last_sync": (utcnow() + timedelta(seconds=5)).isoformat()})
    sending.send_approved(session, campaign.id)
    drain(session, mailer, utcnow() + sending.UNDO_TIME)
    assert [(e.to, e.subject, e.body) for e in mailer.sent] == [
        ("ana@coop.example", "Hello Ana!", "Edited"), ("bo@coop.example", "Hello Bo", "Dear Bo")]
    assert "2 emails sent" in client.get(f"/campaigns/{campaign.id}/sending", headers={"hx-current-url": "/review"}).text
    drain(session, mailer, utcnow() + timedelta(hours=1))
    assert len(mailer.sent) == 2, "never twice, and never the one you didn't send"


def test_take_back_makes_it_a_draft_again(client, session, campaign, three):
    row = sending.approve(session, three[0])
    assert "<h3>Ready to send</h3>" in client.get(f"/enrollments/{three[0].enrollment_id}/panel").text
    client.post(f"/campaigns/{campaign.id}/outgoing/{row.id}/take-back")
    session.expire_all()
    assert three[0].status == "draft" and statuses(session) == []


def test_send_from_the_panel_keeps_the_edits_and_can_be_undone(client, session, three):
    r = client.post(f"/messages/{three[0].id}/send", data={"subject": "Hello Ana!", "body": "Edited"})
    session.expire_all()
    assert "Sending in a minute" in r.text and ">Undo</button>" in r.text and "sendingChanged" in r.headers["HX-Trigger"]
    assert statuses(session) == ["scheduled"] and (three[0].subject, three[0].body) == ("Hello Ana!", "Edited")
    client.post(f"/messages/{three[0].id}/take-back")
    assert statuses(session) == [] and three[0].status == "draft"


def test_needs_an_address_to_send_from(client, session, campaign, three):
    sending.approve(session, three[0])
    mail_sync.save_settings({"address": ""})
    r = client.post(f"/campaigns/{campaign.id}/send")
    assert "Choose the address" in r.headers["hx-trigger"] and statuses(session) == ["approved"]
    review = client.get(f"/campaigns/{campaign.id}/review").text
    assert ">Send</button>" not in review and "Connect your email to send" in review


def test_waits_for_a_mailbox_check_and_gives_up_after_a_while(session, campaign, three):
    now, mailer = ready(session, campaign, three[0]), Mailer()
    mail_sync.save_settings({"last_error": "No internet"})
    assert not sending.send_next(session, mailer, now) and statuses(session) == ["scheduled"]
    sending.send_next(session, mailer, now + sending.FRESH + sending.CHECK_PATIENCE + timedelta(seconds=1))
    assert statuses(session) == ["approved"] and mailer.sent == []


def test_people_who_replied_or_changed_are_held_back(session, campaign, three):
    a, b, c = three
    now, mailer = ready(session, campaign, a, b, c), Mailer()
    mail_sync.sync_emails(session, [ReceivedEmail("<r>", utcnow(), "Hi", "ana@coop.example", body="No thanks")])
    contact = session.get(csvc.Contact, session.get(Enrollment, b.enrollment_id).contact_id)
    contact.email = "bo@new.example"
    session.add(contact)
    session.commit()
    drain(session, mailer, now)
    assert statuses(session) == ["held", "held", "sent"] and [e.to for e in mailer.sent] == ["cleo@coop.example"]


@pytest.mark.parametrize("problem,expected", [
    (OutlookUnavailable("Closed"), ["approved", "approved", "approved"]),  # certain: nothing left
    (MaybeSent("Connection broke"), ["unsure", "approved", "approved"]),   # ask, don't guess
    (ValueError("?"), ["unsure", "approved", "approved"]),
    (RefusedEmail("Bad address"), ["held", "sent", "sent"]),               # only that one
])
def test_problems_while_sending(session, campaign, three, problem, expected):
    now = ready(session, campaign, *three)
    drain(session, Mailer(problem), now)
    assert statuses(session) == expected


def test_unsure_is_settled_by_you_or_by_the_sent_folder(client, session, campaign, three):
    now = ready(session, campaign, three[0], three[1])
    drain(session, Mailer(MaybeSent("?")), now)
    assert "was this email sent?" in client.get(f"/campaigns/{campaign.id}/sending").text
    row = sending.entry(session, three[0].id)
    client.post(f"/campaigns/{campaign.id}/outgoing/{row.id}/not-sent")
    assert statuses(session) == ["approved", "approved"]
    row.status = "unsure"
    session.add(row)
    session.commit()
    mail_sync.sync_emails(session, [SentEmail("<s>", utcnow(), "Hello Ana", ["ana@coop.example"])])
    assert statuses(session) == ["sent", "approved"]


def test_nothing_goes_out_by_itself_after_a_restart(session, campaign, three):
    now = ready(session, campaign, *three)
    row = sending.entry(session, three[0].id)
    row.status = "sending"  # the PC lost power right here
    session.add(row)
    session.commit()
    sending.recover(session)
    assert statuses(session) == ["unsure", "approved", "approved"]
    assert not sending.send_next(session, Mailer(), now)


def test_disconnecting_the_address_stops_what_was_scheduled(session, campaign, three):
    now, mailer = ready(session, campaign, three[0]), Mailer()
    mail_sync.use_account(session, "outlook", "other@x.example")
    mail_sync.disconnect(session, ME)
    drain(session, mailer, now)
    assert statuses(session) == ["approved"] and mailer.sent == []


def test_the_sync_knows_the_campaign_of_an_email_coldout_sent(session, campaign, three):
    other = camp_svc.create_campaign(session, {"name": "Partnerships"})
    ana = session.get(Enrollment, three[0].enrollment_id)
    second, _ = csvc.enroll(session, other.id, session.get(csvc.Contact, ana.contact_id))
    joined(session, second)
    drain(session, Mailer(), ready(session, campaign, three[0]))
    report = mail_sync.sync_emails(session, [SentEmail("<s>", utcnow() + timedelta(minutes=2), "Hello Ana", ["ana@coop.example"])])
    session.refresh(ana), session.refresh(second)
    assert report.needs_review == 0 and ana.stage_id == role(session, campaign, "contacted").id
    assert second.stage_id == role(session, other, "new").id


def test_the_background_sender_on_a_real_database_file(tmp_path):
    """Real thread and real migrations: three emails, one at a time, once each."""
    url = f"sqlite:///{(tmp_path / 't.db').as_posix()}"
    run_migrations(url)
    engine = make_engine(url)
    mailer = Mailer()
    with Session(engine) as s:
        c = camp_svc.create_campaign(s, {"name": "Test"})
        mail_sync.use_account(s, "outlook", ME)
        stop = sending.start_background(engine, mailer, pause=0.01, check_every=0.02)
        for i in range(3):
            _, e = add(s, c, f"P{i}", f"p{i}@coop.example")
            m = Message(enrollment_id=e.id, direction="out", status="draft", subject="Hi", body="Text")
            s.add(m)
            s.commit()
            sending.approve(s, m)
        long_ago = utcnow() - sending.UNDO_TIME
        mail_sync.save_settings({"last_sync": utcnow().isoformat()})
        sending.send_approved(s, c.id, long_ago)
    try:
        deadline = time.time() + 10
        while sending.busy(engine) and time.time() < deadline:
            time.sleep(0.02)
        assert sorted(e.to for e in mailer.sent) == [f"p{i}@coop.example" for i in range(3)]
    finally:
        stop.set()
        sending._wake.set()
        engine.dispose()


# ---- Handing the email to Gmail or Outlook -----------------------------------------------------------------

def test_gmail_sends_in_the_conversation(signed_in, monkeypatch):  # noqa: F811
    signed_in.messages = [gmail_message("r1", utcnow(), sender="ana@coop.example", subject="Re: Interview")]
    posted = []
    real = signed_in.handle

    def handle(request):
        if request.url.path.endswith("/messages/send"):
            posted.append(__import__("json").loads(request.content))
            return httpx.Response(200, json={"id": "new"})
        return real(request)
    monkeypatch.setattr(signed_in, "handle", handle)
    mailbox.send(sending.Email("ana@coop.example", "x", "Thursday works", "<r1@mail>", True))
    message = draft_email(posted[0])
    assert posted[0]["threadId"] == "t-r1" and message["Subject"] == "Re: Interview" and message["To"] == "ana@coop.example"
    with pytest.raises(RefusedEmail):
        mailbox.send(sending.Email("ana@coop.example", "x", "Text", "<unknown@mail>", True))
    assert len(posted) == 1


@pytest.mark.parametrize("answer,error", [(500, MaybeSent), (httpx.ReadTimeout("slow"), MaybeSent),
                                          (httpx.ConnectError("offline"), ServiceUnavailable), (400, RefusedEmail)])
def test_gmail_never_repeats_an_email_that_may_have_left(signed_in, monkeypatch, answer, error):  # noqa: F811
    tries = []
    real = signed_in.handle

    def handle(request):
        if not request.url.path.endswith("/messages/send"):
            return real(request)
        tries.append(1)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer, json={})
    monkeypatch.setattr(signed_in, "handle", handle)
    with pytest.raises(error):
        mailbox.send(sending.Email("ana@coop.example", "Hi", "Text"))
    assert len(tries) == 1


class _Recipients(list):
    Count = property(len)

    def Remove(self, i):
        del self[i - 1]

    def ResolveAll(self):
        return True


class _Mail:
    def __init__(self, fail=False):
        self.HTMLBody, self.Recipients, self.fail, self.sent = "<body>My signature</body>", _Recipients(["me"]), fail, False
        self._oleobj_ = type("Ole", (), {"Invoke": lambda *a: None})()
        self.GetInspector = None

    def Send(self):
        if self.fail:
            raise RuntimeError("COM")
        self.sent = True


def _app(mail):
    from tests.test_email_account import _Namespace
    return type("App", (), {"GetNamespace": lambda self, n: _Namespace(ME), "CreateItem": lambda self, k: mail})()


def test_outlook_sends_with_signature_from_the_chosen_address():
    mail = _Mail()
    outlook.send_in_outlook(_app(mail), "ana@coop.example", "Hi", "Dear Ana", ME)
    assert mail.sent and mail.To == "ana@coop.example" and mail.HTMLBody == "<body><p>Dear Ana</p>My signature</body>"
    with pytest.raises(MaybeSent):
        outlook.send_in_outlook(_app(_Mail(fail=True)), "ana@coop.example", "Hi", "Dear Ana", ME)
    with pytest.raises(OutlookUnavailable):
        outlook.send_in_outlook(_app(_Mail()), "ana@coop.example", "Hi", "Dear Ana", "gone@x.example")


def test_send_all_drafts_with_one_press(client, session, campaign, three):
    three[2].body = "Dear Cleo, [one sentence about them]"
    session.add(three[2])
    session.commit()
    r = client.post(f"/campaigns/{campaign.id}/send-all")
    assert "Undo" in r.text and "1 draft not sent" in r.headers["hx-trigger"] and "reviewChanged" in r.headers["hx-trigger"]
    session.expire_all()
    assert statuses(session) == ["scheduled", "scheduled"] and three[2].status == "draft"
    mail_sync.save_settings({"last_sync": (utcnow() + timedelta(seconds=5)).isoformat(), "last_error": None})
    mailer = Mailer()
    drain(session, mailer, utcnow() + sending.UNDO_TIME)
    assert [e.to for e in mailer.sent] == ["ana@coop.example", "bo@coop.example"]


def test_send_all_without_an_account_approves_nothing(client, session, campaign, three):
    mail_sync.save_settings({"address": ""})
    assert "Choose the address" in client.post(f"/campaigns/{campaign.id}/send-all").headers["hx-trigger"]
    session.expire_all()
    assert statuses(session) == [] and three[0].status == "draft"


def test_send_one_joins_the_emails_on_their_way(session, campaign, three):
    first = sending.send_one(session, three[0])
    assert sending.send_one(session, three[1]).batch == first.batch
    assert sending.view(session, campaign.id).total == 2
    three[2].subject = ""
    with pytest.raises(sending.SendError):
        sending.send_one(session, three[2])
    assert three[2].status == "draft" and statuses(session) == ["scheduled", "scheduled"]


def test_each_campaign_sends_from_its_own_address(session, campaign, three):
    """One address that has to wait doesn't hold up the other."""
    mail_sync.use_account(session, "google", "other@x.example")
    second = camp_svc.create_campaign(session, {"name": "Partners"})
    second.send_from = "other@x.example"
    _, e = add(session, second, "Dora", "dora@coop.example")
    joined(session, e)
    draft = Message(enrollment_id=e.id, direction="out", status="draft", subject="Hello Dora", body="Dear Dora")
    session.add(draft)
    session.commit()
    now, mailer = utcnow(), Mailer()
    sending.send_one(session, three[0], now)
    sending.send_one(session, draft, now)
    mail_sync.save_settings({"last_error": "No internet"}, ME)
    mail_sync.save_settings({"last_sync": (now + timedelta(seconds=1)).isoformat(), "last_error": None}, "other@x.example")
    drain(session, mailer, now + sending.UNDO_TIME)
    assert [(m.to, m.sender) for m in mailer.sent] == [("dora@coop.example", "other@x.example")]
    mail_sync.save_settings({"last_sync": (now + timedelta(seconds=1)).isoformat(), "last_error": None}, ME)
    drain(session, mailer, now + sending.UNDO_TIME)
    assert (mailer.sent[1].to, mailer.sent[1].sender) == ("ana@coop.example", ME)


OTHER = "other@x.example"


def written_from(session, campaign, drafts, *senders, now):
    """Each of them got a first email, found by the sync in the Sent folder of that address.
    Returns a next draft for each."""
    following = []
    for d, sender in zip(drafts, senders):
        contact = session.get(Contact, session.get(Enrollment, d.enrollment_id).contact_id)
        sent = SentEmail(f"<{contact.first_name}>", now - timedelta(days=4), d.subject, [contact.email])
        mail_sync.sync_emails(session, [sent], account=sender)
        session.refresh(d)
        assert d.status == "sent"
        following.append(Message(enrollment_id=d.enrollment_id, direction="out", status="draft",
                                 subject=f"Re: {d.subject}", body="Did you see my email?"))
    session.add_all(following)
    session.commit()
    return following


def test_a_conversation_stays_on_its_address_when_the_campaign_changes(session, campaign, three):
    now = utcnow()
    first, answer = written_from(session, campaign, three[:2], ME, ME, now=now)
    mail_sync.sync_emails(session, [ReceivedEmail("<Bo-reply>", now - timedelta(days=1), "Re: Hello Bo",
                                                  "bo@coop.example", body="Tell me more")], account=ME)
    mail_sync.use_account(session, "google", OTHER)
    campaign.send_from = OTHER
    for d in (first, answer):  # Bo's answer needs a new draft
        session.refresh(d)
        d.status, d.archived_at = "draft", None
    session.commit()
    mailer = Mailer()
    assert sending.send_all(session, campaign.id, now) == (3, 0)
    assert sending.view(session, campaign.id, now).senders == sorted([ME, OTHER])
    for address in (ME, OTHER):
        mail_sync.save_settings({"last_sync": (now + timedelta(seconds=1)).isoformat(), "last_error": None}, address)
    drain(session, mailer, now + sending.UNDO_TIME)
    assert {m.to: (m.sender, m.original_id, m.answers_them) for m in mailer.sent} == {
        "ana@coop.example": (ME, "<Ana>", False), "bo@coop.example": (ME, "<Bo-reply>", True),
        "cleo@coop.example": (OTHER, None, False)}


def test_a_conversation_waits_when_its_address_is_disconnected(client, session, campaign, three):
    now = utcnow()
    first, = written_from(session, campaign, three[:1], ME, now=now)
    mail_sync.use_account(session, "google", OTHER)
    campaign.send_from = OTHER
    session.commit()
    mail_sync.disconnect(session, ME)
    with pytest.raises(sending.SendError, match="isn't connected any more"):
        sending.send_one(session, first)
    assert first.status == "draft"
    assert sending.send_all(session, campaign.id, now)[0] == 2, "the new contacts still go out"
    assert sorted(statuses(session)) == ["approved", "scheduled", "scheduled"]
    sending.stop(session, campaign.id)
    session.expire_all()
    assert ME in client.get(f"/campaigns/{campaign.id}/sending").text
    with pytest.raises(sending.SendError):  # alone, it doesn't go out from the other address either
        sending.send_approved(session, campaign.id, now)
    mail_sync.use_account(session, "outlook", ME)
    assert sending.send_approved(session, campaign.id, now) == 1
    assert sending.view(session, campaign.id, now).senders == [ME]


def test_earlier_conversations_stay_when_the_only_address_is_replaced(session, campaign, three):
    """From before Coldout noted the address of each email."""
    written_from(session, campaign, three[:1], "", now=utcnow())
    mail_sync.disconnect(session, ME)
    mail_sync.use_account(session, "google", OTHER)
    of = [mailbox.for_contact(session, session.get(Enrollment, d.enrollment_id))["address"] for d in three]
    assert of == [ME, OTHER, OTHER]
