"""Choosing the address Coldout works from: Google sign-in, Gmail reading, Outlook accounts, switching."""
import asyncio
import time
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from app import presence
from app.main import create_app
from app.models import Campaign, Enrollment, MailEvent, Meeting, Message, StageChange, utcnow
from app.services import (campaigns as camp_svc, contacts as csvc, gmail, google_auth, mail_sync, mailbox, oauth,
                          outlook, pipeline, sending, settings_store)
from app.services.outlook import CalendarMeeting, OutlookComSource, OutlookUnavailable, ReceivedEmail, SentEmail
from tests.fake_google import FakeGoogle, draft_email, gmail_message
from tests.test_mail_sync import FakeOutlook, add, role


@pytest.fixture
def google(monkeypatch):
    fake = FakeGoogle()
    monkeypatch.setattr(google_auth.account, "http", fake.client)
    monkeypatch.setattr(google_auth.account, "_access", {"token": None, "until": 0.0})
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "coldout-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "coldout-secret")
    real_sleep = time.sleep
    monkeypatch.setattr(oauth.time, "sleep", lambda s: real_sleep(0))
    return fake


@pytest.fixture
def opened():
    return []


@pytest.fixture
def web(engine, opened):
    """Coldout with the real mailbox wiring (no fake source), but nothing opens on screen."""
    app = create_app(engine, migrate=False, open_link=opened.append)
    app.state.outlook_factory = FakeOutlook()
    with TestClient(app) as c:
        yield c


@pytest.fixture
def signed_in(google, session):
    google_auth.account.finish(**google.sign_in(google_auth.account.start(8420, "/sync/google/done")))
    mail_sync.use_account(session, "google", google.address)
    return google


def joined(session, *enrollments, days=5):
    """They joined the campaign some days ago, so recent emails count."""
    for e in enrollments:
        e.created_at = utcnow() - timedelta(days=days)
        session.add(e)
    session.commit()


# ---- Signing in with Google --------------------------------------------------------------------------

def test_sign_in_with_google_from_the_page(web, google, opened):
    web.post("/sync/sign-in/google")
    assert len(opened) == 1 and opened[0].startswith("https://accounts.google.com/")
    back = google.sign_in(opened[0])
    assert google.asked["redirect_uri"].startswith("http://127.0.0.1:") and google.asked["access_type"] == "offline"
    r = web.get("/sync/google/done", params=back)
    assert r.status_code == 200 and "sam@gmail.example" in r.text and "/presence" not in r.text
    assert mailbox.current() == {"provider": "google", "address": "sam@gmail.example", "app": "Gmail",
                                 "connected": True}
    page = web.get("/settings").text
    assert "sam@gmail.example" in page and "Gmail" in page and "Connect another address" in page
    assert web.get("/sync/google/done", params=back).status_code == 400, "a sign-in can't be replayed"


def test_the_saved_sign_in_is_encrypted_and_not_in_the_settings_file(signed_in):
    assert b"refresh-secret" not in google_auth.account.of("sam@gmail.example")._token_file().read_bytes()
    assert "refresh-secret" not in settings_store.PATH.read_text(encoding="utf-8")
    assert google_auth.account.of("sam@gmail.example")._refresh_token() == "refresh-secret"


@pytest.mark.parametrize("change,message", [
    ({"state": "made-up"}, "expired"),
    ({"code": "", "error": "access_denied"}, "cancelled"),
    ({"code": "wrong"}, "accept the sign-in"),
])
def test_a_failed_sign_in_changes_nothing(web, google, opened, change, message):
    web.post("/sync/sign-in/google")
    r = web.get("/sync/google/done", params={**google.sign_in(opened[0]), **change})
    assert r.status_code == 400 and message in r.text
    assert not mail_sync.load_settings()["enabled"] and not google_auth.account._token_file().exists()


def test_unticked_gmail_permission_is_explained_and_unticked_calendar_is_accepted(web, google, opened):
    google.scopes = google_auth.READ_MAIL
    web.post("/sync/sign-in/google")
    r = web.get("/sync/google/done", params=google.sign_in(opened[-1]))
    assert r.status_code == 400 and "Gmail boxes ticked" in r.text
    google.scopes = f"{google_auth.READ_MAIL} {google_auth.WRITE_DRAFTS}"
    web.post("/sync/sign-in/google")
    r = web.get("/sync/google/done", params=google.sign_in(opened[-1]))
    assert r.status_code == 200 and "didn&#39;t allow the calendar" in r.text.replace("didn't", "didn&#39;t")
    assert mail_sync.load_settings()["read_calendar"] is False


