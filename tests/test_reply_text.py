"""Step 2: reading reply text from Coldout contacts only, the TypeSafe key, and the one-time catch-up."""
import json
from datetime import timedelta

import httpx2
import pytest
from sqlmodel import select

from app.models import MailEvent, Message, utcnow
from app.services import jev, mail_sync, pipeline
from app.services.outlook import OutlookComSource, ReceivedEmail, reply_text
from tests.test_mail_sync import FakeOutlook, add, role


# ---- Cutting off the quoted conversation ----------------------------------------------------------

@pytest.mark.parametrize("body,expected", [
    ("Hi Dany,\r\n\r\nYes, next week works.\r\n\r\nBest,\r\nAna\r\n\r\nFrom: Dany <d@x>\r\nSent: Monday\r\n"
     "To: Ana\r\nSubject: Interview\r\n\r\nDear Ana, ...", "Hi Dany,\n\nYes, next week works.\n\nBest,\nAna"),
    ("Bonjour,\n\nAvec plaisir.\n\nLe lun. 6 oct. 2026 à 10:00, Dany <d@x> a écrit :\n> Bonjour", "Bonjour,\n\nAvec plaisir."),
    ("Hallo,\nGerne.\n\n-----Ursprüngliche Nachricht-----\nVon: Dany", "Hallo,\nGerne."),
    ("Sure!\n\n________________________________\nDe : Dany\nEnvoyé : lundi", "Sure!"),
    ("On Mon, 6 Oct 2026 at 10:00, Dany <d@x> wrote:\n> old", ""),
    ("Thanks\n> quoted line\nMore of my text", "Thanks\nMore of my text"),
    ("Sì, volentieri.\n\nIl giorno lun 6 ott 2026, Dany ha scritto:\nCiao", "Sì, volentieri."),
    # A sentence that merely starts with "From:" is kept (no quoted header block follows).
    ("From: our side we can help.\nThanks", "From: our side we can help.\nThanks"),
    ("Line\n\n\n\n\nAfter gap", "Line\n\nAfter gap"),
])
def test_reply_text_keeps_only_their_new_text(body, expected):
    assert reply_text(body) == expected


def test_reply_text_is_capped():
    out = reply_text("word " * 5000)
    assert len(out) <= 5002 and out.endswith("…")


# ---- The Outlook reader never opens other people's emails ---------------------------------------

class _Forbidden:
    def __get__(self, obj, objtype=None):
        raise AssertionError("a non-contact email was opened")


class FakeItem:
    Class = 43
    MessageClass = "IPM.Note"
    SenderEmailType = "SMTP"

    def __init__(self, sender, subject, body, when, msg_id):
        self.SenderEmailAddress, self._subject, self._body, self.ReceivedTime = sender, subject, body, when
        self.EntryID = msg_id
        self.body_reads = 0

    @property
    def Subject(self):
        return self._subject

    @property
    def Body(self):
        self.body_reads += 1
        return self._body

    class PropertyAccessor:
        @staticmethod
        def GetProperty(prop):
            raise Exception("not available in the fake")


class StrangerItem(FakeItem):
    """An email from someone who isn't a contact: touching its subject, text or headers fails the test."""
    Subject = _Forbidden()
    Body = _Forbidden()
    PropertyAccessor = _Forbidden()
    MessageClass = _Forbidden()


class FakeItems(list):
    def Sort(self, *_):
        self.sort(key=lambda i: i.ReceivedTime, reverse=True)


class FakeFolder:
    EntryID = "inbox"

    def __init__(self, items):
        self.Items = FakeItems(items)


class FakeStore:
    def __init__(self, items):
        self._folder = FakeFolder(items)

    def GetDefaultFolder(self, kind):
        if kind != 6:
            raise Exception("only the inbox in this fake")
        return self._folder


def reader(items):
    source = object.__new__(OutlookComSource)  # skip COM start-up
    source._ns = type("NS", (), {"Stores": [FakeStore(items)]})()
    return source


def local(minutes_ago):
    from datetime import datetime
    return datetime.now() - timedelta(minutes=minutes_ago)


def test_reader_opens_only_contacts_emails_and_cuts_quotes():
    contact = FakeItem("ana@coop.example", "Re: Interview", "Happy to!\n\nFrom: Dany\nSent: Mon\nTo: Ana", local(5), "m1")
    stranger = StrangerItem("boss@uni.example", "", "", local(3), "m2")
    got = list(reader([contact, stranger]).received_since(utcnow() - timedelta(days=1),
                                                          known_senders={"ana@coop.example"}, read_text=True))
    by_sender = {e.sender: e for e in got}
    assert by_sender["ana@coop.example"].body == "Happy to!" and by_sender["ana@coop.example"].subject == "Re: Interview"
    assert by_sender["boss@uni.example"].subject == "" and by_sender["boss@uni.example"].body is None
    assert contact.body_reads == 1


def test_reader_does_not_read_text_when_switched_off_or_auto_reply():
    contact = FakeItem("ana@coop.example", "Re: Interview", "Yes", local(5), "m1")
    ooo = FakeItem("ana@coop.example", "Automatic reply: Interview", "Out until Monday", local(4), "m2")
    src = reader([contact, ooo])
    off = list(src.received_since(utcnow() - timedelta(days=1), known_senders={"ana@coop.example"}, read_text=False))
    assert all(e.body is None for e in off) and contact.body_reads == 0
    on = list(src.received_since(utcnow() - timedelta(days=1), known_senders={"ana@coop.example"}, read_text=True))
    assert {e.subject: e.body for e in on} == {"Re: Interview": "Yes", "Automatic reply: Interview": None}
    assert ooo.body_reads == 0


