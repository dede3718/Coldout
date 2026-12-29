"""Sending the emails you approved in the review.

    draft -> approved -> (you press Send) -> scheduled -> one minute to undo -> sending -> sent

- Only emails you approved are sent, exactly as written: one by one in the review, or all drafts at once. The
  one exception is a campaign where you switched on automatic follow-ups (auto_follow_ups.py).
- Before the first one goes out, Coldout checks your mailbox. Whoever replied or changed meanwhile is held back.
- They go out one at a time with a pause in between, like a person would, never the same one twice: if Coldout
  can't tell whether an email left (the connection dropped at that moment), it stops and asks you.
- The email sync then sees them in your Sent folder and moves people along, as for emails you send yourself.
"""
import logging
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import func, update
from sqlmodel import Session, select

from app.models import AiCall, Contact, Campaign, Enrollment, MailEvent, Message, Outgoing, Stage, utcnow
from app.services import draft_jobs, drafting, mail_sync, mailbox
from app.services.contacts import display_name
from app.services.outlook import MailUnavailable, MaybeSent, RefusedEmail

UNDO_TIME = timedelta(seconds=60)
PAUSE = 10.0                          # seconds between two emails
FRESH = timedelta(minutes=5)           # an email only goes out if the mailbox was checked for replies this recently
CHECK_PATIENCE = timedelta(minutes=5)  # how long to wait for a successful mailbox check before giving up
ACTIVE = ("scheduled", "sending")
log = logging.getLogger("coldout.sending")
_wake = threading.Event()
stopped_at: datetime | None = None    # when Coldout itself last stopped the sending
_BRACKET = re.compile(r"\[[^\[\]\n]+\]")


class SendError(Exception):
    """Shown to the user."""


@dataclass
class Email:
    to: str
    subject: str
    body: str
    original_id: str | None = None  # Message-ID of the email this answers or follows up on
    answers_them: bool = False      # that email came from them (a reply), not from you (a follow-up)
    sender: str | None = None       # which of your addresses it goes out from


def can_send(campaign: Campaign | None = None) -> bool:
    """The address this campaign (or the default one) sends from is connected. Without one, emails are opened in
    your mail app instead."""
    settings = mail_sync.campaign_settings(campaign) if campaign else mail_sync.load_settings()
    return bool(settings["enabled"] and settings["address"])


def can_send_to(session: Session, enrollment: Enrollment) -> bool:
    """The same for one contact: a conversation stays on its address (see mail_sync.contact_settings)."""
    settings = mail_sync.contact_settings(session, enrollment)
    return bool(settings["enabled"] and settings["address"])


# ---- Approving -------------------------------------------------------------------------------------

def entry(session: Session, message_id: int) -> Outgoing | None:
    return session.exec(select(Outgoing).where(Outgoing.message_id == message_id)).first()


def approve(session: Session, message: Message) -> Outgoing:
    """This email, as it is now, may be sent to this person."""
    enrollment = session.get(Enrollment, message.enrollment_id)
    contact = session.get(Contact, enrollment.contact_id)
    if not contact.email:
        raise SendError("This contact has no email address.")
    if not message.subject.strip() or not message.body.strip():
        raise SendError("The email needs a subject and a text before you can approve it.")
    if message.status != "draft" or entry(session, message.id) is not None:
        raise SendError("This email was already used or approved.")
    message.status = "approved"
    row = Outgoing(message_id=message.id, enrollment_id=enrollment.id, campaign_id=enrollment.campaign_id,
                   recipient=contact.email)
    session.add(message)
    session.add(row)
    session.commit()
    return row


def take_back(session: Session, row: Outgoing) -> None:
    """Back to being a draft, as long as it isn't on its way."""
    changed = session.execute(update(Outgoing).where(
        Outgoing.id == row.id, Outgoing.status.in_(("approved", "scheduled", "held"))).values(status="approved"))
    if not changed.rowcount:
        session.rollback()
        raise SendError("Too late: this email is already on its way.")
    _to_draft(session, row)
    session.commit()


def _check_brackets(message: Message) -> None:
    if _BRACKET.search(f"{message.subject}\n{message.body}"):
        raise SendError("There is still a [bracket] in this email. Fill it in or remove it first.")