def test_settings_shows_each_address_once(web, google, signed_in):
    page = web.get("/settings").text
    assert page.count("<strong>sam@gmail.example</strong>") == 1 and page.count(">Disconnect</button>") == 1
    assert "new campaigns" not in page.lower()


def test_without_registration_the_google_button_is_off(web, monkeypatch):
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET", raising=False)
    assert "Gmail and Outlook sign-in still has to be set up" in web.get("/settings").text
    assert "set up in this copy" in web.post("/sync/sign-in/google").text


KEY_FILE = b'{"installed": {"client_id": "own-id", "client_secret": "own-secret", "project_id": "p"}}'


def _sign_in_with_own_key(web):
    google_auth.account.save_key(google_auth.read_key_file(KEY_FILE))
    web.post("/sync/sign-in/google")


def _sent_to_token_page(google):
    return [parse_qs(r.content.decode()) for r in google.requests if str(r.url) == google_auth.account.token_url]


def test_sign_in_with_a_key_of_its_own(web, google, opened, monkeypatch):
    monkeypatch.delenv("GOOGLE_CLIENT_ID")
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET")
    _sign_in_with_own_key(web)
    assert "Gmail and Outlook sign-in still" not in web.get("/settings").text
    assert b"own-secret" not in settings_store.PATH.with_name("google_key.bin").read_bytes()
    back = google.sign_in(opened[0])
    assert google.asked["client_id"] == "own-id" and "own-secret" not in opened[0]
    assert web.get("/sync/google/done", params=back).status_code == 200
    one = google_auth.account.of("sam@gmail.example")
    saved = one._token_file().read_bytes()
    assert b"own-secret" not in saved and b"refresh-secret" not in saved, "encrypted"
    assert "own-secret" not in settings_store.PATH.read_text(encoding="utf-8") + web.get("/settings").text
    one._access.update(token=None, until=0.0)  # an hour later
    with one.http() as client:
        one._access_token(client)
    assert [(q["client_id"], q["client_secret"]) for q in _sent_to_token_page(google)] == [(["own-id"], ["own-secret"])] * 2
    google_auth.account.save_key({"client_id": "second-id", "client_secret": "s"})  # for connecting another address
    web.post("/sync/sign-in/google", data={"address": "sam@gmail.example"})  # "Sign in again" uses the same key
    google.sign_in(opened[1])
    assert google.asked["client_id"] == "own-id"


def test_disconnecting_a_key_of_its_own_leaves_other_apps_signed_in(web, google, opened):
    _sign_in_with_own_key(web)
    web.get("/sync/google/done", params=google.sign_in(opened[0]))
    web.post("/sync/disconnect", data={"address": "sam@gmail.example"})
    one = google_auth.account.of("sam@gmail.example")
    assert not one._token_file().exists() and one.own_key() is None
    assert not google.revoked, "Google would sign out every app in the same project"


@pytest.mark.parametrize("content,message", [
    (b"not json", "key file. It is the .json file"), (b"[]", "key file. It is the .json file"), (b"\xff\xfe", "key file. It is the .json file"),
    (b'{"installed": {"client_id": "x"}}', "key file. It is the .json file"), (b'{"web": {}}', "made for a website")])
def test_a_wrong_key_file_is_explained(content, message):
    with pytest.raises(oauth.ServiceUnavailable, match=message):
        google_auth.read_key_file(content)


def test_an_api_that_is_not_switched_on_is_named(signed_in):
    off = httpx.Response(403, json={"error": {"status": "PERMISSION_DENIED", "details": [{"reason": "SERVICE_DISABLED"}]}})
    client = httpx.Client(transport=httpx.MockTransport(
        lambda r: signed_in.handle(r) if str(r.url) == google_auth.account.token_url else off))
    for url, name in ((gmail.EVENTS, "Google Calendar API"), (f"{google_auth.GMAIL}/messages", "Gmail API")):
        with pytest.raises(oauth.ServiceUnavailable, match=name):
            google_auth.account.of(signed_in.address).request(client, "GET", url)


