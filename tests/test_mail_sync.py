"""Outlook Sent Items sync — rules tested with a fake Outlook (no COM needed)."""
import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from app.main import create_app
from app.models import Contact, Enrollment, Message, MailEvent, StageChange, utcnow
from app.services import campaigns as camp_svc
from app.services import contacts as csvc
from app.services import mail_sync, pipeline, settings_store
from app.services.contacts import ContactForm
from app.services.outlook import OutlookUnavailable, ReceivedEmail, SentEmail, _local_to_utc, is_auto_reply


class FakeOutlook:
    """Stands in for classic Outlook: a list of sent emails."""

    def __init__(self, emails=(), accounts=("dany@unil.example",), fail=False, received=()):
        self.emails, self._accounts, self.fail = list(emails), list(accounts), fail
        self.received = list(received)
        self.asked_since = self.asked_since_in = None

    def __call__(self):  # used as the source factory
        if self.fail:
            raise OutlookUnavailable("Couldn't open classic Outlook.")
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def accounts(self):
        return self._accounts

    def sent_since(self, since):
        self.asked_since = since
        return [e for e in self.emails if e.sent_at >= since]

    def received_since(self, since, known_senders=None, read_text=False):
        self.asked_since_in, self.known_senders, self.read_text = since, known_senders, read_text
        return [e for e in self.received if e.received_at >= since]


def add(session, campaign, name, email):
    clean = ContactForm.from_mapping({"first_name": name, "email": email}).validate()
    contact = csvc.apply_to_contact(session, Contact(), clean, "overwrite")
    enrollment, _ = csvc.enroll(session, campaign.id, contact)
    session.commit()
    return contact, enrollment


def role(session, campaign, r):
    return pipeline.role_stage(session, campaign.id, r)


def mail(to, hours_ago=1, subject="Interview request", mid=None, cc=()):
    sent = utcnow() - timedelta(hours=hours_ago)
    return SentEmail(external_id=mid or f"<{to}-{hours_ago}@mail>", sent_at=sent, subject=subject,
                     recipients=[to.lower(), *cc])


# ---- Rules -----------------------------------------------------------------------------------

def test_email_to_waiting_contact_moves_them_to_contacted_dated_when_sent(session, campaign):
    _, e = add(session, campaign, "Ana", "ana@coop.example")
    email = mail("ANA@coop.example")
    email.sent_at = e.created_at + timedelta(hours=2)  # sent after joining the campaign
    report = mail_sync.sync_emails(session, [email])
    session.refresh(e)
    assert report.moved == 1 and e.stage_id == role(session, campaign, "contacted").id
    assert e.last_contacted_at == email.sent_at
    change = session.exec(select(StageChange).order_by(StageChange.id.desc())).first()
    assert change.source == "sync"
    assert pipeline.history(session, e)[0]["by"] == "by Outlook sync"
    assert session.exec(select(Message)).one().subject == "Interview request"


def after_join(e, hours):
    return e.created_at + timedelta(hours=hours)


def test_follow_up_due_goes_back_to_contacted_and_counts(session, campaign):
    _, e = add(session, campaign, "Ana", "ana@coop.example")
    pipeline.move_enrollments(session, [e], role(session, campaign, "contacted").id, now=after_join(e, 1))
    pipeline.move_enrollments(session, [e], role(session, campaign, "follow_up").id, now=after_join(e, 2))
    m = mail("ana@coop.example"); m.sent_at = after_join(e, 3)
    report = mail_sync.sync_emails(session, [m])
    session.refresh(e)
    assert report.follow_ups == 1 and e.follow_up_count == 1
    assert e.stage_id == role(session, campaign, "contacted").id


def test_second_email_while_contacted_counts_a_follow_up_only_after_24h(session, campaign):
    _, e = add(session, campaign, "Ana", "ana@coop.example")
    m1 = mail("ana@coop.example", mid="<1>"); m1.sent_at = after_join(e, 1)
    m2 = mail("ana@coop.example", mid="<2>"); m2.sent_at = after_join(e, 3)     # same day
    m3 = mail("ana@coop.example", mid="<3>"); m3.sent_at = after_join(e, 30)    # next day
    mail_sync.sync_emails(session, [m1, m2, m3])
    session.refresh(e)
    assert e.follow_up_count == 1 and e.last_contacted_at == m3.sent_at