def approve_all(session: Session, campaign_id: int) -> int:
    """Approve every draft waiting in the review, read or not. Returns how many were left out: no address,
    no text, or a [bracket] nobody filled in."""
    left_out = 0
    for draft in draft_jobs.drafts_to_review(session, campaign_id):
        try:
            _check_brackets(draft)
            approve(session, draft)
        except SendError:
            left_out += 1
    return left_out


# ---- Sending and undoing -----------------------------------------------------------------------------

def check_ready(session: Session, campaign_id: int, enrollment: Enrollment | None = None) -> dict:
    """The settings of the address this campaign sends from (to this contact), if that works right now."""
    campaign = session.get(Campaign, campaign_id)
    usual = mail_sync.campaign_settings(campaign)
    settings = mail_sync.contact_settings(session, enrollment) if enrollment else usual
    if settings["address"] != usual["address"] and not settings["enabled"]:
        raise SendError(f"Your conversation with them is on {settings['address']}, which isn't connected any more. "
                        "Connect it again in Settings to continue it.")
    if campaign.send_from and not settings["enabled"]:
        raise SendError(f"{campaign.send_from} isn't connected any more. Connect it again in Settings, or choose "
                        "another address for this campaign.")
    if not settings["enabled"] or not settings["address"]:
        raise SendError("Choose the address to send from first, in Settings.")
    if settings["needs_sign_in"]:
        raise SendError(f"Sign in to {settings['address']} again in Settings first.")
    return settings


def _senders(session: Session, campaign_id: int, enrollment_ids: list[int]) -> dict[int, dict | SendError]:
    """Per contact, the settings of the address their email goes out from, or why it can't. Raises SendError if
    none of them can."""
    if not enrollment_ids:
        check_ready(session, campaign_id)
    found = {}
    for enrollment_id in enrollment_ids:
        try:
            found[enrollment_id] = check_ready(session, campaign_id, session.get(Enrollment, enrollment_id))
        except SendError as e:
            found[enrollment_id] = e
    if found and all(isinstance(f, SendError) for f in found.values()):
        raise next(iter(found.values()))
    return found


def send_all(session: Session, campaign_id: int, now: datetime | None = None) -> tuple[int, int]:
    """One press for every draft. Returns (how many go out, how many were left out)."""
    drafts = draft_jobs.drafts_to_review(session, campaign_id)
    _senders(session, campaign_id, [d.enrollment_id for d in drafts])  # before approving anything
    left_out = approve_all(session, campaign_id)
    return send_approved(session, campaign_id, now), left_out


def send_one(session: Session, message: Message, now: datetime | None = None) -> Outgoing:
    """Send just this draft, after the usual time to undo. It joins the emails already on their way in this
    campaign, so they're counted together. Raises SendError, and it stays a draft, if it can't go out."""
    enrollment = session.get(Enrollment, message.enrollment_id)
    settings = check_ready(session, enrollment.campaign_id, enrollment)
    _check_brackets(message)
    now = now or utcnow()
    row = approve(session, message)
    row.batch = session.exec(select(Outgoing.batch).where(
        Outgoing.campaign_id == row.campaign_id, Outgoing.status.in_(ACTIVE)).order_by(Outgoing.batch.desc())
        ).first() or now.isoformat()
    row.status, row.sender, row.send_after, row.updated_at = "scheduled", settings["address"], now + UNDO_TIME, now
    session.add(row)
    session.commit()
    mail_sync.nudge(force=True)
    _wake.set()
    return row


def send_approved(session: Session, campaign_id: int, now: datetime | None = None) -> int:
    """Start the undo time for every approved email in this campaign. Returns how many. Those whose address isn't
    connected stay ready to send, with the reason shown."""
    now = now or utcnow()
    rows = session.exec(select(Outgoing).where(Outgoing.campaign_id == campaign_id, Outgoing.status == "approved")).all()
    senders = _senders(session, campaign_id, [r.enrollment_id for r in rows])
    count = 0
    for row in rows:
        settings = senders[row.enrollment_id]
        values = ({"error": str(settings)} if isinstance(settings, SendError) else
                  {"status": "scheduled", "batch": now.isoformat(), "send_after": now + UNDO_TIME, "error": "",
                   "sender": settings["address"]})
        changed = session.execute(update(Outgoing).where(Outgoing.id == row.id, Outgoing.status == "approved").values(
            updated_at=now, **values)).rowcount
        count += changed if "status" in values else 0
    session.commit()
    mail_sync.nudge(force=True)  # look for replies before anything goes out
    _wake.set()
    return count