# ---- Reading Gmail and Google Calendar ---------------------------------------------------------------

def test_gmail_sync_moves_contacts_and_reads_only_their_emails(signed_in, session, campaign):
    _, ana = add(session, campaign, "Ana", "ana@coop.example")
    _, bo = add(session, campaign, "Bo", "bo@coop.example")
    joined(session, ana, bo)
    now = utcnow()
    signed_in.messages = [
        gmail_message("s1", now - timedelta(days=2), to="Ana <ANA@coop.example>, x@other.example",
                      subject="Interview request", labels=("SENT",)),
        gmail_message("s2", now - timedelta(days=2), to="bo@coop.example", subject="Interview", labels=("SENT",)),
        gmail_message("s3", now - timedelta(days=2), to="mum@home.example", subject="Private", labels=("SENT",)),
        gmail_message("r1", now - timedelta(days=1), sender="Ana <ana@coop.example>", subject="Re: Interview request",
                      text="Yes, happy to.\r\n\r\nOn Mon, 28 Dec 2026 at 10:00, Sam Example <sam@gmail.example>\r\n"
                           "wrote:\r\n\r\n> Dear Ana"),
        gmail_message("r2", now - timedelta(days=1), sender="boss@coop.example", subject="Not a contact", text="secret"),
        gmail_message("r3", now - timedelta(days=1), sender="friend@home.example", subject="Private", text="secret"),
    ]
    report = mail_sync.run_sync(session, mailbox.open_source)
    session.refresh(ana), session.refresh(bo)
    assert ana.stage_id == role(session, campaign, "replied").id
    assert bo.stage_id == role(session, campaign, "contacted").id
    assert (report.moved, report.replies, report.failed) == (2, 1, 0)
    reply = session.exec(select(MailEvent).where(MailEvent.direction == "in")).one()
    assert reply.body == "Yes, happy to." and reply.external_id.startswith("in:<r1@mail>|")
    assert session.exec(select(Message).where(Message.direction == "out", Message.status == "sent")).first()
    fetched = {r.url.path.rsplit("/", 1)[1] for r in signed_in.requests if "/messages/" in r.url.path}
    assert "r3" not in fetched, "emails from people who aren't contacts are never fetched"
    # Again: nothing is counted twice, and known emails aren't downloaded again within one connection.
    with mailbox.open_source() as source:
        mail_sync.run_sync(session, lambda: mail_sync._Borrowed(source, False))
        before = len(signed_in.requests)
        again = mail_sync.run_sync(session, lambda: mail_sync._Borrowed(source, False))
        assert not any("/messages/" in r.url.path for r in signed_in.requests[before:])
    assert not again.changed()


def test_gmail_automatic_reply_moves_nobody(signed_in, session, campaign):
    _, ana = add(session, campaign, "Ana", "ana@coop.example")
    joined(session, ana)
    signed_in.messages = [gmail_message("a", utcnow() - timedelta(hours=1), sender="ana@coop.example",
                                        subject="Away", text="Back Monday", extra={"Auto-Submitted": "auto-replied"})]
    assert mail_sync.run_sync(session, mailbox.open_source).auto_replies == 1
    session.refresh(ana)
    assert ana.stage_id == role(session, campaign, "new").id


def test_many_contacts_are_searched_in_groups(signed_in):
    people = {f"p{i}@coop.example" for i in range(70)}
    with mailbox.open_source() as source:
        assert list(source.received_since(utcnow() - timedelta(days=1), people)) == []
        assert list(source.received_since(utcnow() - timedelta(days=1), set())) == []
    searches = [r.url.params["q"] for r in signed_in.requests if r.url.path.endswith("/messages")]
    assert len(searches) == 3 and sum(q.count("from:") for q in searches) == 70


