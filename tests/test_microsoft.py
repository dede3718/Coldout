"""Working from an address signed in with Microsoft: sign-in, reading, calendar, sending. No network."""
import base64
import email
import email.policy

import re
from datetime import timedelta
from urllib.parse import parse_qs, unquote, urlparse

import httpx
import pytest
from sqlmodel import select

from app.models import Campaign, MailEvent, Meeting, utcnow
from app.services import google_auth, mail_sync, mailbox, microsoft_auth, oauth, sending
from app.services.outlook import MaybeSent, RefusedEmail
from tests.test_email_account import google, joined, opened, signed_in, web  # noqa: F401 - fixtures
from tests.test_mail_sync import add, role

ME = "sam@outlook.example"


def stamp(at):
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def person(address):
    return {"emailAddress": {"name": "", "address": address}}


class FakeMicrosoft:
    def __init__(self):
        self.messages, self.events, self.sent, self.requests = [], [], [], []
        self.scope, self.refresh, self.access, self.fail = "openid https://graph.microsoft.com/Mail.Read " \
            "https://graph.microsoft.com/Mail.Send Calendars.ReadBasic", "refresh-0", "", None

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self.handle))

    def add(self, id, folder, at, sender=ME, to=(), subject="", text="", **more):
        self.messages.append({"id": id, "internetMessageId": f"<{id}@mail>", "parentFolderId": folder, "from": person(sender),
                              "toRecipients": [person(a) for a in to], "ccRecipients": [], "subject": subject, "isDraft": False,
                              "sentDateTime": stamp(at), "receivedDateTime": stamp(at), "body": {"content": text}, **more})

    def handle(self, request):
        self.requests.append(request)
        path, params = request.url.path.removeprefix("/v1.0/me"), request.url.params
        if str(request.url) == microsoft_auth.account.token_url:
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            assert "client_secret" not in form
            if form["grant_type"] == "refresh_token" and form["refresh_token"] != self.refresh:
                return httpx.Response(400, json={})
            n = int(self.refresh[-1]) + 1  # like Microsoft: a new refresh token every time
            self.refresh, self.access = f"refresh-{n}", f"access-{n}"
            return httpx.Response(200, json={"access_token": self.access, "refresh_token": self.refresh,
                                             "expires_in": 3600, "scope": self.scope})
        if request.headers["authorization"] != f"Bearer {self.access}":
            return httpx.Response(401, json={})
        if path == "":
            return httpx.Response(200, json={"mail": None, "userPrincipalName": ME.upper()})
        if path == "/sendMail":
            self.sent.append(request.content)
            return httpx.Response(self.fail or 202)
        if path in ("/mailFolders/junkemail", "/mailFolders/deleteditems", "/mailFolders/sentitems"):
            return httpx.Response(200, json={"id": path.rsplit("/", 1)[1]})
        if path == "/calendarView":
            assert request.headers["prefer"] == 'outlook.timezone="UTC"'
            return self._list(self.events, params)
        if path.startswith("/events/"):
            return httpx.Response(200, json={"subject": next(e for e in self.events if e["id"] == path[8:])["subject"]})
        if path.startswith("/messages/"):
            return httpx.Response(200, json=next(m for m in self.messages if m["id"] == path[10:]))
        found = self.messages
        if path == "/mailFolders/sentitems/messages":
            found = [m for m in found if m["parentFolderId"] == "sentitems"]
        if wanted := re.search(r"internetMessageId eq '(.+)'", params["$filter"]):
            found = [m for m in found if m["internetMessageId"] == wanted[1]]
        return self._list(found, params)

    def _list(self, items, params):
        start = int(params.get("skip", 0))  # two per page, to exercise paging
        shown = [{k: v for k, v in i.items() if k in params["$select"].split(",")} for i in items[start:start + 2]]
        page = {"value": shown}
        if start + 2 < len(items):
            page["@odata.nextLink"] = str(httpx.URL("https://graph.microsoft.com/v1.0/me" + self.requests[-1].url.path
                                                    .removeprefix("/v1.0/me"), params={**params, "skip": start + 2}))
        return httpx.Response(200, json=page)