def stop(session: Session, campaign_id: int | None = None, reason: str = "", sender: str | None = None) -> int:
    """Stop whatever hasn't left, of one campaign or from one address if given. Returns how many were stopped.

    Undo (no reason): they are drafts again. With a reason it's Coldout that stops: they stay ready to send, with
    the reason shown, but automatic follow-ups are dropped, and written again once sending works."""
    global stopped_at
    if reason:
        stopped_at = utcnow()
    where = [Outgoing.status == "scheduled"] + ([Outgoing.campaign_id == campaign_id] if campaign_id else []) \
        + ([Outgoing.sender == sender] if sender is not None else [])
    count = 0
    for row in session.exec(select(Outgoing).where(*where)).all():
        if not session.execute(update(Outgoing).where(Outgoing.id == row.id, Outgoing.status == "scheduled").values(
                status="approved", send_after=None, error=reason, updated_at=utcnow())).rowcount:
            continue  # it just left
        count += 1
        session.refresh(row)
        if not reason:
            _to_draft(session, row)
        elif row.auto:
            _drop(session, row)
    session.commit()
    return count


def _to_draft(session: Session, row: Outgoing) -> None:
    message = session.get(Message, row.message_id)
    if message.status == "approved":
        message.status = "draft"
        session.add(message)
    session.delete(row)


def _drop(session: Session, row: Outgoing) -> None:
    """An automatic follow-up that hasn't left: as if it had never been written."""
    message = session.get(Message, row.message_id)
    for call in session.exec(select(AiCall).where(AiCall.message_id == row.message_id)).all():
        session.delete(call)
    session.delete(row)
    session.flush()
    session.delete(message)
    session.flush()


def settle(session: Session, row: Outgoing, was_sent: bool) -> None:
    """You checked your Sent folder for an email Coldout wasn't sure about."""
    if row.status != "unsure":
        raise SendError("This email isn't waiting for an answer any more.")
    if was_sent:
        row.status, row.sent_at, row.error = "sent", utcnow(), ""
    else:
        row.status, row.error = "approved", ""
    session.add(row)
    session.commit()


@dataclass
class View:
    approved: int = 0
    scheduled: int = 0
    sending: int = 0
    sent: int = 0          # in the latest batch
    total: int = 0         # in the latest batch
    seconds: int = 0       # left to undo
    error: str = ""
    senders: list[str] = field(default_factory=list)  # in the latest batch
    problems: list[tuple[Outgoing, str]] = field(default_factory=list)
    waiting: list[tuple[Outgoing, str, Message]] = field(default_factory=list)

    @property
    def active(self) -> bool:
        return bool(self.scheduled or self.sending)


def view(session: Session, campaign_id: int, now: datetime | None = None) -> View:
    now = now or utcnow()
    rows = session.exec(select(Outgoing, Message, Contact).join(Message, Message.id == Outgoing.message_id)
                        .join(Enrollment, Enrollment.id == Outgoing.enrollment_id)
                        .join(Contact, Contact.id == Enrollment.contact_id)
                        .where(Outgoing.campaign_id == campaign_id).order_by(Outgoing.id)).all()
    out = View()
    latest = max((r.batch for r, _, _ in rows if r.batch and r.status in (*ACTIVE, "sent", "unsure", "held")), default="")
    for row, message, contact in rows:
        if row.status == "approved":
            out.approved += 1
            out.error = out.error or row.error
            out.waiting.append((row, display_name(contact), message))
        elif row.status in ("held", "unsure"):
            out.problems.append((row, display_name(contact)))
        elif row.status == "scheduled":
            out.scheduled += 1
            out.seconds = max(out.seconds, int((row.send_after - now).total_seconds()) + 1)
        elif row.status == "sending":
            out.sending += 1
        if latest and row.batch == latest and row.status != "approved":
            out.senders = sorted({*out.senders, row.sender})
            out.total += 1
            out.sent += row.status == "sent"
    out.seconds = max(0, out.seconds)
    return out


def busy(engine) -> bool:
    """Emails you told Coldout to send are still going out: closing the window mustn't stop that."""
    with Session(engine) as session:
        return session.exec(select(Outgoing.id).where(Outgoing.status.in_(ACTIVE))).first() is not None


# ---- The sender (one thread, so emails never overlap) ---------------------------------------------------

