"""Follow-up example (same 1-5 slider) and opening a follow-up as a reply to your last email in Outlook."""
import json
from datetime import timedelta

import pytest
from sqlmodel import select

from app.models import Message, utcnow
from app.services import drafting, pipeline
from app.services.outlook import find_sent, reply_in_outlook
from tests.test_drafting import add


def events(response) -> dict:
    return json.loads(response.headers.get("HX-Trigger", "{}"))


def brief_of(system) -> dict:
    return json.loads(system[1]["text"].split("Campaign brief:\n", 1)[1])


def follow_up_due(session, campaign, msg_id="<first-123@unisg.example>", email="ana@roastery.example"):
    """Someone you emailed (recorded by Outlook sync) who hasn't answered: a follow-up is due."""
    _, e = add(session, campaign, email=email)
    session.add(Message(enrollment_id=e.id, direction="out", status="sent", subject="Interview request",
                        body="Dear Ana, would you have 20 minutes?", sent_at=utcnow() - timedelta(days=6),
                        external_id=f"out:{msg_id}|e{e.id}"))
    pipeline.move_enrollments(session, [e], pipeline.role_stage(session, campaign.id, "follow_up").id)
    session.commit()
    return e


# ---- Follow-up example in the brief ---------------------------------------------------------------

@pytest.mark.parametrize("level,start", [(1, "Use the follow-up example as a fixed template"),
                                         (3, "Keep the follow-up example's structure"),
                                         (5, "Understand what the follow-up example")])
def test_follow_up_example_and_rule_in_the_cached_brief(session, campaign, level, start):
    campaign.example_emails = "Dear [first name], first email"
    campaign.follow_up_example = "Dear [first name], just checking in on my last email."
    campaign.example_fidelity = level
    session.add(campaign)
    e = follow_up_due(session, campaign)
    system, user, follow_up = drafting.build_prompt(session, e)
    brief = brief_of(system)
    assert follow_up and brief["follow_up_example"].startswith("Dear [first name], just checking")
    assert brief["follow_up_example_rule"].startswith(start)
    assert "follow-ups follow the follow_up_example_rule" in brief["example_emails_rule"]
    assert "follow_up_example_rule" in user  # the follow-up task points Claude to it


def test_no_follow_up_rule_without_a_follow_up_example(session, campaign):
    campaign.example_emails = "Dear [first name], first email"
    session.add(campaign)
    e = follow_up_due(session, campaign)
    brief = brief_of(drafting.build_prompt(session, e)[0])
    assert "follow_up_example_rule" not in brief and "For follow-ups and replies" in brief["example_emails_rule"]


def test_follow_up_example_saved_and_limited(client, session, campaign):
    form = {"name": campaign.name, "the_ask": "A call", "tone": "Warm", "language": "English",
            "follow_up_days": "5", "max_follow_ups": "2", "model": "claude-sonnet-5-5"}
    assert 'name="follow_up_example"' in client.get(f"/campaigns/{campaign.id}/settings").text
    client.post(f"/campaigns/{campaign.id}/settings", data={**form, "follow_up_example": "Hi [first name] again"})
    session.refresh(campaign)
    assert campaign.follow_up_example == "Hi [first name] again"
    r = client.post(f"/campaigns/{campaign.id}/settings", data={**form, "follow_up_example": "x" * 4001})
    assert r.status_code == 422 and "under 4,000 characters" in r.text


# ---- Which email to reply to ------------------------------------------------------------------------

def test_thread_original_is_your_latest_email_to_them(session, campaign):
    e = follow_up_due(session, campaign)
    assert drafting.thread_original_id(session, e) == "<first-123@unisg.example>"
    session.add(Message(enrollment_id=e.id, direction="out", status="sent", subject="Re: Interview request",
                        sent_at=utcnow() - timedelta(days=1), external_id=f"out:<second-456@x>|e{e.id}"))
    session.commit()
    assert drafting.thread_original_id(session, e) == "<second-456@x>"


# ---- Panel button and route ---------------------------------------------------------------------------

class FakeReply:
    def __init__(self, threaded=True, error=None):
        self.threaded, self.error, self.calls = threaded, error, []

    def __call__(self, original, to, subject, body):
        if self.error:
            raise self.error
        self.calls.append((original, to, subject, body))
        return self.threaded


@pytest.fixture
def reply_client(engine):
    from fastapi.testclient import TestClient
    from app.main import create_app
    from tests.conftest import FakeWriter
    fake = FakeReply()
    app = create_app(engine, migrate=False, draft_writer=FakeWriter(), compose=lambda *a: None, compose_reply=fake)
    with TestClient(app) as c:
        yield c, fake


def test_follow_up_draft_opens_as_reply_to_the_first_email(reply_client, session, campaign, monkeypatch):
    client, fake = reply_client
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-000000000000000000000")
    e = follow_up_due(session, campaign)
    r = client.post(f"/enrollments/{e.id}/draft")
    assert "Open as reply in Outlook" in r.text and "data-mail-app" not in r.text
    draft = session.exec(select(Message).where(Message.status == "draft")).one()
    r = client.post(f"/messages/{draft.id}/outlook-reply", data={"subject": "Re: Interview request", "body": "Edited"})
    assert fake.calls == [("<first-123@unisg.example>", "ana@roastery.example", "Re: Interview request", "Edited")]
    assert events(r)["toast"]["message"].startswith("Opened as a reply to your last email")
    session.expire_all()
    assert session.get(Message, draft.id).status == "approved"