def test_answering_someone_who_replied_moves_them_to_waiting_on_them(session, campaign):
    _, e = add(session, campaign, "Ana", "ana@coop.example")
    pipeline.move_enrollments(session, [e], role(session, campaign, "replied").id)
    m = mail("ana@coop.example"); m.sent_at = utcnow()
    report = mail_sync.sync_emails(session, [m])
    session.refresh(e)
    assert e.stage_id == role(session, campaign, "their_turn").id and report.answered == 1
    assert "moved to Waiting on them" in session.exec(select(MailEvent)).one().action
    assert "1 answer to replies sent" in report.summary()


def test_answer_is_only_recorded_when_campaign_has_no_waiting_stage(session):
    custom = camp_svc.create_campaign(session, {"name": "Custom one"}, "custom")
    _, e = add(session, custom, "Ana", "ana@coop.example")
    replied = role(session, custom, "replied")
    pipeline.move_enrollments(session, [e], replied.id)
    m = mail("ana@coop.example"); m.sent_at = utcnow()
    report = mail_sync.sync_emails(session, [m])
    session.refresh(e)
    assert e.stage_id == replied.id and report.recorded == 1
    assert "already in “Replied”" in session.exec(select(MailEvent)).one().action


def test_reply_from_someone_waiting_on_them_moves_back_to_replied(session, campaign):
    _, e = add(session, campaign, "Ana", "ana@coop.example")
    pipeline.move_enrollments(session, [e], role(session, campaign, "their_turn").id)
    reply = ReceivedEmail(external_id="<r2@x>", received_at=utcnow(), subject="Re: questions", sender="ana@coop.example")
    report = mail_sync.sync_emails(session, [reply])
    session.refresh(e)
    assert e.stage_id == role(session, campaign, "replied").id and report.replies == 1


def test_reply_while_scheduling_is_only_recorded(session, campaign):
    _, e = add(session, campaign, "Ana", "ana@coop.example")
    agreed = role(session, campaign, "agreed")
    pipeline.move_enrollments(session, [e], agreed.id)
    reply = ReceivedEmail(external_id="<r3@x>", received_at=utcnow(), subject="Re: slot", sender="ana@coop.example")
    report = mail_sync.sync_emails(session, [reply])
    session.refresh(e)
    assert e.stage_id == agreed.id and report.recorded == 1


def test_contact_waiting_in_two_campaigns_needs_a_decision(session, campaign):
    other = camp_svc.create_campaign(session, {"name": "Partnerships"})
    contact, e1 = add(session, campaign, "Ana", "ana@coop.example")
    e2, _ = csvc.enroll(session, other.id, contact)
    session.commit()
    m = mail("ana@coop.example"); m.sent_at = utcnow()
    report = mail_sync.sync_emails(session, [m])
    row = session.exec(select(MailEvent)).one()
    assert report.needs_review == 1 and row.status == "needs_review" and set(row.candidates) == {e1.id, e2.id}
    session.refresh(e1)
    session.refresh(e2)
    assert e1.stage_id == role(session, campaign, "new").id  # nothing moved before the decision
    assert e2.stage_id == role(session, other, "new").id
    mail_sync.resolve_review(session, row, e2.id)
    session.refresh(e2)
    session.refresh(e1)
    assert e2.stage_id == role(session, other, "contacted").id
    assert e1.stage_id == role(session, campaign, "new").id
    assert row.status == "resolved"


def test_review_can_be_marked_unrelated(session, campaign):
    other = camp_svc.create_campaign(session, {"name": "Partnerships"})
    contact, e1 = add(session, campaign, "Ana", "ana@coop.example")
    csvc.enroll(session, other.id, contact)
    session.commit()
    m = mail("ana@coop.example"); m.sent_at = utcnow()
    mail_sync.sync_emails(session, [m])
    row = session.exec(select(MailEvent)).one()
    mail_sync.resolve_review(session, row, None)
    session.refresh(e1)
    assert row.status == "ignored" and e1.stage_id == role(session, campaign, "new").id


def test_emails_before_joining_and_to_strangers_are_ignored(session, campaign):
    _, e = add(session, campaign, "Ana", "ana@coop.example")
    old = mail("ana@coop.example"); old.sent_at = e.created_at - timedelta(days=3)
    stranger = mail("nobody@else.example"); stranger.sent_at = utcnow()
    report = mail_sync.sync_emails(session, [old, stranger])
    session.refresh(e)
    assert e.stage_id == role(session, campaign, "new").id and report.skipped_old == 1
    rows = session.exec(select(MailEvent)).all()
    assert len(rows) == 1 and "before they joined" in rows[0].action  # nothing stored for the stranger