# ---- Sync stores the text, and catches up once on older replies ---------------------------------

def reply(email, body, minutes_after=1, msg_id="<r1@x>"):
    return ReceivedEmail(external_id=msg_id, received_at=utcnow() + timedelta(minutes=minutes_after),
                         subject="Re: Interview", sender=email, body=body)


def test_reply_text_is_stored_and_shown_in_the_panel(client, session, campaign):
    _, e = add(session, campaign, "Ana", "ana@coop.example")
    pipeline.move_enrollments(session, [e], role(session, campaign, "contacted").id)
    session.commit()
    mail_sync.sync_emails(session, [reply("ana@coop.example", "Happy to talk on Tuesday.")])
    event = session.exec(select(MailEvent)).one()
    message = session.exec(select(Message).where(Message.direction == "in")).one()
    assert event.body == message.body == "Happy to talk on Tuesday."
    html = client.get(f"/enrollments/{e.id}/panel").text
    assert "Happy to talk on Tuesday." in html


def test_run_sync_passes_only_contacts_and_the_text_setting(session, campaign):
    add(session, campaign, "Ana", "ana@coop.example")
    mail_sync.save_settings({"enabled": True})
    fake = FakeOutlook()
    mail_sync.run_sync(session, fake)
    assert fake.known_senders == {"ana@coop.example"} and fake.read_text is True
    mail_sync.save_settings({"read_reply_text": False})
    mail_sync.run_sync(session, fake)
    assert fake.read_text is False


def test_older_reply_gets_its_text_on_the_first_sync_after_the_update(session, campaign):
    _, e = add(session, campaign, "Ana", "ana@coop.example")
    pipeline.move_enrollments(session, [e], role(session, campaign, "contacted").id)
    session.commit()
    old = reply("ana@coop.example", None, minutes_after=1)
    mail_sync.sync_emails(session, [old])  # recorded before Coldout read reply text
    now = utcnow() + timedelta(days=3)
    mail_sync.save_settings({"enabled": True, "cursor_in": (now - timedelta(hours=1)).isoformat(),
                             "text_backfill_done": False, "lookback_days": 14})
    fake = FakeOutlook(received=[reply("ana@coop.example", "Yes, gladly.", minutes_after=1)])
    mail_sync.run_sync(session, fake, now=now)
    assert fake.asked_since_in == now - timedelta(days=14)  # looked back once, beyond the usual cursor
    assert session.exec(select(MailEvent)).one().body == "Yes, gladly."
    assert session.exec(select(Message).where(Message.direction == "in")).one().body == "Yes, gladly."
    assert mail_sync.load_settings()["text_backfill_done"] is True
    session.refresh(e)
    assert e.stage_id == role(session, campaign, "replied").id  # applied once, not twice


def test_ambiguous_reply_keeps_its_text_until_you_decide(session, campaign):
    from app.services import campaigns as camp_svc
    from app.services import contacts as csvc
    other = camp_svc.create_campaign(session, {"name": "Partnerships"})
    contact, e1 = add(session, campaign, "Ana", "ana@coop.example")
    e2, _ = csvc.enroll(session, other.id, contact)
    session.commit()
    mail_sync.sync_emails(session, [reply("ana@coop.example", "Count me in.")])
    event = session.exec(select(MailEvent)).one()
    assert event.status == "needs_review" and event.body == "Count me in."
    mail_sync.resolve_review(session, event, e2.id)
    assert session.exec(select(Message).where(Message.enrollment_id == e2.id)).one().body == "Count me in."


def test_sync_page_explains_and_saves_the_text_setting(client):
    mail_sync.save_settings({"enabled": True})
    html = client.get("/sync").text
    assert 'name="read_reply_text" checked' in html and "from people in Coldout" in html
    assert "never stored" not in html and "never opened" in html  # the explanation matches what happens
    client.post("/sync/settings", data={"auto": "on", "lookback_days": "14"})
    assert mail_sync.load_settings()["read_reply_text"] is False


# ---- TypeSafe key ---------------------------------------------------------------------------------

def test_typesafe_key_is_saved_to_env_and_masked(client, tmp_path):
    r = client.post("/settings/typesafe-key", data={"api_key": "short"}, follow_redirects=False)
    assert r.status_code == 303 and not (tmp_path / ".env").exists()
    key = "ts_live_ABCDEFGHIJKLMNOPQRSTUVWX1234"
    client.post("/settings/typesafe-key", data={"api_key": f" {key} "})
    assert (tmp_path / ".env").read_text(encoding="utf-8") == f"TYPESAFE_API_KEY={key}\n"
    html = client.get("/settings").text
    assert "ts_live…1234" in html and key not in html and "console.typesafe.ai/keys" in html


def _transport(status, body):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx2.Response(status, json=body)
    return httpx2.MockTransport(handler), calls


def test_key_check_uses_the_free_models_list(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "x" * 30)
    transport, calls = _transport(200, {"models": []})
    jev.check_key(transport=transport)
    assert calls == ["https://api.typesafe.ai/v1/models"]


@pytest.mark.parametrize("status,expected", [(401, "rejected"), (500, "had a problem")])
def test_key_check_errors_are_friendly(monkeypatch, status, expected):
    monkeypatch.setenv("TYPESAFE_API_KEY", "x" * 30)
    transport, _ = _transport(status, {"error": {"message": "nope"}})
    with pytest.raises(jev.JevError, match=expected):
        jev.check_key(transport=transport)


def test_key_check_without_key():
    with pytest.raises(jev.JevError, match="Add a key first"):
        jev.check_key()