@pytest.mark.parametrize("message,expected", [
    (dict(html="<style>p{}</style><p>Oui,&nbsp;volontiers.</p><p>Ana</p>"), "Oui, volontiers.\n\nAna"),
    (dict(text="D'accord\n\nLe lun. 28 déc. 2026 à 10:00, Sam <sam@gmail.example> a\nécrit :\n\n> Bonjour"), "D'accord"),
    (dict(text="Gerne!\n\nAm Mo., 28. Dez. 2026 um 10:00 Uhr schrieb Sam <\nsam@gmail.example>:\n\n> Hallo"), "Gerne!"),
    (dict(text="On Monday I can.\nOn Tuesday too."), "On Monday I can.\nOn Tuesday too."),
])
def test_reply_text_from_gmail(message, expected):
    assert gmail.body_text(gmail_message("x", utcnow(), **message)) == expected


def test_google_calendar_meetings(signed_in, session, campaign):
    _, ana = add(session, campaign, "Ana", "ana@coop.example")
    joined(session, ana)
    start = utcnow() + timedelta(days=3)
    times = {"start": {"dateTime": start.isoformat()}, "end": {"dateTime": (start + timedelta(hours=1)).isoformat()}}
    signed_in.events = [
        {"id": "e1", "iCalUID": "uid1", "status": "confirmed", "summary": "Interview", **times,
         "organizer": {"email": "sam@gmail.example"}, "attendees": [{"email": "Ana@coop.example"}]},
        {"id": "e2", "iCalUID": "uid2", "status": "confirmed", "summary": "Dentist", **times},
        {"id": "e3", "iCalUID": "uid3", "recurringEventId": "x", "summary": "Weekly", **times,
         "attendees": [{"email": "ana@coop.example"}]},
        {"id": "e4", "iCalUID": "uid4", "summary": "Holiday", "start": {"date": "2027-01-02"}, "end": {"date": "2027-01-03"}},
    ]
    mail_sync.run_sync(session, mailbox.open_source)
    session.refresh(ana)
    assert session.exec(select(Meeting)).one().subject == "Interview"
    assert ana.stage_id == role(session, campaign, "meeting").id
    assert not any(r.url.path.endswith("/e2") for r in signed_in.requests), "other subjects are never fetched"
    signed_in.events = []
    mail_sync.run_sync(session, mailbox.open_source)
    assert session.exec(select(Meeting)).one().status == "gone"


def test_google_asks_to_slow_down_or_has_a_hiccup(signed_in):
    signed_in.answers = [429, 503]
    with mailbox.open_source() as source:
        assert list(source.sent_since(utcnow() - timedelta(days=1))) == []
    signed_in.answers = [500] * 4
    with mailbox.open_source() as source, pytest.raises(oauth.ServiceUnavailable):
        list(source.sent_since(utcnow() - timedelta(days=1)))


def test_expired_access_is_renewed_quietly(signed_in, session):
    signed_in.valid_access = "something else"  # Google no longer accepts the one Coldout has
    mail_sync.run_sync(session, mailbox.open_source)
    assert mail_sync.load_settings()["last_error"] is None and signed_in.issued == 2


def test_removed_access_asks_to_sign_in_again_on_every_page(signed_in, session, web):
    signed_in.revoked = True
    with pytest.raises(oauth.SignInNeeded):
        mail_sync.run_sync(session, mailbox.open_source)
    assert "sign in again" in web.get("/campaigns").text
    assert "Sign in again" in web.get("/settings").text
    signed_in.revoked = False
    mail_sync.run_sync(session, mailbox.open_source)
    assert "sign in again" not in web.get("/campaigns").text


def test_disconnect_forgets_the_sign_in(signed_in, web):
    web.post("/sync/disconnect")
    assert signed_in.revoked and not google_auth.account._token_file().exists()
    assert not mail_sync.load_settings()["enabled"]


# ---- Opening emails in Gmail ---------------------------------------------------------------------------

def test_follow_up_becomes_a_draft_in_the_same_conversation(signed_in, opened):
    signed_in.messages = [gmail_message("s1", utcnow() - timedelta(days=9), to="ana@coop.example",
                                        subject="Interview request", labels=("SENT",))]
    assert gmail.open_reply(signed_in.address, "<s1@mail>", "ana@coop.example", "Quick reminder", "Hello Ana,\n\né",
                            opened.append) is True
    draft = draft_email(signed_in.drafts[0])
    assert signed_in.drafts[0]["threadId"] == "t-s1" and opened[0].endswith("#all/t-s1")
    assert draft["To"] == "ana@coop.example" and draft["Subject"] == "Re: Interview request"
    assert draft["In-Reply-To"] == "<s1@mail>" and "é" in draft.get_payload(decode=True).decode()
    assert not any(r.url.path.endswith("/send") for r in signed_in.requests)


