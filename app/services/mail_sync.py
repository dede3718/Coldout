"""Email sync (Outlook or Gmail): emails you send and replies you receive move contacts through the pipeline.
Plain code, no AI: matching is by exact address against contact emails.

Sent (To/Cc a contact):
- waiting in "To contact"           -> "Contacted", dated when the email was sent
- in "Contacted", 24h+ later         -> "Follow-up sent", one follow-up counted
- in "Follow-up sent", 24h+ later    -> one more follow-up counted, contact date updated
Received (from a contact):
- waiting (To contact / Contacted / Follow-up sent / Waiting for their reply) -> "Replied", or straight to the right stage
  when Jev is sure what they answered (reply_sorting.decide)
- automatic replies (out of office) -> recorded, nobody moves
Both:
- any other stage (Replied, Accepted, ...) -> nothing moves; the email is just recorded
- found late, after a newer email the other way -> recorded only (it can't move anyone backwards)
- in several campaigns              -> the one whose conversation it continues (see _narrow_down); not guessed
                                       when that isn't clear: listed on the sync page for the user to decide
- email older than the campaign membership -> ignored
"""
import logging
import threading
import time
import traceback
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from sqlalchemy import update
from sqlmodel import Session, select

from app.models import AiCall, Campaign, Contact, Enrollment, Judgment, MailEvent, Meeting, Message, Stage, utcnow
from app.services import calendar_sync, contacts as csvc, drafting, email_texts, jev, pipeline, referrals, reply_sorting, settings_store
from app.services.contacts import display_name
from app.services.oauth import SignInNeeded
from app.services.outlook import MailUnavailable, ReceivedEmail

LOOK_BACK = timedelta(days=14)     # how far back a newly connected address is read
OVERLAP = timedelta(days=2)       # re-scan a little before the last sync, in case Outlook was offline
FOLLOW_UP_GAP = timedelta(hours=24)
AUTO_INTERVAL = timedelta(minutes=2)
NUDGE_GAP = timedelta(seconds=20)  # coming back to the window syncs at once, but not over and over
RETRY_FAILED = timedelta(days=14)  # how far back an email that failed is tried again
log = logging.getLogger("coldout.sync")
# Stages where an email in that direction is expected (used to pick the campaign an email belongs to).
WAITING_FOR_SENT = ("new", "contacted", "follow_up", "replied", "your_turn")
WAITING_FOR_REPLY = ("new", "contacted", "follow_up", "their_turn")
_lock = threading.Lock()


# ---- Settings (small JSON file; per-machine, not per-campaign) --------------------------------

# What is kept for each connected address. The section "mail_accounts" holds them by address, plus which one is the
# default: {"default": address, "accounts": {address: {...}}}. A disconnected one stays, switched off.
DEFAULTS = {"enabled": False,
            # The address (see mailbox.py). "" = every mailbox in Outlook (older setups).
            "provider": "outlook", "address": "", "needs_sign_in": False,
            "cursor": None, "cursor_in": None,
            "last_sync": None,
            "last_error": None, "last_report": None, "accounts": [], "outbox_waiting": 0,
            # Read the text of replies from Coldout contacts (needed for Jev). Never other people's emails.
            "read_reply_text": True, "text_backfill_done": False,
            # Look in the Outlook calendar for meetings with Coldout contacts (attendee lists only otherwise).
            "read_calendar": True,
            # Whether you allowed that when signing in (Google lets people untick it).
            "calendar_granted": True}


def _accounts(stored: dict) -> dict:
    if stored:
        return stored
    before = settings_store.load("outlook_sync", {})  # from when there could only be one
    return {"default": before.get("address", ""), "accounts": {before.get("address", ""): before} if before else {}}


def load_settings(address: str | None = None) -> dict:
    """What is known about this connected address, or about the default one."""
    stored = _accounts(settings_store.load("mail_accounts", {}))
    address = stored["default"] if address is None else address
    return {**DEFAULTS, "address": address, **stored["accounts"].get(address, {})}


def save_settings(values: dict, address: str | None = None) -> dict:
    """Change settings of this address, or of the default one. A new "address" in the values renames it."""
    def edit(stored: dict) -> dict:
        stored = _accounts(stored)
        key = stored["default"] if address is None else address
        kept = dict(stored["accounts"])
        mine = {**DEFAULTS, "address": key, **kept.pop(key, {}), **values}
        kept[mine["address"]] = mine
        return {"default": mine["address"] if key == stored["default"] else stored["default"], "accounts": kept}
    settings_store.change("mail_accounts", edit)
    return load_settings(values.get("address", address))


def connected() -> list[dict]:
    """The settings of every connected address, the default one first."""
    stored = _accounts(settings_store.load("mail_accounts", {}))
    on = [{**DEFAULTS, "address": key, **a} for key, a in stored["accounts"].items() if a.get("enabled")]
    return sorted(on, key=lambda a: a["address"] != stored["default"])