def test_cc_counts_and_one_email_to_two_contacts(session, campaign):
    _, a = add(session, campaign, "Ana", "ana@coop.example")
    _, b = add(session, campaign, "Bo", "bo@coop.example")
    m = mail("ana@coop.example", cc=("bo@coop.example",)); m.sent_at = utcnow()
    report = mail_sync.sync_emails(session, [m])
    assert report.moved == 2


def test_resync_is_idempotent(session, campaign):
    _, e = add(session, campaign, "Ana", "ana@coop.example")
    m1 = mail("ana@coop.example", mid="<1>"); m1.sent_at = after_join(e, 1)
    mail_sync.sync_emails(session, [m1])
    m2 = mail("ana@coop.example", mid="<2>"); m2.sent_at = after_join(e, 30)
    mail_sync.sync_emails(session, [m1, m2])
    mail_sync.sync_emails(session, [m1, m2])
    session.refresh(e)
    assert e.follow_up_count == 1
    assert len(session.exec(select(MailEvent)).all()) == 2
    assert len(session.exec(select(Message)).all()) == 2


def test_archived_contacts_and_campaigns_are_ignored(session, campaign):
    contact, e = add(session, campaign, "Ana", "ana@coop.example")
    contact.archived_at = utcnow()
    session.add(contact)
    session.commit()
    m = mail("ana@coop.example"); m.sent_at = utcnow()
    mail_sync.sync_emails(session, [m])
    session.refresh(e)
    assert e.stage_id == role(session, campaign, "new").id and session.exec(select(MailEvent)).all() == []


# ---- run_sync: cursor, settings, errors -------------------------------------------------------

def test_run_sync_uses_lookback_then_cursor_with_overlap(session, campaign):
    _, e = add(session, campaign, "Ana", "ana@coop.example")
    m = mail("ana@coop.example"); m.sent_at = after_join(e, 1)
    fake = FakeOutlook([m])
    now = after_join(e, 2)
    mail_sync.save_settings({"enabled": True, "lookback_days": 14})
    mail_sync.run_sync(session, fake, now=now)
    assert fake.asked_since == now - timedelta(days=14)
    settings = mail_sync.load_settings()
    assert settings["cursor"] == m.sent_at.isoformat() and settings["accounts"] == ["dany@unil.example"]
    assert "1 moved to Contacted" in settings["last_report"]
    mail_sync.run_sync(session, fake, now=now)
    assert fake.asked_since == m.sent_at - mail_sync.OVERLAP


def test_run_sync_records_errors(session):
    mail_sync.save_settings({"enabled": True})
    with pytest.raises(OutlookUnavailable):
        mail_sync.run_sync(session, FakeOutlook(fail=True))
    assert "classic Outlook" in mail_sync.load_settings()["last_error"]


def test_settings_file_is_written_atomically_and_keeps_other_keys():
    settings_store.PATH.write_text(json.dumps({"other": 1}), encoding="utf-8")
    mail_sync.save_settings({"enabled": True})
    data = json.loads(settings_store.PATH.read_text(encoding="utf-8"))
    assert data["other"] == 1 and data["outlook_sync"]["enabled"] is True


def test_local_time_conversion():
    from datetime import datetime, timezone
    local = datetime(2026, 10, 7, 14, 30)  # what Outlook reports: local wall-clock time
    assert _local_to_utc(local) == local.astimezone().astimezone(timezone.utc)


# ---- Pages & routes -----------------------------------------------------------------------------

@pytest.fixture
def sync_client(engine):
    holder = {"fake": FakeOutlook()}
    app = create_app(engine, migrate=False, mail_source_factory=lambda: holder["fake"]())
    with TestClient(app) as c:
        c.holder = holder
        yield c