def test_follow_up_without_the_earlier_email_opens_a_new_one(signed_in, opened):
    assert gmail.open_reply(signed_in.address, "<gone@mail>", "a@b.example", "Hi & hello", "Text", opened.append) is False
    asked = parse_qs(urlparse(opened[0]).query)
    assert asked["to"] == ["a@b.example"] and asked["su"] == ["Hi & hello"] and asked["authuser"] == [signed_in.address]
    assert signed_in.drafts == []


def test_pages_say_gmail_when_working_from_gmail(signed_in, web, session, campaign):
    _, ana = add(session, campaign, "Ana", "ana@coop.example")
    session.add(Message(enrollment_id=ana.id, direction="out", status="draft", subject="Hi", body="Text"))
    session.commit()
    panel = web.get(f"/enrollments/{ana.id}/panel").text
    assert "Open in Gmail" in panel and "Outlook" not in panel
    assert 'data-gmail="sam@gmail.example"' in web.get("/campaigns").text
    review = web.get(f"/campaigns/{campaign.id}/review").text
    assert ">Send</button>" in review and "Outlook" not in review


# ---- Outlook: picking one of several addresses -----------------------------------------------------------

def test_choosing_between_outlook_addresses(web):
    web.app.state.outlook_factory = FakeOutlook(accounts=("Sam@Uni.example", "sam@work.example"))
    page = web.post("/sync/outlook").text
    assert "sam@uni.example" in page and "sam@work.example" in page
    assert not mail_sync.load_settings()["enabled"], "nothing is connected before you choose"
    assert "Look for your Outlook addresses first" in web.post("/sync/outlook/use", data={"address": "x@y.example"}).text
    web.post("/sync/outlook/use", data={"address": "sam@work.example"})
    assert mailbox.current()["address"] == "sam@work.example" and mail_sync.load_settings()["enabled"]


class _Item(list):
    def Sort(self, *a): pass


class _Store:
    def __init__(self, name):
        self.name = name
        self.asked = 0

    def GetDefaultFolder(self, kind):
        self.asked += 1
        items = _Item()
        items.Count = 1
        return type("F", (), {"EntryID": self.name, "Items": items})()


class _Account:
    def __init__(self, address):
        self.SmtpAddress, self.DeliveryStore, self._oleobj_ = address, _Store(address), f"ole:{address}"


class _Namespace:
    def __init__(self, *addresses):
        self.Accounts = [_Account(a) for a in addresses]
        self.Stores = [a.DeliveryStore for a in self.Accounts]


def _com_source(address, *addresses):
    source = OutlookComSource.__new__(OutlookComSource)
    source.address, source._ns = address, _Namespace(*addresses)
    return source


def test_only_the_chosen_outlook_mailbox_is_read():
    source = _com_source("b@x.example", "a@x.example", "B@x.example")
    list(source.sent_since(utcnow())), list(source.received_since(utcnow(), set()))
    assert [s.asked for s in source._ns.Stores] == [0, 2]
    everything = _com_source("", "a@x.example", "b@x.example")
    list(everything.sent_since(utcnow()))
    assert [s.asked for s in everything._ns.Stores] == [1, 1], "older setups keep reading every mailbox"
    with pytest.raises(OutlookUnavailable, match="isn't signed in"):
        list(_com_source("gone@x.example", "a@x.example").sent_since(utcnow()))


def test_outlook_emails_open_from_the_chosen_address():
    calls = []
    mail = type("Mail", (), {"_oleobj_": type("Ole", (), {"Invoke": lambda self, *a: calls.append(a)})()})()
    outlook._send_from(mail, _Namespace("a@x.example", "b@x.example"), "b@x.example")
    assert calls == [(64209, 0, 8, 0, "ole:b@x.example")]


# ---- Several addresses --------------------------------------------------------------------------------------