def campaign_settings(campaign: Campaign) -> dict:
    """The address this campaign sends from, connected or not."""
    return load_settings(campaign.send_from or None)


def contact_settings(session: Session, enrollment: Enrollment) -> dict:
    """The address emails to this contact go out from, connected or not. A conversation stays on the address it is
    on, because the earlier email only exists in that mailbox. Everyone else gets the campaign's address."""
    earlier = drafting.conversation_email(session, enrollment)
    if earlier is not None:
        event = session.exec(select(MailEvent).where(
            MailEvent.external_id == f"{earlier[0]}:{earlier[1]}|{enrollment.contact_id}")).first()
        if event is not None:
            return load_settings(event.account or None)
    return campaign_settings(session.get(Campaign, enrollment.campaign_id))


def _keep_conversations(session: Session, address: str) -> None:
    """Emails from when there was only this address belong to it, whatever the default is from now on."""
    if address:
        session.execute(update(MailEvent).where(MailEvent.account == "").values(account=address))
        session.commit()


def _keep_campaigns(session: Session, address: str) -> None:
    """Another default is coming: campaigns that used this one until now keep it, and so do its meetings."""
    _keep_conversations(session, address)
    if address:
        session.execute(update(Campaign).where(Campaign.send_from == "").values(send_from=address))
        session.execute(update(Meeting).where(Meeting.account == "").values(account=address))
        session.commit()


def use_account(session: Session, provider: str, address: str, read_calendar: bool | None = None) -> None:
    """Connect this address, next to the ones already connected. Contacts, stages and history stay as they are."""
    address = address.strip().lower()
    old = load_settings()
    if old["address"] == "" and old["enabled"] and old["provider"] == "outlook" and (
            [a.lower() for a in old["accounts"]] == [address] or provider == "outlook"):
        # An older setup, which read all of Outlook: from now on it's this address, read afresh if there were others.
        same = [a.lower() for a in old["accounts"]] == [address]
        save_settings({"address": address, **({} if same else _AFRESH)})
        old = load_settings()
    before = load_settings(address)
    values = {"enabled": True, "provider": provider, "address": address, "accounts": [address],
              "needs_sign_in": False, "last_error": None}
    if old["enabled"]:  # what Coldout may read is one choice for all addresses
        values.update(read_reply_text=old["read_reply_text"], read_calendar=old["read_calendar"])
    if read_calendar is not None:
        values.update(calendar_granted=read_calendar, read_calendar=read_calendar and values.get("read_calendar", True))
    if before["provider"] != provider:
        values.update(_AFRESH)
    if old["enabled"] and old["address"] != address:
        _keep_campaigns(session, old["address"])
    if not old["enabled"] and old["address"] != address:
        _keep_conversations(session, old["address"])
    save_settings(values, address)
    if not old["enabled"]:
        _set_default(address)
    announce("account")
    nudge(force=True)


_AFRESH = {"cursor": None, "cursor_in": None, "last_sync": None, "last_report": None, "text_backfill_done": False,
           "outbox_waiting": 0}


def _set_default(address: str) -> None:
    settings_store.change("mail_accounts", lambda stored: {**_accounts(stored), "default": address})


def set_default(session: Session, address: str) -> None:
    """New campaigns send from this address. The existing ones keep theirs."""
    old = load_settings()
    if address != old["address"] and load_settings(address)["enabled"]:
        _keep_campaigns(session, old["address"])
        _set_default(address)


def disconnect(session: Session, address: str) -> None:
    """Stop using this address. Its campaigns don't silently send from another one: they ask you to choose."""
    save_settings({"enabled": False, "needs_sign_in": False, "last_error": None, "outbox_waiting": 0}, address)
    others = connected()
    if others and load_settings()["address"] == address:
        _keep_campaigns(session, address)
        _set_default(others[0]["address"])
    announce("account")


def _log_problem(what: str, e: Exception) -> None:
    """Where it went wrong, without the error's own text: that can contain names, addresses or subjects."""
    place = " < ".join(f"{f.name}:{f.lineno}" for f in reversed(traceback.extract_tb(e.__traceback__)[-4:]))
    log.error("%s: %s at %s", what, type(e).__name__, place)


def _account(settings: dict) -> tuple:
    return settings["enabled"], settings["provider"], settings["address"]


# ---- Telling open pages that something changed (see presence.py) --------------------------------

_news = {"synced": 0, "account": 0}


def announce(kind: str) -> None:
    _news[kind] += 1


def news() -> dict[str, int]:
    return dict(_news)