def test_sync_page_connect_run_and_review_flow(sync_client, session, campaign):
    other = camp_svc.create_campaign(session, {"name": "Partnerships"})
    ana, e = add(session, campaign, "Ana", "ana@coop.example")
    bo, eb = add(session, campaign, "Bo", "bo@coop.example")
    csvc.enroll(session, other.id, bo)
    session.commit()
    page = sync_client.get("/sync").text
    assert "Connect to Outlook" in page and "Sync now" not in page

    r = sync_client.post("/sync/connect", follow_redirects=False)
    assert r.status_code == 303 and mail_sync.load_settings()["enabled"]
    assert "dany@unil.example" in sync_client.get("/sync").text

    m1 = mail("ana@coop.example", mid="<a>"); m1.sent_at = after_join(e, 1)
    m2 = mail("bo@coop.example", mid="<b>", subject="Partnership idea"); m2.sent_at = after_join(eb, 1)
    sync_client.holder["fake"].emails = [m1, m2]
    r = sync_client.post("/sync/run", headers={"hx-request": "true"})
    events = json.loads(r.headers["hx-trigger"])
    assert events["toast"]["message"] == "Outlook sync: 1 moved to Contacted, 1 needs your decision."
    assert events["contactsChanged"]

    page = sync_client.get("/sync").text
    assert "Needs your decision (1)" in page and "Partnership idea" in page and "moved to Contacted" in page
    row = session.exec(select(MailEvent).where(MailEvent.status == "needs_review")).one()
    bo_in_other = session.exec(select(Enrollment).where(Enrollment.campaign_id == other.id)).one()
    r = sync_client.post(f"/sync/review/{row.id}", data={"enrollment_id": str(bo_in_other.id)},
                         follow_redirects=False)
    assert r.status_code == 303
    assert "Needs your decision" not in sync_client.get("/sync").text
    assert sync_client.post(f"/sync/review/{row.id}", data={"enrollment_id": "none"}).status_code == 404


def test_connect_failure_is_shown(sync_client):
    sync_client.holder["fake"] = FakeOutlook(fail=True)
    page = sync_client.post("/sync/connect").text
    assert "open classic Outlook" in page and not mail_sync.load_settings()["enabled"]


def test_sync_requires_connection_and_campaign_button_appears(sync_client, session, campaign):
    r = sync_client.post("/sync/run", headers={"hx-request": "true"})
    assert "Connect Outlook first" in json.loads(r.headers["hx-trigger"])["toast"]["message"]
    add(session, campaign, "Ana", "ana@coop.example")
    assert "Sync Outlook" not in sync_client.get(f"/campaigns/{campaign.id}").text
    mail_sync.save_settings({"enabled": True})
    assert "Sync Outlook" in sync_client.get(f"/campaigns/{campaign.id}").text


def test_settings_and_disconnect(sync_client):
    mail_sync.save_settings({"enabled": True})
    sync_client.post("/sync/settings", data={"lookback_days": "30"})
    s = mail_sync.load_settings()
    assert s["auto"] is False and s["lookback_days"] == 30
    sync_client.post("/sync/settings", data={"auto": "on", "lookback_days": "999"})
    s = mail_sync.load_settings()
    assert s["auto"] is True and s["lookback_days"] == 14
    sync_client.post("/sync/disconnect")
    assert mail_sync.load_settings()["enabled"] is False


def test_sync_lock_prevents_parallel_runs(session):
    mail_sync.save_settings({"enabled": True})
    assert mail_sync._lock.acquire(blocking=False)
    try:
        with pytest.raises(RuntimeError):
            mail_sync.run_sync(session, FakeOutlook())
    finally:
        mail_sync._lock.release()


def test_report_mentions_when_outlook_was_just_started(session):
    mail_sync.save_settings({"enabled": True})
    fake = FakeOutlook()
    fake.started_now = True
    report = mail_sync.run_sync(session, fake)
    assert "Outlook was just started" in report.summary()
    fake.started_now = False
    assert "just started" not in mail_sync.run_sync(session, fake).summary()