A, B = "a@x.example", "b@x.example"


def two(session, campaign):
    """a@x.example was there first, so the campaign keeps it. Then b@x.example is connected too."""
    mail_sync.use_account(session, "outlook", A)
    mail_sync.use_account(session, "google", B)
    session.refresh(campaign)


def test_a_second_address_joins_and_campaigns_keep_theirs(session, campaign):
    two(session, campaign)
    assert [(a["address"], a["default"]) for a in mailbox.connected()] == [(A, True), (B, False)]
    assert campaign.send_from == A
    new = camp_svc.create_campaign(session, {"name": "New", "send_from": B})
    assert (mailbox.for_campaign(campaign)["address"], mailbox.for_campaign(new)["address"]) == (A, B)


def test_disconnecting_one_leaves_the_others_and_never_changes_the_sender(session, campaign):
    two(session, campaign)
    mailbox.disconnect(session, A)
    assert [a["address"] for a in mailbox.connected()] == [B] and mailbox.current()["address"] == B
    session.refresh(campaign)
    assert not sending.can_send(campaign)
    with pytest.raises(sending.SendError, match="isn't connected any more"):
        sending.send_approved(session, campaign.id)


def test_each_address_keeps_its_own_place_and_meetings(session, campaign):
    _, ana = add(session, campaign, "Ana", "ana@coop.example")
    joined(session, ana)
    start = utcnow() + timedelta(days=2)
    first, second = FakeOutlook(), FakeOutlook()
    first.meetings_between = lambda *a: [CalendarMeeting("m1", start, start + timedelta(hours=1), "Interview", ["ana@coop.example"])]
    second.meetings_between = lambda *a: []
    two(session, campaign)
    mail_sync.run_sync(session, first, address=A)
    assert mail_sync.load_settings(A)["cursor"] and mail_sync.load_settings(B)["cursor"] is None
    mail_sync.run_sync(session, second, address=B)
    assert second.asked_since < utcnow() - timedelta(days=13)
    assert session.exec(select(Meeting)).one().status == "scheduled", "it isn't in the other calendar, and that's fine"
    first.meetings_between = lambda *a: []
    mail_sync.run_sync(session, first, address=A)
    assert session.exec(select(Meeting)).one().status == "gone"


def test_an_unclear_reply_belongs_to_the_campaign_of_that_address(session, campaign):
    two(session, campaign)
    other = camp_svc.create_campaign(session, {"name": "Partners"})
    other.send_from = B
    contact, first = add(session, campaign, "Ana", "ana@coop.example")
    second, _ = csvc.enroll(session, other.id, contact)
    joined(session, first, second)
    for e in (first, second):
        pipeline.move_enrollments(session, [e], role(session, session.get(Campaign, e.campaign_id), "contacted").id,
                                  now=utcnow() - timedelta(days=2))
    mail = ReceivedEmail("<r>", utcnow(), "Hi", "ana@coop.example", body="Yes")
    mail_sync.sync_emails(session, [mail], account=B)
    session.refresh(first), session.refresh(second)
    assert first.stage_id == role(session, campaign, "contacted").id and second.stage_id == role(session, other, "replied").id


def test_the_background_sync_reads_every_address(engine, session, campaign):
    two(session, campaign)
    boxes = {}

    def factory(address=None):
        boxes[address] = Watched()
        return boxes[address]()
    stop = mail_sync.start_background(engine, factory, check_every=60, first_check=0.01)
    try:
        assert _wait(lambda: set(boxes) == {A, B} and all(b.reads == 1 for b in boxes.values()) and not mail_sync.is_running())
    finally:
        stop.set()
    assert _wait(lambda: all(b.closed == 1 for b in boxes.values()))


def test_two_google_accounts_have_separate_sign_ins(web, google, signed_in):
    one, other = (google_auth.account.of(a) for a in ("sam@gmail.example", "second@gmail.example"))
    other._save_refresh_token("other-secret")
    assert one._refresh_token() == "refresh-secret" and other._refresh_token() == "other-secret"
    one.forget()
    assert other._refresh_token() == "other-secret"