@pytest.fixture
def microsoft(monkeypatch):
    fake = FakeMicrosoft()
    monkeypatch.setattr(microsoft_auth.account, "http", fake.client)
    monkeypatch.setattr(microsoft_auth.account, "_access", {"token": None, "until": 0.0})
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "coldout-id")
    return fake


@pytest.fixture
def connected(microsoft, session):
    asked = parse_qs(urlparse(microsoft_auth.account.start(8420, "/sync/microsoft/done")).query)
    microsoft_auth.account.finish(asked["state"][0], "code")
    mailbox.use(session, "microsoft", ME)
    return microsoft


def test_sign_in_from_the_page_next_to_google(web, signed_in, microsoft, opened):  # noqa: F811
    page = web.get("/settings").text
    assert "Sign in with Google" in page and "Sign in with Microsoft" in page and "look back" not in page
    web.post("/sync/sign-in/microsoft")
    asked = {k: v[0] for k, v in parse_qs(urlparse(opened[0]).query).items()}
    assert asked["redirect_uri"].startswith("http://localhost:") and asked["redirect_uri"].endswith("/sync/microsoft/done")
    assert "ReadWrite" not in asked["scope"]
    r = web.get("/sync/microsoft/done", params={"state": asked["state"], "code": "one-time"})
    assert r.status_code == 200 and ME in r.text
    assert [(a["address"], a["app"]) for a in mailbox.connected()] == [("sam@gmail.example", "Gmail"), (ME, "Outlook")]
    assert mail_sync.load_settings(ME)["read_calendar"] is True and not signed_in.revoked
    page = web.get("/settings").text
    assert "sam@gmail.example" in page and ME in page and "Use for new campaigns" in page
    web.post("/sync/default", data={"address": ME})
    assert mailbox.current()["address"] == ME
    web.post("/sync/disconnect", data={"address": ME})
    assert not microsoft_auth.account.of(ME)._token_file().exists() and mailbox.current()["address"] == "sam@gmail.example"
    web.post("/sync/disconnect")
    assert signed_in.revoked and mailbox.connected() == []


def test_blocked_by_the_organisation_points_to_classic_outlook(web, microsoft, opened):  # noqa: F811
    web.post("/sync/sign-in/microsoft")
    state = parse_qs(urlparse(opened[0]).query)["state"][0]
    r = web.get("/sync/microsoft/done", params={"state": state, "error": "access_denied"})
    assert r.status_code == 400 and "classic Outlook app" in r.text and not mail_sync.load_settings()["enabled"]


def test_unknown_sign_in(web):  # noqa: F811
    assert web.post("/sync/sign-in/yahoo").status_code == 404


def test_the_new_refresh_token_is_kept(connected):
    for _ in range(2):
        microsoft_auth.account.of(ME)._access["until"] = 0.0
        with mailbox.open_source() as source:
            assert list(source.sent_since(utcnow())) == []
    assert microsoft_auth.account.of(ME)._refresh_token() == connected.refresh == "refresh-3"
    connected.refresh = "refresh-9"  # access removed
    microsoft_auth.account.of(ME)._access["until"] = 0.0
    with mailbox.open_source() as source, pytest.raises(oauth.SignInNeeded):
        list(source.sent_since(utcnow()))