def wrote_back(session: Session, enrollment: Enrollment) -> bool:
    """Any real email from them since your first one in this campaign, even about another campaign or one Coldout
    couldn't place. Out-of-office replies don't count. Used before follow-ups nobody looks at."""
    messages = session.exec(select(Message).where(Message.enrollment_id == enrollment.id)).all()
    first = min((m.sent_at for m in messages if m.direction == "out" and m.status == "sent" and m.sent_at), default=None)
    return any(m.direction == "in" for m in messages) or first is None or session.exec(
        select(MailEvent.id).where(MailEvent.contact_id == enrollment.contact_id, MailEvent.direction == "in",
                                   MailEvent.status != "auto_reply", MailEvent.mail_at > first)).first() is not None


def _problem_with(session: Session, row: Outgoing) -> str | None:
    """Why this approved email shouldn't go out after all."""
    message = session.get(Message, row.message_id)
    enrollment = session.get(Enrollment, row.enrollment_id)
    contact = session.get(Contact, enrollment.contact_id)
    campaign = session.get(Campaign, enrollment.campaign_id)
    if message.archived_at is not None or message.status != "approved":
        return "This email was already sent or discarded."
    if enrollment.archived_at is not None or contact.archived_at is not None or campaign.archived_at is not None:
        return "They're no longer in this campaign."
    if row.auto and not campaign.auto_follow_up:
        return "Automatic follow-ups were switched off."
    if row.auto and wrote_back(session, enrollment):
        return "They wrote to you."
    if (contact.email or "").lower() != row.recipient.lower():
        return "Their email address changed since you approved this."
    news = session.exec(select(Message.id).where(Message.enrollment_id == enrollment.id, Message.direction == "in",
                                                 Message.created_at > row.created_at)).first()
    if news is not None:
        return "They wrote to you since you approved this."
    if session.get(Stage, enrollment.stage_id).system_role == "lost" or not drafting.draft_fits(session, enrollment, message):
        return "Something changed with them since you approved this."
    if (drafting.conversation_email(session, enrollment) is not None
            and mail_sync.contact_settings(session, enrollment)["address"] != row.sender):
        return "Your conversation with them moved to another of your addresses since you approved this."
    return None


def _email(session: Session, row: Outgoing) -> Email:
    message = session.get(Message, row.message_id)
    enrollment = session.get(Enrollment, row.enrollment_id)
    direction, original = drafting.conversation_email(session, enrollment) or (None, None)
    answers_them = drafting.draft_mode(session, enrollment) == "reply"
    return Email(row.recipient, message.subject, message.body, original, answers_them, row.sender)


def _finish(session: Session, row: Outgoing, status: str, error: str = "") -> None:
    row.status, row.error = status, error
    if status == "sent":
        row.sent_at = utcnow()
    session.add(row)
    session.commit()


def send_next(session: Session, deliver, now: datetime | None = None) -> bool:
    """Send the next email whose undo time is over. Returns False when there is nothing to do right now."""
    now = now or utcnow()
    due = [Outgoing.status == "scheduled", Outgoing.send_after <= now]
    first = func.min(Outgoing.send_after)
    senders = session.exec(select(Outgoing.sender).where(*due).group_by(Outgoing.sender).order_by(first)).all()
    # An address that has to wait (offline, signed out) doesn't hold up the others.
    return any(_send_next_from(session, sender, due, deliver, now) for sender in senders)