def test_an_older_setup_picking_its_only_address_is_not_a_switch(session):
    mail_sync.save_settings({"enabled": True, "accounts": ["Sam@uni.example"], "cursor": utcnow().isoformat()})
    mail_sync.use_account(session, "outlook", "sam@uni.example")
    assert mail_sync.load_settings()["cursor"]


def test_a_sync_running_during_a_switch_is_dropped(session, campaign):
    add(session, campaign, "Ana", "ana@coop.example")
    mail_sync.use_account(session, "outlook", "old@x.example")

    class Switching(FakeOutlook):
        def sent_since(self, since):
            mail_sync.disconnect(session, "old@x.example")
            return [SentEmail("<x>", utcnow() + timedelta(minutes=1), "Hi", ["ana@coop.example"])]

    with pytest.raises(mail_sync.AccountChanged):
        mail_sync.run_sync(session, Switching())
    s = mail_sync.load_settings()
    assert s["cursor"] is None and s["last_error"] is None and session.exec(select(MailEvent)).all() == []


# ---- One bad email doesn't stop the sync --------------------------------------------------------------------

def test_a_failing_email_is_skipped_left_untouched_and_tried_again(session, campaign, monkeypatch, caplog):
    _, ana = add(session, campaign, "Ana", "ana@coop.example")
    _, bo = add(session, campaign, "Bo", "bo@coop.example")
    joined(session, ana, bo, days=9)
    bad_at = utcnow() - timedelta(days=6)
    box = FakeOutlook(emails=[SentEmail("<bad>", bad_at, "Private subject", ["ana@coop.example"]),
                              SentEmail("<good>", utcnow() - timedelta(hours=1), "Hello", ["bo@coop.example"])])
    real = mail_sync._record_message

    def breaks(session_, enrollment, direction, subject, *a, **kw):
        if subject == "Private subject":
            raise ValueError(f"boom: {subject}")
        return real(session_, enrollment, direction, subject, *a, **kw)
    monkeypatch.setattr(mail_sync, "_record_message", breaks)

    for _ in range(2):
        report = mail_sync.run_sync(session, box)
        assert report.failed == 1 and "couldn't be processed" in report.summary()
        session.refresh(ana), session.refresh(bo)
        assert bo.stage_id == role(session, campaign, "contacted").id, "later emails are still processed"
        # The move had already happened when it failed: it must be undone with the rest.
        assert ana.stage_id == role(session, campaign, "new").id and ana.last_contacted_at is None
    assert "ValueError" in caplog.text and "Private subject" not in caplog.text

    monkeypatch.setattr(mail_sync, "_record_message", real)
    report = mail_sync.run_sync(session, box)
    session.refresh(ana)
    assert (report.failed, report.moved) == (0, 1) and ana.stage_id == role(session, campaign, "contacted").id
    moves = session.exec(select(StageChange).where(StageChange.enrollment_id == ana.id, StageChange.source == "sync")).all()
    assert len(moves) == 1