def test_sync_moves_contacts_and_reads_only_their_emails(connected, session, campaign):
    _, ana = add(session, campaign, "Ana", "ana@coop.example")
    _, bo = add(session, campaign, "Bo", "bo@coop.example")
    _, cleo = add(session, campaign, "Cleo", "cleo@coop.example")
    joined(session, ana, bo, cleo)
    now = utcnow()
    for name in ("Ana", "bo", "cleo"):
        connected.add(f"s-{name}", "sentitems", now - timedelta(days=2), to=[f"{name}@coop.example"], subject="Interview")
    connected.add("r1", "inbox", now - timedelta(days=1), "ANA@coop.example", subject="Re: Interview",
                  text="Yes, gladly.\r\n\r\nFrom: Sam <x>\r\nSent: Monday\r\nTo: Ana\r\n\r\nDear Ana")
    connected.add("r2", "junkemail", now - timedelta(days=1), "bo@coop.example", subject="Re: Interview", text="Win a prize")
    connected.add("r3", "inbox", now - timedelta(days=1), "mum@home.example", subject="Private", text="secret")
    connected.add("r4", "inbox", now - timedelta(days=1), "cleo@coop.example", subject="Away", text="Back Monday",
                  internetMessageHeaders=[{"name": "Auto-Submitted", "value": "auto-replied"}])
    report = mail_sync.run_sync(session, mailbox.open_source)
    for e in (ana, bo, cleo):
        session.refresh(e)
    assert ana.stage_id == role(session, campaign, "replied").id
    assert bo.stage_id == cleo.stage_id == role(session, campaign, "contacted").id
    assert (report.moved, report.replies, report.auto_replies, report.failed) == (3, 1, 1, 0)
    reply = session.exec(select(MailEvent).where(MailEvent.direction == "in", MailEvent.body.is_not(None))).one()
    assert reply.body == "Yes, gladly." and reply.external_id.startswith("in:<r1@mail>|")
    assert not any(r.url.path.endswith(("/r2", "/r3")) for r in connected.requests), "other emails are never fetched"


def test_calendar(connected, session, campaign):
    _, ana = add(session, campaign, "Ana", "ana@coop.example")
    joined(session, ana)
    start = (utcnow() + timedelta(days=3)).replace(microsecond=0)
    times = {"start": {"dateTime": start.strftime("%Y-%m-%dT%H:%M:%S.0000000"), "timeZone": "UTC"},
             "end": {"dateTime": (start + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.0000000"), "timeZone": "UTC"}}
    connected.events = [
        {"id": "e1", "iCalUId": "u1", "type": "singleInstance", "subject": "Interview", "organizer": person(ME),
         "attendees": [person("Ana@coop.example")], **times},
        {"id": "e2", "iCalUId": "u2", "type": "singleInstance", "subject": "Dentist", "organizer": person(ME), **times},
        {"id": "e3", "iCalUId": "u3", "type": "occurrence", "subject": "Weekly", "attendees": [person("ana@coop.example")], **times}]
    mail_sync.run_sync(session, mailbox.open_source)
    session.refresh(ana)
    meeting = session.exec(select(Meeting)).one()
    assert meeting.subject == "Interview" and meeting.start_at.replace(tzinfo=None) == start.replace(tzinfo=None)
    assert ana.stage_id == role(session, campaign, "meeting").id
    assert not any(r.url.path.endswith("/e2") for r in connected.requests)


def test_sends_to_one_person_in_the_conversation(connected):
    connected.add("s1", "sentitems", utcnow(), to=["ana@coop.example"], subject="Interview")
    mailbox.send(sending.Email("ana@coop.example", "x", "Bonjour é\n\nSam", "<s1@mail>", False))
    message = email.message_from_bytes(base64.b64decode(connected.sent[0]), policy=email.policy.default)
    assert message["To"] == "ana@coop.example" and message["Subject"] == "Re: Interview" and message["Cc"] is None
    assert message["In-Reply-To"] == "<s1@mail>" and "é" in message.get_content()
    with pytest.raises(RefusedEmail):
        mailbox.send(sending.Email("ana@coop.example", "x", "Text", "<unknown@mail>", True))
    connected.fail = 503
    with pytest.raises(MaybeSent):
        mailbox.send(sending.Email("ana@coop.example", "Hi", "Text"))
    assert len(connected.sent) == 2, "never repeated when it may have left"


def test_opening_an_email_by_hand(connected):
    links = []
    mailbox.compose("ana@coop.example", "Hi & hello", "One\nTwo", open_link=links.append)
    assert links[0].startswith("mailto:ana@coop.example?") and "Hi & hello" in unquote(links[0])
    assert not mailbox.can_open_replies(Campaign(name="Any"))