class CountingOutlook(FakeOutlook):
    """Counts how often Outlook is opened/closed and how often it's read."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.opened = self.closed = self.reads = 0

    def __call__(self):
        self.opened += 1
        return self

    def close(self):
        self.closed += 1

    def sent_since(self, since):
        self.reads += 1
        return super().sent_since(since)


def test_background_keeps_outlook_open_and_auto_syncs(engine, monkeypatch):
    import time as _time
    monkeypatch.setattr(mail_sync, "AUTO_INTERVAL", timedelta(0))
    fake = CountingOutlook()
    mail_sync.save_settings({"enabled": True, "auto": True})
    stop = mail_sync.start_background(engine, fake, check_every=0.05, first_check=0.01)
    try:
        deadline = _time.time() + 3
        while fake.reads < 3 and _time.time() < deadline:
            _time.sleep(0.02)
        assert fake.reads >= 3, "auto-sync should run repeatedly"
        assert fake.opened == 1 and fake.closed == 0, "one Outlook connection, kept open"
        mail_sync.save_settings({"enabled": False})
        deadline = _time.time() + 3
        while fake.closed == 0 and _time.time() < deadline:
            _time.sleep(0.02)
        assert fake.closed == 1, "turning sync off releases Outlook"
    finally:
        stop.set()


def test_background_does_nothing_when_sync_is_off(engine):
    import time as _time
    fake = CountingOutlook()
    stop = mail_sync.start_background(engine, fake, check_every=0.02, first_check=0.01)
    _time.sleep(0.2)
    stop.set()
    assert fake.opened == 0 and fake.reads == 0


# ---- Replies (Inbox) ---------------------------------------------------------------------------

def reply(sender, at, subject="Re: Interview request", mid=None, auto=False):
    return ReceivedEmail(external_id=mid or f"<reply-{sender}-{at.timestamp()}>", received_at=at,
                         subject=subject, sender=sender.lower(), auto_reply=auto)


@pytest.mark.parametrize("start_role", ["new", "contacted", "follow_up"])
def test_reply_from_waiting_contact_moves_them_to_replied(session, campaign, start_role):
    _, e = add(session, campaign, "Ana", "ana@coop.example")
    if start_role != "new":
        pipeline.move_enrollments(session, [e], role(session, campaign, start_role).id, now=after_join(e, 1))
    report = mail_sync.sync_emails(session, [reply("ANA@coop.example", after_join(e, 5))])
    session.refresh(e)
    assert report.replies == 1 and e.stage_id == role(session, campaign, "replied").id
    assert pipeline.history(session, e)[0]["text"].endswith("to “Replied”")
    msg = session.exec(select(Message).where(Message.direction == "in")).one()
    assert msg.status == "received" and msg.subject == "Re: Interview request"


def test_sent_then_reply_in_one_sync_ends_in_replied(session, campaign):
    _, e = add(session, campaign, "Ana", "ana@coop.example")
    out = mail("ana@coop.example"); out.sent_at = after_join(e, 1)
    back = reply("ana@coop.example", after_join(e, 3))
    report = mail_sync.sync_emails(session, [back, out])  # given out of order on purpose
    session.refresh(e)
    assert (report.moved, report.replies) == (1, 1)
    assert e.stage_id == role(session, campaign, "replied").id
    assert e.last_contacted_at == out.sent_at


def test_replied_contacts_are_no_longer_chased_by_follow_up_rule(session, campaign):
    _, e = add(session, campaign, "Ana", "ana@coop.example")
    pipeline.move_enrollments(session, [e], role(session, campaign, "contacted").id, now=after_join(e, 1))
    mail_sync.sync_emails(session, [reply("ana@coop.example", after_join(e, 2))])
    assert pipeline.apply_follow_up_rule(session, campaign, now=utcnow() + timedelta(days=30)) == 0


def test_automatic_reply_moves_nobody(session, campaign):
    _, e = add(session, campaign, "Ana", "ana@coop.example")
    pipeline.move_enrollments(session, [e], role(session, campaign, "contacted").id, now=after_join(e, 1))
    report = mail_sync.sync_emails(session, [reply("ana@coop.example", after_join(e, 2),
                                                   subject="Réponse automatique : Interview", auto=True)])
    session.refresh(e)
    assert report.auto_replies == 1 and report.replies == 0
    assert e.stage_id == role(session, campaign, "contacted").id
    event = session.exec(select(MailEvent)).one()
    assert event.status == "auto_reply" and event.direction == "in"
    assert "automatic repl" in report.summary()


def test_reply_to_contact_already_accepted_is_only_recorded(session, campaign):
    _, e = add(session, campaign, "Ana", "ana@coop.example")
    won = role(session, campaign, "won")
    pipeline.move_enrollments(session, [e], won.id)
    report = mail_sync.sync_emails(session, [reply("ana@coop.example", utcnow())])
    session.refresh(e)
    assert e.stage_id == won.id and report.recorded == 1


def test_reply_waiting_in_two_campaigns_asks_and_resolves_to_replied(session, campaign):
    other = camp_svc.create_campaign(session, {"name": "Partnerships"})
    contact, e1 = add(session, campaign, "Ana", "ana@coop.example")
    e2, _ = csvc.enroll(session, other.id, contact)
    session.commit()
    mail_sync.sync_emails(session, [reply("ana@coop.example", utcnow())])
    event = session.exec(select(MailEvent)).one()
    assert event.status == "needs_review" and "reply" in event.action
    mail_sync.resolve_review(session, event, e2.id)
    session.refresh(e2)
    assert e2.stage_id == role(session, other, "replied").id and event.status == "resolved"


def test_reply_from_stranger_or_before_joining_is_ignored(session, campaign):
    _, e = add(session, campaign, "Ana", "ana@coop.example")
    mail_sync.sync_emails(session, [reply("stranger@else.example", utcnow()),
                                    reply("ana@coop.example", e.created_at - timedelta(days=1))])
    session.refresh(e)
    assert e.stage_id == role(session, campaign, "new").id
    events = session.exec(select(MailEvent)).all()
    assert len(events) == 1 and "received before they joined" in events[0].action


def test_same_message_id_sent_and_received_do_not_collide(session, campaign):
    """A message id seen in both folders (e.g. a note to self) must not block either side."""
    _, e = add(session, campaign, "Ana", "ana@coop.example")
    out = mail("ana@coop.example", mid="<same>"); out.sent_at = after_join(e, 1)
    back = reply("ana@coop.example", after_join(e, 2), mid="<same>")
    mail_sync.sync_emails(session, [out, back])
    assert {ev.direction for ev in session.exec(select(MailEvent))} == {"out", "in"}


def test_run_sync_reads_inbox_with_its_own_cursor(session, campaign):
    _, e = add(session, campaign, "Ana", "ana@coop.example")
    back = reply("ana@coop.example", after_join(e, 2))
    fake = FakeOutlook(received=[back])
    now = after_join(e, 3)
    mail_sync.save_settings({"enabled": True, "lookback_days": 7})
    report = mail_sync.run_sync(session, fake, now=now)
    assert report.replies == 1 and fake.asked_since_in == now - timedelta(days=7)
    assert mail_sync.load_settings()["cursor_in"] == back.received_at.isoformat()
    mail_sync.run_sync(session, fake, now=now)
    assert fake.asked_since_in == back.received_at - mail_sync.OVERLAP


@pytest.mark.parametrize("subject,headers,message_class,expected", [
    ("Automatic reply: Interview request", "", "IPM.Note", True),
    ("Réponse automatique : demande d'entretien", "", "IPM.Note", True),
    ("Abwesenheitsnotiz: Interview", "", "IPM.Note", True),
    ("RE: Out of Office: back on Monday", "", "IPM.Note", True),
    ("Anything", "", "IPM.Note.Rules.OofTemplate.Microsoft", True),
    ("Anything", "Received: x\nAuto-Submitted: auto-replied\n", "IPM.Note", True),
    ("Anything", "Auto-Submitted: no\n", "IPM.Note", False),
    ("Anything", "X-Autoreply: yes\n", "IPM.Note", True),
    ("Re: Interview request", "", "IPM.Note", False),
    ("Re: Absolutely, happy to talk!", "", "IPM.Note", False),
])
def test_is_auto_reply(subject, headers, message_class, expected):
    assert is_auto_reply(subject, headers, message_class) is expected


def test_reply_activity_text_is_short(session, campaign):
    _, e = add(session, campaign, "Ana", "ana@coop.example")
    mail_sync.sync_emails(session, [reply("ana@coop.example", after_join(e, 1))])
    assert session.exec(select(MailEvent)).one().action == "moved to Replied"


# ---- Emails stuck in classic Outlook's Outbox ----------------------------------------------------

class FakeOutlookWithOutbox(FakeOutlook):
    def __init__(self, waiting, **kw):
        super().__init__(**kw)
        self.waiting = waiting

    def outbox_count(self):
        return self.waiting


def test_stuck_outbox_is_recorded_and_shown_until_cleared(client, session):
    mail_sync.save_settings({"enabled": True})
    mail_sync.run_sync(session, FakeOutlookWithOutbox(2))
    assert mail_sync.load_settings()["outbox_waiting"] == 2
    assert "2 emails are stuck in classic Outlook" in client.get("/campaigns").text
    mail_sync.run_sync(session, FakeOutlookWithOutbox(0))
    assert "stuck in classic Outlook" not in client.get("/campaigns").text


def test_borrowed_connection_passes_outbox_count_through(session):
    mail_sync.save_settings({"enabled": True})
    keeper = FakeOutlookWithOutbox(1)
    mail_sync.run_sync(session, lambda: mail_sync._Borrowed(keeper, False))
    assert mail_sync.load_settings()["outbox_waiting"] == 1


def test_sources_without_outbox_support_count_as_zero(session):
    mail_sync.save_settings({"enabled": True, "outbox_waiting": 3})
    mail_sync.run_sync(session, FakeOutlook())
    assert mail_sync.load_settings()["outbox_waiting"] == 0