def test_an_unexpected_error_is_recorded(session, monkeypatch):
    mail_sync.save_settings({"enabled": True})
    monkeypatch.setattr(mail_sync, "sync_emails", lambda *a, **kw: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        mail_sync.run_sync(session, FakeOutlook())
    assert mail_sync.load_settings()["last_error"]


# ---- Syncing by itself ---------------------------------------------------------------------------------------

def _wait(condition, seconds=10):
    deadline = time.time() + seconds
    while not condition() and time.time() < deadline:
        time.sleep(0.02)
    return condition()


class Watched(FakeOutlook):
    def __init__(self):
        super().__init__()
        self.reads = self.opened = self.closed = 0

    def __call__(self, address=None):
        self.opened += 1
        return self

    def close(self):
        self.closed += 1

    def sent_since(self, since):
        self.reads += 1
        return []


def test_coming_back_to_the_window_syncs_at_once(engine, monkeypatch):
    monkeypatch.setattr(mail_sync, "NUDGE_GAP", timedelta(0))
    mail_sync.save_settings({"enabled": True, "address": "a@x.example"})
    box = Watched()
    stop = mail_sync.start_background(engine, box, check_every=60, first_check=0.01)
    try:
        assert _wait(lambda: box.reads == 1 and mail_sync.load_settings()["last_sync"] and not mail_sync.is_running())
        time.sleep(0.2)
        assert box.reads == 1, "not again before it's due"
        mail_sync.nudge()
        assert _wait(lambda: box.reads == 2)
    finally:
        stop.set()
    assert _wait(lambda: box.closed == 1), "stopping doesn't wait for the pause to end"


def test_nudging_is_limited_and_does_nothing_when_disconnected(web):
    mail_sync._forced.clear()
    assert web.post("/sync/nudge").status_code == 204 and not mail_sync._forced.is_set()
    mail_sync.save_settings({"enabled": True, "last_sync": utcnow().isoformat()})
    web.post("/sync/nudge")
    assert not mail_sync._forced.is_set(), "synced a moment ago"
    mail_sync.save_settings({"last_sync": (utcnow() - timedelta(minutes=1)).isoformat()})
    web.post("/sync/nudge")
    assert mail_sync._forced.is_set()
    mail_sync._forced.clear()


def test_switching_reconnects_the_background_sync(engine, session):
    mail_sync.save_settings({"enabled": True, "address": "a@x.example"})
    boxes = []

    def factory(address=None):
        boxes.append(Watched())
        return boxes[-1]()
    stop = mail_sync.start_background(engine, factory, check_every=60, first_check=0.01)
    try:
        assert _wait(lambda: boxes and boxes[0].reads == 1 and not mail_sync.is_running())
        time.sleep(0.1)
        mail_sync.save_settings({"address": "b@x.example", "last_sync": None})
        mail_sync.nudge(force=True)
        assert _wait(lambda: len(boxes) == 2 and boxes[1].reads == 1)
        assert boxes[0].closed == 1
    finally:
        stop.set()


def test_open_pages_hear_about_new_emails(monkeypatch):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(presence.asyncio, "sleep", lambda s: real_sleep(0))

    async def listen():
        page = presence.hold()
        assert await anext(page) == ": open\n\n"
        mail_sync.announce("synced")
        first = await anext(page)
        await page.aclose()
        return first
    assert asyncio.run(listen()).startswith("event: synced\n")


# ---- "Send from" on a campaign's pages --------------------------------------------------------------------

def save(client, campaign, **data):
    return client.post(f"/campaigns/{campaign.id}/settings", data={"name": campaign.name, **data})


def test_send_from_is_always_on_the_campaign_pages(client, session, campaign):
    for page in ("/campaigns/new", f"/campaigns/{campaign.id}/settings"):
        html = client.get(page).text
        assert "No address is connected yet" in html and 'name="send_from"' not in html
    mail_sync.use_account(session, "outlook", A)
    for page in ("/campaigns/new", f"/campaigns/{campaign.id}/settings"):
        assert f'<option value="{A}" selected>' in client.get(page).text
    two(session, campaign)
    for page in ("/campaigns/new", f"/campaigns/{campaign.id}/settings"):
        assert f'<option value="{A}" selected>' in client.get(page).text


def test_choosing_the_address_of_a_campaign(client, session, campaign):
    two(session, campaign)
    client.post("/campaigns", data={"name": "From B", "send_from": B})
    new = session.exec(select(Campaign).where(Campaign.name == "From B")).one()
    assert mailbox.for_campaign(new)["address"] == B
    assert f'<option value="{B}" selected>' in client.get("/campaigns/new").text, "the next one starts with it"
    assert mailbox.for_campaign(campaign)["address"] == A
    save(client, campaign, send_from=B)
    session.refresh(campaign)
    assert campaign.send_from == B
    refused = save(client, campaign, send_from="someone@else.example")
    session.refresh(campaign)
    assert refused.status_code == 422 and "one of your connected addresses" in refused.text and campaign.send_from == B


def test_a_disconnected_sender_stays_until_you_choose_another(client, session, campaign):
    two(session, campaign)
    mailbox.disconnect(session, A)
    session.refresh(campaign)
    html = client.get(f"/campaigns/{campaign.id}/settings").text
    assert f'<option value="{A}" selected>{A} (not connected)' in html and "nothing is sent" in html
    save(client, campaign, send_from=A)
    session.refresh(campaign)
    assert campaign.send_from == A
    save(client, campaign, send_from=B)
    session.refresh(campaign)
    assert campaign.send_from == B and sending.can_send(campaign)