def _send_next_from(session: Session, sender: str, due: list, deliver, now: datetime) -> bool:
    row = session.exec(select(Outgoing).where(*due, Outgoing.sender == sender)
                       .order_by(Outgoing.send_after, Outgoing.id)).first()
    settings = mail_sync.load_settings(sender)
    if not settings["enabled"]:
        stop(session, reason=f"Stopped: {sender} isn't connected any more.", sender=sender)
        return False
    checked = datetime.fromisoformat(settings["last_sync"]) if settings["last_sync"] else None
    asked = max(row.send_after - UNDO_TIME, now - FRESH)
    if settings["last_error"] or checked is None or checked < asked:  # not up to date with their replies
        mail_sync.nudge()
        if now - max(row.send_after, (checked or row.send_after) + FRESH) > CHECK_PATIENCE:
            stop(session, reason="Stopped: Coldout couldn't check your mailbox for new replies first. "
                                 f"{settings['last_error'] or ''}".strip(), sender=sender)
        return False
    problem = _problem_with(session, row)
    if problem and row.auto:  # they answered meanwhile, for example: nothing to tell
        _drop(session, row)
        session.commit()
        return True
    if problem:
        _finish(session, row, "held", problem)
        return True
    email = _email(session, row)
    # Claim it: from here Undo can't touch it, and nothing else can send it.
    claimed = session.execute(update(Outgoing).where(Outgoing.id == row.id, Outgoing.status == "scheduled")
                              .values(status="sending", updated_at=now)).rowcount
    session.commit()
    if not claimed:
        return True
    session.refresh(row)
    try:
        deliver(email)
    except RefusedEmail as e:  # only this one is the problem
        _finish(session, row, "held", str(e))
    except MaybeSent as e:
        _finish(session, row, "unsure", str(e))
        stop(session, reason="Stopped, because Coldout isn't sure whether the last email was sent.",
             sender=sender)
    except MailUnavailable as e:  # certainly not sent, and the next ones would fail too
        _finish(session, row, "scheduled")
        stop(session, reason=f"Stopped: {e}", sender=sender)
    except Exception as e:
        log.error("Sending failed unexpectedly: %s", type(e).__name__)
        _finish(session, row, "unsure", "Something unexpected happened while sending.")
        stop(session, reason="Stopped after an unexpected problem.", sender=sender)
    else:
        _finish(session, row, "sent")
    return True


def recover(session: Session) -> None:
    """At start: an email that was being sent when Coldout stopped may or may not have left. And nothing goes
    out by itself just because you opened Coldout: what was still scheduled waits for you to press Send again."""
    session.execute(update(Outgoing).where(Outgoing.status == "sending").values(
        status="unsure", error="Coldout stopped while sending this."))
    session.commit()
    stop(session, reason="Coldout was closed before these went out.")
    global stopped_at
    stopped_at = None


def start_background(engine, deliver=mailbox.send, pause: float = PAUSE, check_every: float = 1.0) -> threading.Event:
    from app.services import auto_follow_ups  # it uses this module
    done = threading.Event()
    with Session(engine) as session:
        recover(session)

    def loop():
        sent_some = False
        while not done.is_set():
            worked = False
            try:
                with Session(engine) as session:
                    worked = send_next(session, deliver)
                    waiting = session.exec(select(Outgoing.id).where(Outgoing.status == "scheduled")).first() is not None
            except Exception as e:
                log.error("The sender had a problem: %s", type(e).__name__)
                waiting = True
            if sent_some and not waiting:
                mail_sync.nudge(force=True)  # find them in the Sent folder and move people along
                sent_some = False
            sent_some = sent_some or worked
            if worked:
                done.wait(pause)
            elif waiting:
                done.wait(check_every)
            else:
                try:
                    with Session(engine) as session:
                        if auto_follow_ups.run(session):
                            continue
                except Exception as e:
                    log.error("Automatic follow-ups had a problem: %s", type(e).__name__)
                _wake.wait(30)
                _wake.clear()

    threading.Thread(target=loop, name="email-sender", daemon=True).start()
    return done


# ---- For the sync --------------------------------------------------------------------------------------

def campaign_of(session: Session, contact: Contact, subject: str, at: datetime) -> tuple[Enrollment, Stage] | None:
    """Which campaign an email in the Sent folder belongs to, when Coldout sent it itself: no need to ask."""
    rows = session.exec(
        select(Outgoing, Message).join(Message, Message.id == Outgoing.message_id)
        .where(Outgoing.recipient == contact.email, Outgoing.status.in_(("sending", "sent", "unsure")),
               Message.status == "approved")).all()
    for row, message in rows:
        # The answer or follow-up may carry the subject of the conversation instead of the draft's.
        same = drafting.subject_key(message.subject).removeprefix("re: ") == drafting.subject_key(subject).removeprefix("re: ")
        if (same or len(rows) == 1) and at >= row.created_at:
            enrollment = session.get(Enrollment, row.enrollment_id)
            if enrollment.archived_at is None:
                return enrollment, session.get(Stage, enrollment.stage_id)
    return None


def seen_in_sent(session: Session, message: Message) -> None:
    """The sync found this email in the Sent folder: it certainly left."""
    row = entry(session, message.id)
    if row is not None and row.status in ("sending", "unsure"):
        row.status, row.error, row.sent_at = "sent", "", row.sent_at or message.sent_at
        session.add(row)