def test_first_email_keeps_the_normal_button(reply_client, session, campaign, monkeypatch):
    client, _ = reply_client
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-000000000000000000000")
    _, e = add(session, campaign)
    r = client.post(f"/enrollments/{e.id}/draft")
    assert "data-mail-app" in r.text and "Open as reply" not in r.text


def test_original_not_found_says_so(reply_client, session, campaign, monkeypatch):
    client, fake = reply_client
    fake.threaded = False
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-000000000000000000000")
    e = follow_up_due(session, campaign)
    client.post(f"/enrollments/{e.id}/draft")
    draft = session.exec(select(Message).where(Message.status == "draft")).one()
    r = client.post(f"/messages/{draft.id}/outlook-reply")
    assert "opened as a new email" in events(r)["toast"]["message"]


def test_review_queue_opens_follow_ups_as_replies(reply_client, session, campaign, monkeypatch):
    client, fake = reply_client
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-000000000000000000000")
    e1 = follow_up_due(session, campaign)
    e2 = follow_up_due(session, campaign, msg_id="<other@x>", email="ben@x.example")
    client.post(f"/campaigns/{campaign.id}/bulk", data={"action": "draft", "ids": [str(e1.id), str(e2.id)]})
    page = client.get(f"/campaigns/{campaign.id}/review").text
    assert "Open as reply &amp; next" in page and "data-review-open" in page
    first = session.exec(select(Message).where(Message.status == "draft").order_by(Message.id)).first()
    r = client.post(f"/campaigns/{campaign.id}/review/{first.id}/outlook-reply")
    assert fake.calls[0][0] == "<first-123@unisg.example>" and "Draft 1 of 1" in r.text


# ---- The Outlook part, with a fake Outlook ------------------------------------------------------------------

class FakeRecipients:
    def __init__(self, names):
        self.names = list(names)

    @property
    def Count(self):
        return len(self.names)

    def Remove(self, index):
        del self.names[index - 1]


class FakeMail:
    def __init__(self, recipients=()):
        self.Recipients = FakeRecipients(recipients)
        self.To = ";".join(recipients)
        self.Subject = ""
        self.HTMLBody = '<html><body lang="FR-CH"><div>signature</div><div>quoted first email</div></body></html>'
        self.displayed = False

    def Display(self, modal):
        self.displayed = True


class FakeSentItem:
    def __init__(self):
        self.reply = FakeMail(recipients=["dany@unisg.example"])  # replying to yourself, as Outlook does

    def Reply(self):
        return self.reply


class FakeFound:
    def __init__(self, items):
        self.items = items

    @property
    def Count(self):
        return len(self.items)

    def Item(self, index):
        return self.items[index - 1]


class FakeOutlookApp:
    def __init__(self, sent_ids):
        self.sent = {mid: FakeSentItem() for mid in sent_ids}
        self.queries, self.created = [], []
        app = self

        class Items:
            def Restrict(self, query):
                app.queries.append(query)
                return FakeFound([item for mid, item in app.sent.items() if f"'{mid}'" in query])

        class Folder:
            pass

        Folder.Items = Items()

        class Store:
            def GetDefaultFolder(self, kind):
                if kind != 5:
                    raise Exception("sent items only")
                return Folder()

        self.namespace = type("NS", (), {"Stores": [Store()]})()

    def GetNamespace(self, name):
        return self.namespace

    def CreateItem(self, kind):
        mail = FakeMail()
        self.created.append(mail)
        return mail


def test_reply_goes_to_the_contact_only_with_text_above_the_thread():
    app = FakeOutlookApp(["<first-123@unisg.example>"])
    threaded = reply_in_outlook(app, "<first-123@unisg.example>", "ana@roastery.example", "Re: x", "Hello Ana")
    reply = app.sent["<first-123@unisg.example>"].reply
    assert threaded and reply.To == "ana@roastery.example" and reply.Recipients.Count == 0
    assert reply.displayed and reply.HTMLBody.index("<p>Hello Ana</p>") < reply.HTMLBody.index("quoted first email")
    assert "0x1035001F" in app.queries[0]  # looked up by Internet Message-ID, not by subject


def test_missing_original_falls_back_to_a_new_email():
    app = FakeOutlookApp([])
    threaded = reply_in_outlook(app, "<gone@x>", "ana@roastery.example", "Re: Interview request", "Hello")
    assert not threaded and app.created[0].Subject == "Re: Interview request"
    assert app.created[0].To == "ana@roastery.example" and app.created[0].displayed


def test_message_id_with_a_quote_is_escaped():
    app = FakeOutlookApp([])
    assert find_sent(app.GetNamespace("MAPI"), "<o'brien@x>") is None
    assert "'<o''brien@x>'" in app.queries[0]