def _parse(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


# ---- The sync -----------------------------------------------------------------------------------

@dataclass
class SyncReport:
    scanned: int = 0
    moved: int = 0
    follow_ups: int = 0
    replies: int = 0
    sorted_by_jev: int = 0
    answered: int = 0
    auto_replies: int = 0
    recorded: int = 0
    needs_review: int = 0
    skipped_old: int = 0
    names: list[str] = field(default_factory=list)
    failed: int = 0
    failed_at: datetime | None = None  # the oldest email that failed
    outlook_just_started: bool = False
    calendar: "calendar_sync.CalendarReport | None" = None

    def changed(self) -> bool:
        """Is there anything new to show?"""
        return bool(self.moved or self.follow_ups or self.replies or self.answered or self.auto_replies
                    or self.recorded or self.needs_review or (self.calendar and self.calendar.parts()))

    def summary(self) -> str:
        note = (" Outlook was just started, so your latest emails may only show up on the next sync."
                if self.outlook_just_started else "")
        if self.failed:
            note = f" {self.failed} email{'s' if self.failed != 1 else ''} couldn't be processed; Coldout will try again." + note
        calendar_parts = self.calendar.parts() if self.calendar else []
        if not (self.moved or self.follow_ups or self.replies or self.answered or self.auto_replies
                or self.recorded or self.needs_review or calendar_parts):
            plural = "s" if self.scanned != 1 else ""
            return f"Checked {self.scanned} email{plural}: nothing new for your contacts.{note}"
        parts = []
        if self.moved:
            parts.append(f"{self.moved} moved to Contacted")
        if self.follow_ups:
            parts.append(f"{self.follow_ups} follow-up{'s' if self.follow_ups != 1 else ''} counted")
        if self.replies:
            sorted_note = f" ({self.sorted_by_jev} sorted by Jev)" if self.sorted_by_jev else ""
            parts.append(f"{self.replies} repl{'ies' if self.replies != 1 else 'y'} received{sorted_note}")
        if self.answered:
            parts.append(f"{self.answered} answer{'s' if self.answered != 1 else ''} to replies sent")
        parts += calendar_parts
        if self.auto_replies:
            parts.append(f"{self.auto_replies} automatic repl{'ies' if self.auto_replies != 1 else 'y'} ignored")
        if self.recorded:
            parts.append(f"{self.recorded} recorded")
        if self.needs_review:
            parts.append(f"{self.needs_review} need{'s' if self.needs_review == 1 else ''} your decision")
        return "Email sync: " + ", ".join(parts) + "." + note


def _candidates(session: Session, contact: Contact, at: datetime, direction: str) -> tuple[list, list, int]:
    """(waiting enrollments, other active enrollments, how many were too new for this email)."""
    waiting, other, too_new = [], [], 0
    waiting_roles = WAITING_FOR_SENT if direction == "out" else WAITING_FOR_REPLY
    rows = session.exec(
        select(Enrollment, Stage).join(Stage, Stage.id == Enrollment.stage_id)
        .join(Campaign, Campaign.id == Enrollment.campaign_id)
        .where(Enrollment.contact_id == contact.id, Enrollment.archived_at.is_(None),
               Campaign.archived_at.is_(None))
    )
    for enrollment, stage in rows:
        if at < enrollment.created_at:
            too_new += 1
        elif stage.system_role in waiting_roles:
            waiting.append((enrollment, stage))
        else:
            other.append((enrollment, stage))
    return waiting, other, too_new


def _newer_email(session: Session, enrollment: Enrollment, direction: str, at: datetime) -> bool:
    """Was an email in this direction recorded with a later date?"""
    return session.exec(
        select(Message.id).where(Message.enrollment_id == enrollment.id, Message.direction == direction,
                                 Message.status.in_(("sent", "received")), Message.sent_at > at)
    ).first() is not None


def _used_draft(session: Session, enrollment: Enrollment, subject: str) -> Message | None:
    """The Coldout draft this sent email came from: one opened in Outlook / copied ("approved"),
    or an unused draft with the same subject. Its text is kept so follow-ups can refer to it."""
    drafts = session.exec(
        select(Message).where(Message.enrollment_id == enrollment.id, Message.direction == "out",
                              Message.status.in_(("draft", "approved")), Message.archived_at.is_(None))
        .order_by(Message.id.desc())
    ).all()
    wanted = drafting.subject_key(subject)
    same_subject = [d for d in drafts if drafting.subject_key(d.subject) == wanted]
    approved = [d for d in drafts if d.status == "approved"]
    # Every version of the campaign's email has the same subject, so the one you opened or copied comes first.
    same_subject.sort(key=lambda d: d.status != "approved")
    return (same_subject or approved or [None])[0]


def _record_message(session: Session, enrollment: Enrollment, direction: str, subject: str,
                    at: datetime, key: str, body: str | None = None) -> Message | None:
    """Returns the newly recorded message (None if it was recorded before)."""
    if session.exec(select(Message).where(Message.external_id == key)).first() is not None:
        return None
    draft = _used_draft(session, enrollment, subject) if direction == "out" else None
    if draft is not None:
        draft.status, draft.subject, draft.sent_at, draft.external_id = "sent", subject or draft.subject, at, key
        session.add(draft)
        from app.services import sending  # it uses this module too
        sending.seen_in_sent(session, draft)
        return draft
    message = Message(enrollment_id=enrollment.id, direction=direction,
                      status="sent" if direction == "out" else "received",
                      subject=subject, sent_at=at, external_id=key, body=body or "")
    session.add(message)
    return message


def apply_sent(session: Session, enrollment: Enrollment, stage: Stage, subject: str,
               at: datetime, key: str, body: str | None = None, sorter=None) -> tuple[str, str]:
    """Apply one sent email to one campaign membership.

    Returns (outcome, action): outcome is "moved", "follow_up", "answered" or "recorded"; action is plain words.
    """
    outcome = "recorded"
    if stage.system_role == "new":
        target = pipeline.role_stage(session, enrollment.campaign_id, "contacted")
        pipeline.move_enrollments(session, [enrollment], target.id, source="sync", now=at, commit=False)
        outcome, action = "moved", "moved to Contacted"
    elif stage.system_role in pipeline.WAITING_ROLES:
        last, target = enrollment.last_contacted_at, pipeline.role_stage(session, enrollment.campaign_id, "follow_up")
        if last is None:
            enrollment.last_contacted_at, action = at, "contact date recorded"
        elif at - last < FOLLOW_UP_GAP:
            action = "recorded (same day as the last email, or older)"
        elif target is not None and stage.id != target.id:
            pipeline.move_enrollments(session, [enrollment], target.id, source="sync", now=at, commit=False)
            outcome, action = "follow_up", f"moved to {target.name}"
        else:
            enrollment.follow_up_count += 1
            enrollment.last_contacted_at = at
            outcome, action = "follow_up", "one more follow-up counted"
        session.add(enrollment)
    elif stage.system_role in ("replied", "your_turn") and _newer_email(session, enrollment, "in", at):
        action = "older than their last reply — recorded only"
    elif stage.system_role in ("replied", "your_turn"):
        target = pipeline.role_stage(session, enrollment.campaign_id, "their_turn")
        if target is not None:
            pipeline.move_enrollments(session, [enrollment], target.id, source="sync", now=at, commit=False)
            outcome, action = "answered", f"you answered — moved to {target.name}"
        else:
            action = f"recorded (already in “{stage.name}”)"
    else:
        action = f"recorded (already in “{stage.name}”)"
    _record_message(session, enrollment, "out", subject, at, key)
    return outcome, action


def _ask_jev(session: Session, enrollment: Enrollment, subject: str, body: str, sorter):
    """(verdict, error). No verdict when Jev isn't set up or fails; the reply then waits for the user."""
    if not sorter.available():
        return None, None
    campaign = session.get(Campaign, enrollment.campaign_id)
    last_sent = session.exec(
        select(Message).where(Message.enrollment_id == enrollment.id, Message.direction == "out",
                              Message.status == "sent").order_by(Message.sent_at.desc())
    ).first()
    earlier = ({"subject": last_sent.subject, **({"text": last_sent.body[:1500]} if last_sent.body else {})}
               if last_sent else None)
    contact = session.get(Contact, enrollment.contact_id)
    own = {a.lower() for box in connected() for a in (box["address"], *box["accounts"])}
    candidates = referrals.candidate_emails(body, exclude=own | {(contact.email or "").lower()})
    names = referrals.candidate_names(body, exclude=[f"{contact.first_name} {contact.last_name}",
                                                     drafting.load_profile()["sender_name"]])
    try:
        request = campaign.the_ask or email_texts.read(campaign).first[:1500]
        return sorter.sort(body, subject, request, earlier, candidates, names), None
    except jev.JevError as e:
        return None, f"Jev failed: {e}"
    except Exception as e:  # never let Jev break the sync: the reply simply waits for the user
        return None, f"Jev failed unexpectedly ({type(e).__name__})"


def _save_verdict(session: Session, enrollment: Enrollment, message: Message | None,
                  verdict: reply_sorting.Verdict, add_person: bool) -> str:
    """Keep Jev's raw answers (shown in the panel and in Replied) and log the tiny cost. If they sent you to
    someone else, add that person (add_person) or suggest them. Returns what happened with them, in plain words."""
    message_id = message.id if message is not None else None
    for key, answer, p in (("reply_language", verdict.language, verdict.language_p),
                           ("reply_outcome", verdict.outcome, verdict.outcome_p),
                           ("reply_stop", "yes" if verdict.stop_p >= 0.5 else "no", verdict.stop_p)):
        session.add(Judgment(enrollment_id=enrollment.id, message_id=message_id, question_key=key,
                             answer=answer, probability=p, model=verdict.model))
    session.add(AiCall(campaign_id=enrollment.campaign_id, enrollment_id=enrollment.id, message_id=message_id,
                       purpose="reply_sort", model=verdict.model, input_tokens=verdict.input_tokens,
                       cost_usd=round(verdict.cost_usd, 8)))
    if verdict.referral_email:
        session.add(Judgment(enrollment_id=enrollment.id, message_id=message_id, question_key="referral_email",
                             answer=verdict.referral_email, probability=verdict.referral_p, model=verdict.model))
    if verdict.referral_name:
        session.add(Judgment(enrollment_id=enrollment.id, message_id=message_id, question_key="referral_name",
                             answer=verdict.referral_name, probability=verdict.referral_name_p, model=verdict.model))
    person = verdict.referred_person(referrals.MIN_PROBABILITY)
    referral = referrals.suggest(session, enrollment, message_id, *person) if person else None
    if referral is None:
        return ""
    if add_person:
        referrals.add_contact(session, referral, source="ai", commit=False)
        stage = csvc.stage_for_role(session, enrollment.campaign_id, "new")
        return f"added {referrals.label(referral)} to {stage.name}"
    return f"suggested {referrals.label(referral)} as a new contact"


def apply_reply(session: Session, enrollment: Enrollment, stage: Stage, subject: str,
                at: datetime, key: str, body: str | None = None, sorter=None) -> tuple[str, str]:
    """Apply one received reply. Waiting contacts move to Replied, or, when Jev is sure about the
    reply, straight to the right stage. Others just get it recorded."""
    verdict = decision = None
    if stage.system_role == "their_turn" and _newer_email(session, enrollment, "out", at):
        outcome, action = "recorded", "older than your last answer — recorded only"
    elif stage.system_role in WAITING_FOR_REPLY:
        replied = pipeline.role_stage(session, enrollment.campaign_id, "replied")
        if sorter is not None and body:
            verdict, error = _ask_jev(session, enrollment, subject, body, sorter)
            roles = {s.system_role for s in session.exec(
                select(Stage).where(Stage.campaign_id == enrollment.campaign_id, Stage.archived_at.is_(None)))}
            decision = reply_sorting.decide(verdict, roles, error)
            if decision.add_person and referrals.turned_down(
                    session, enrollment, *verdict.referred_person(referrals.AUTO_PROBABILITY)):
                decision = reply_sorting.Decision(
                    False, "replied", "they refer you to someone you removed or dismissed before")
        # else: no text to judge (or Jev not wired in), so the plain rule
        if decision is not None and decision.auto and decision.role is None:
            outcome, action = "auto_reply", f"{decision.reason} — nobody moved"
        elif decision is not None and decision.auto:
            target = pipeline.role_stage(session, enrollment.campaign_id, decision.role)
            pipeline.move_enrollments(session, [enrollment], target.id, source="ai", now=at, commit=False)
            outcome, action = "sorted", f"moved to {target.name} — {decision.reason}"
        else:
            pipeline.move_enrollments(session, [enrollment], replied.id, source="sync", now=at, commit=False)
            outcome = "replied"
            action = (f"moved to {replied.name} — needs your decision: {decision.reason}" if decision is not None
                      else f"moved to {replied.name}")
    else:
        outcome, action = "recorded", f"reply recorded (already in “{stage.name}”)"
    message = _record_message(session, enrollment, "in", subject, at, key, body)
    if verdict is not None:
        session.flush()
        referred = _save_verdict(session, enrollment, message, verdict,
                                 decision is not None and decision.add_person)
        action += f"; {referred}" if referred else ""
    return outcome, action


# Neither saves by itself: the move, the message and the "handled" mark belong together, all or nothing.
APPLY = {"out": apply_sent, "in": apply_reply}


def _count(report: SyncReport, outcome: str) -> None:
    if outcome == "moved":
        report.moved += 1
    elif outcome == "follow_up":
        report.follow_ups += 1
    elif outcome == "replied":
        report.replies += 1
    elif outcome == "sorted":
        report.replies += 1
        report.sorted_by_jev += 1
    elif outcome == "auto_reply":
        report.auto_replies += 1
    elif outcome == "answered":
        report.answered += 1
    else:
        report.recorded += 1


def _events(emails):
    """Normalise sent and received emails into (time, direction, email, addresses), oldest first."""
    events = []
    for email in emails:
        if isinstance(email, ReceivedEmail):
            events.append((email.received_at, "in", email, [email.sender]))
        else:
            events.append((email.sent_at, "out", email, list(dict.fromkeys(email.recipients))))
    return sorted(events, key=lambda e: (e[0], e[1] == "in"))  # same second: sent before reply


def _fill_reply_text(session: Session, event: MailEvent, message_id: str, body: str) -> None:
    """A reply recorded before Coldout read reply text: add the text now (one-time catch-up)."""
    event.body = body
    session.add(event)
    if event.enrollment_id:
        message = session.exec(select(Message).where(
            Message.external_id == f"in:{message_id}|e{event.enrollment_id}")).first()
        if message is not None and not message.body:
            message.body = body
            session.add(message)
    session.commit()


def contact_addresses(session: Session) -> set[str]:
    return {c.email for c in session.exec(select(Contact).where(Contact.archived_at.is_(None))) if c.email}


def _topic(subject: str | None) -> tuple[str, bool]:
    """(subject without "Re:", was there a "Re:")."""
    key = drafting.subject_key(subject)
    return key.removeprefix("re: "), key.startswith("re: ")


def _narrow_down(session: Session, contact: Contact, options: list, subject: str, direction: str) -> tuple[list, bool]:
    """Which of these campaigns can this email be about? Someone added to a new campaign may still be talking to
    you about an older one: those emails must not touch the new campaign.

    Returns (options left, continues a conversation of a campaign that isn't among them)."""
    topic, answer = _topic(subject)
    answer = answer or direction == "in"
    rows = session.exec(select(Message).join(Enrollment, Enrollment.id == Message.enrollment_id)
                        .where(Enrollment.contact_id == contact.id, Message.archived_at.is_(None))).all()
    talks = {m.enrollment_id for m in rows if m.status in ("sent", "received")}
    same = {m.enrollment_id for m in rows if topic and m.status in ("sent", "received") and _topic(m.subject)[0] == topic}
    drafted = {m.enrollment_id for m in rows if topic and m.direction == "out" and m.status in ("draft", "approved")
               and _topic(m.subject)[0] == topic}
    for matching in ([same] if answer else [drafted, same]):
        found = [o for o in options if o[0].id in matching]
        if found:
            return found, False
    if answer:
        written = [o for o in options if o[0].id in talks or o[0].last_contacted_at]
        if written:
            return written, False
        if same:
            return [], True
    return options, False


def _process(session: Session, contact: Contact, at: datetime, direction: str, email, report: SyncReport,
             sorter=None, account: str = "") -> None:
    """One email to or from one contact, saved in one go."""
    key = f"{direction}:{email.external_id}|{contact.id}"
    existing = session.exec(select(MailEvent).where(MailEvent.external_id == key)).first()
    if existing is not None:  # already handled in an earlier sync
        body = getattr(email, "body", None)
        if body and not existing.body and direction == "in":
            _fill_reply_text(session, existing, email.external_id, body)
        return
    record = MailEvent(body=getattr(email, "body", None) if direction == "in" else None,
                       external_id=key, contact_id=contact.id, direction=direction, mail_at=at,
                       subject=email.subject[:300], status="no_action", account=account)
    if direction == "in" and email.auto_reply:
        record.status = "auto_reply"
        record.action = "automatic reply (e.g. out of office) — nobody moved"
        report.auto_replies += 1
        session.add(record)
        session.commit()
        return
    waiting, other, too_new = _candidates(session, contact, at, direction)
    if direction == "out" and len(waiting) + len(other) > 1:
        from app.services import sending
        own = sending.campaign_of(session, contact, email.subject, at)
        if own is not None:  # Coldout sent it, so it knows for which campaign
            waiting, other = [own], []
    elsewhere = False
    if waiting or other:
        possible, elsewhere = _narrow_down(session, contact, waiting + other, email.subject, direction)
        waiting, other = [o for o in waiting if o in possible], [o for o in other if o in possible]
    if len(waiting) > 1 and account:  # still several: the one that sends from the address this email was to or from
        here = [o for o in waiting if campaign_settings(session.get(Campaign, o[0].campaign_id))["address"] == account]
        waiting = here if len(here) == 1 else waiting
    if len(waiting) == 1:
        enrollment, stage = waiting[0]
        outcome, record.action = APPLY[direction](
            session, enrollment, stage, email.subject, at, f"{direction}:{email.external_id}|e{enrollment.id}",
            record.body, sorter)
        record.enrollment_id, record.status = enrollment.id, "applied"
        _count(report, outcome)
        report.names.append(display_name(contact))
    elif len(waiting) > 1:
        record.status = "needs_review"
        record.candidates = [e.id for e, _ in waiting]
        record.action = ("waiting in several campaigns — which one was this reply about?"
                         if direction == "in" else
                         "waiting in several campaigns — which one was this email for?")
        report.needs_review += 1
    elif other:
        enrollment, stage = other[0]
        _, record.action = APPLY[direction](
            session, enrollment, stage, email.subject, at, f"{direction}:{email.external_id}|e{enrollment.id}",
            record.body, sorter)
        record.enrollment_id, record.status = enrollment.id, "applied"
        report.recorded += 1
    else:
        verb = "received" if direction == "in" else "sent"
        record.action = ("part of a conversation from another campaign — ignored" if elsewhere
                         else f"{verb} before they joined the campaign — ignored" if too_new
                         else "not in any active campaign")
        report.skipped_old += bool(too_new)
    session.add(record)
    session.commit()


def sync_emails(session: Session, emails, report: SyncReport | None = None, sorter=None,
                account: str = "") -> SyncReport:
    """Process sent and received emails together, oldest first. Safe to repeat with overlapping batches.

    An email that can't be processed is left untouched for the next sync and doesn't stop the others.
    """
    report = report or SyncReport()
    contacts = {c.email: c for c in session.exec(select(Contact).where(Contact.archived_at.is_(None))) if c.email}
    for at, direction, email, addresses in _events(emails):
        report.scanned += 1
        for address in addresses:
            contact = contacts.get(address)
            if contact is None:
                continue  # not a contact: nothing about this email is stored
            before = replace(report, names=list(report.names))
            try:
                _process(session, contact, at, direction, email, report, sorter, account)
            except Exception as e:
                session.rollback()
                _log_problem(f"An email ({direction}) couldn't be processed", e)
                report.__dict__.update(before.__dict__)
                report.failed += 1
                report.failed_at = min(at, report.failed_at or at)
    return report


def resolve_review(session: Session, event: MailEvent, enrollment_id: int | None, sorter=None) -> str:
    """The user picked the campaign an ambiguous email belonged to (or None = not campaign-related)."""
    if enrollment_id is None or enrollment_id not in event.candidates:
        event.status, event.action = "ignored", "marked as not related to a campaign"
    else:
        enrollment = session.get(Enrollment, enrollment_id)
        stage = session.get(Stage, enrollment.stage_id)
        message_id = event.external_id.split(":", 1)[1].rsplit("|", 1)[0]
        _, event.action = APPLY[event.direction](session, enrollment, stage, event.subject, event.mail_at,
                                                 f"{event.direction}:{message_id}|e{enrollment.id}", event.body,
                                                 sorter)
        event.enrollment_id, event.status = enrollment_id, "resolved"
    session.add(event)
    session.commit()
    return event.action


class AccountChanged(RuntimeError):
    """This address was disconnected or connected another way while its sync was running: the result is dropped."""

    def __init__(self):
        super().__init__("The email account was changed during the sync.")


def run_sync(session: Session, source_factory, now: datetime | None = None, sorter=None,
             address: str | None = None) -> SyncReport:
    """One full sync (sent, received, calendar) of this connected address, or of the default one. source_factory() returns a MailSource."""
    if not _lock.acquire(blocking=False):
        raise RuntimeError("A sync is already running.")
    try:
        settings = load_settings(address)
        address = settings["address"]
        now = now or utcnow()
        first_window = now - LOOK_BACK
        cursor_out, cursor_in = _parse(settings["cursor"]), _parse(settings["cursor_in"])
        since_out = cursor_out - OVERLAP if cursor_out else first_window
        since_in = cursor_in - OVERLAP if cursor_in else first_window
        read_text = settings["read_reply_text"]
        if read_text and not settings["text_backfill_done"]:
            since_in = min(since_in, first_window)  # once: fetch the text of replies recorded before
        known = contact_addresses(session)
        try:
            with source_factory() as source:
                accounts = source.accounts()
                sent = list(source.sent_since(since_out))
                received = list(source.received_since(since_in, known, read_text))
                just_started = getattr(source, "started_now", False)
                outbox = source.outbox_count() if hasattr(source, "outbox_count") else 0
                cal_since, cal_until = now - calendar_sync.WINDOW_BACK, now + calendar_sync.WINDOW_AHEAD
                meetings = (list(source.meetings_between(cal_since, cal_until, known))
                            if settings["read_calendar"] and settings["calendar_granted"] and hasattr(source, "meetings_between") else None)
            if _account(load_settings(address)) != _account(settings):
                raise AccountChanged()
            report = sync_emails(session, sent + received, sorter=sorter, account=address)
            if meetings is not None:
                # Only treat missing meetings as removed if the calendar really opened (a failed read looks empty).
                read_ok = getattr(source, "last_calendar_read_ok", None)
                report.calendar = calendar_sync.sync_meetings(session, meetings, cal_since, cal_until, now,
                                                              check_removed=read_ok is None or read_ok, account=address)
        except AccountChanged:
            raise
        except Exception as e:
            session.rollback()
            if not isinstance(e, MailUnavailable):
                _log_problem("The sync failed", e)
            save_settings({"last_error": str(e) or type(e).__name__, "last_sync": now.isoformat(),
                           "needs_sign_in": isinstance(e, SignInNeeded)}, address)
            raise
        report.outlook_just_started = just_started
        newest_out = max((e.sent_at for e in sent), default=cursor_out or since_out)
        newest_in = max((e.received_at for e in received), default=cursor_in or since_in)
        newest_out, newest_in = max(newest_out, cursor_out or newest_out), max(newest_in, cursor_in or newest_in)
        if report.failed_at:  # read from there again next time, but not for ever
            retry_from = max(report.failed_at, now - RETRY_FAILED)
            newest_out, newest_in = min(newest_out, retry_from), min(newest_in, retry_from)
        if _account(load_settings(address)) != _account(settings):  # switched meanwhile: these dates aren't about the new one
            raise AccountChanged()
        save_settings({"cursor": newest_out.isoformat(), "cursor_in": newest_in.isoformat(),
                       "last_sync": now.isoformat(), "last_error": None, "needs_sign_in": False,
                       "last_report": report.summary(), "accounts": accounts, "outbox_waiting": outbox,
                       "text_backfill_done": settings["text_backfill_done"] or read_text}, address)
        if report.changed():
            announce("synced")
        return report
    finally:
        _lock.release()


def is_running() -> bool:
    return _lock.locked()


# ---- Background auto-sync -----------------------------------------------------------------------

class _Borrowed:
    """Lends the kept-open Outlook connection to run_sync without closing it afterwards."""

    def __init__(self, source, started_now: bool):
        self.source, self.started_now = source, started_now

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def accounts(self):
        return self.source.accounts()

    def sent_since(self, since):
        return self.source.sent_since(since)

    def received_since(self, since, known_senders=None, read_text=False):
        return self.source.received_since(since, known_senders, read_text)

    def outbox_count(self):
        return self.source.outbox_count() if hasattr(self.source, "outbox_count") else 0

    def __getattr__(self, name):  # meetings_between, last_calendar_read_ok: only if the real source has them
        return getattr(self.source, name)


_wake = threading.Event()
_forced = threading.Event()


def nudge(force: bool = False) -> None:
    """Sync now instead of at the next turn (you came back to the window, or changed the address)."""
    checked = [_parse(a["last_sync"]) for a in connected()]
    if force or any(last is None or utcnow() - last >= NUDGE_GAP for last in checked):
        _forced.set()
        _wake.set()


class _Stop(threading.Event):
    def set(self):
        super().set()
        _wake.set()  # don't sleep through the end of the current pause


def start_background(engine, source_factory, check_every: float = 15.0,
                     first_check: float = 5.0, sorter=None) -> threading.Event:
    """Sync every connected address, one after the other, every 2 minutes and right away after nudge().
    source_factory(address) opens its mailbox. Keeps the connections open: background Outlook quits when nothing holds it, and then never downloads new mail.
    """
    stop = _Stop()

    keepers: dict[str, tuple] = {}     # address -> (open mailbox, opened at, provider)
    retry_at: dict[str, float] = {}    # address -> when to try opening it again
    asked: set[str] = set()            # addresses to check as soon as possible

    def close(address: str) -> None:
        source = keepers.pop(address)[0]
        try:
            source.close()
        except Exception:
            pass

    def check(settings: dict) -> None:
        address = settings["address"]
        last = _parse(settings["last_sync"])
        due = address in asked or last is None or utcnow() - last >= AUTO_INTERVAL
        if is_running() or (address in keepers and not due):
            return
        if address not in keepers:
            if address not in asked and time.monotonic() < retry_at.get(address, 0):
                return
            try:
                keepers[address] = (source_factory(address), time.monotonic(), settings["provider"])
            except Exception as e:
                asked.discard(address)
                retry_at[address] = time.monotonic() + (60 if check_every >= 1 else check_every)
                save_settings({"last_error": str(e), "needs_sign_in": isinstance(e, SignInNeeded)}, address)
                return
        if not due:
            return
        asked.discard(address)
        source, opened_at, _provider = keepers[address]
        just_opened = getattr(source, "started_now", False) and time.monotonic() - opened_at < 90
        try:
            with Session(engine) as session:
                run_sync(session, lambda: _Borrowed(source, just_opened), sorter=sorter, address=address)
        except Exception:  # Outlook may have been closed: reconnect next time
            close(address)

    def loop():
        wait = first_check
        while True:
            _wake.wait(wait)
            _wake.clear()
            if stop.is_set():
                break
            wait = check_every
            live = {a["address"]: a for a in connected()}
            for address in [k for k, (_s, _t, provider) in keepers.items()
                            if k not in live or live[k]["provider"] != provider]:
                close(address)
            if _forced.is_set() and live:
                _forced.clear()
                asked.update(live)
            asked.intersection_update(live)
            for settings in live.values():
                if not stop.is_set():
                    check(settings)
        for address in list(keepers):
            close(address)

    threading.Thread(target=loop, name="email-auto-sync", daemon=True).start()
    return stop


def pending_reviews(session: Session) -> list[MailEvent]:
    return list(session.exec(select(MailEvent).where(MailEvent.status == "needs_review").order_by(MailEvent.mail_at)))


def recent_activity(session: Session, limit: int = 30) -> list[MailEvent]:
    return list(session.exec(select(MailEvent).order_by(MailEvent.mail_at.desc(), MailEvent.id.desc()).limit(limit)))

