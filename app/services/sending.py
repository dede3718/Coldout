"""Sending the emails you approved in the review.

    approve -> (you press Send) -> scheduled -> one minute to undo -> sending -> sent

- Only emails you approved one by one in the review are ever sent, exactly as you saw them.
- Before the first one goes out, Coldout checks your mailbox. Whoever replied or changed meanwhile is held back.
- They go out one at a time with a pause in between, like a person would, never the same one twice: if Coldout
  can't tell whether an email left (the connection dropped at that moment), it stops and asks you.
- The email sync then sees them in your Sent folder and moves people along, as for emails you send yourself.
"""
import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import update
from sqlmodel import Session, select

from app.models import Contact, Campaign, Enrollment, Message, Outgoing, Stage, utcnow
from app.services import drafting, mail_sync, mailbox
from app.services.contacts import display_name
from app.services.outlook import MailUnavailable, MaybeSent, RefusedEmail

UNDO_TIME = timedelta(seconds=60)
PAUSE = 10.0                          # seconds between two emails
CHECK_PATIENCE = timedelta(minutes=5)  # how long to wait for a successful mailbox check before giving up
ACTIVE = ("scheduled", "sending")
log = logging.getLogger("coldout.sending")
_wake = threading.Event()


class SendError(Exception):
    """Shown to the user."""


@dataclass
class Email:
    to: str
    subject: str
    body: str
    original_id: str | None = None  # Message-ID of the email this answers or follows up on
    answers_them: bool = False      # that email came from them (a reply), not from you (a follow-up)


def can_send() -> bool:
    """Coldout knows which address to send from. Without one, emails are opened in your mail app instead."""
    settings = mail_sync.load_settings()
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
    message = session.get(Message, row.message_id)
    if message.status == "approved":
        message.status = "draft"
        session.add(message)
    session.delete(row)
    session.commit()


# ---- Sending and undoing -----------------------------------------------------------------------------

def send_approved(session: Session, campaign_id: int, now: datetime | None = None) -> int:
    """Start the undo time for every approved email in this campaign. Returns how many."""
    settings = mail_sync.load_settings()
    if not settings["enabled"] or not settings["address"]:
        raise SendError("Choose the address to send from first, in Settings.")
    if settings["needs_sign_in"]:
        raise SendError("Sign in to your email account again in Settings first.")
    now = now or utcnow()
    count = session.execute(update(Outgoing).where(Outgoing.campaign_id == campaign_id, Outgoing.status == "approved").values(
        status="scheduled", batch=now.isoformat(), send_after=now + UNDO_TIME, error="",
        sender=settings["address"], updated_at=now)).rowcount
    session.commit()
    mail_sync.nudge(force=True)  # look for replies before anything goes out
    _wake.set()
    return count


def stop(session: Session, campaign_id: int | None = None, reason: str = "") -> int:
    """Undo: whatever hasn't left stays approved. Returns how many were stopped."""
    where = [Outgoing.status == "scheduled"] + ([Outgoing.campaign_id == campaign_id] if campaign_id else [])
    count = session.execute(update(Outgoing).where(*where).values(
        status="approved", send_after=None, error=reason, updated_at=utcnow())).rowcount
    session.commit()
    return count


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
            out.total += 1
            out.sent += row.status == "sent"
    out.seconds = max(0, out.seconds)
    return out


def busy(engine) -> bool:
    """Emails you told Coldout to send are still going out: closing the window mustn't stop that."""
    with Session(engine) as session:
        return session.exec(select(Outgoing.id).where(Outgoing.status.in_(ACTIVE))).first() is not None


# ---- The sender (one thread, so emails never overlap) ---------------------------------------------------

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
    if (contact.email or "").lower() != row.recipient.lower():
        return "Their email address changed since you approved this."
    news = session.exec(select(Message.id).where(Message.enrollment_id == enrollment.id, Message.direction == "in",
                                                 Message.created_at > row.created_at)).first()
    if news is not None:
        return "They wrote to you since you approved this."
    if session.get(Stage, enrollment.stage_id).system_role == "lost" or not drafting.draft_fits(session, enrollment, message):
        return "Something changed with them since you approved this."
    return None


def _email(session: Session, row: Outgoing) -> Email:
    message = session.get(Message, row.message_id)
    enrollment = session.get(Enrollment, row.enrollment_id)
    mode = drafting.draft_mode(session, enrollment)
    original = (drafting.latest_received_id(session, enrollment) if mode == "reply"
                else drafting.thread_original_id(session, enrollment) if mode == "follow_up" else None)
    return Email(row.recipient, message.subject, message.body, original, mode == "reply")


def _finish(session: Session, row: Outgoing, status: str, error: str = "") -> None:
    row.status, row.error = status, error
    if status == "sent":
        row.sent_at = utcnow()
    session.add(row)
    session.commit()


def send_next(session: Session, deliver, now: datetime | None = None) -> bool:
    """Send the next email whose undo time is over. Returns False when there is nothing to do right now."""
    now = now or utcnow()
    row = session.exec(select(Outgoing).where(Outgoing.status == "scheduled", Outgoing.send_after <= now)
                       .order_by(Outgoing.send_after, Outgoing.id)).first()
    if row is None:
        return False
    settings = mail_sync.load_settings()
    if not settings["enabled"] or settings["address"] != row.sender:
        stop(session, reason="Stopped: the email account changed.")
        return False
    checked = datetime.fromisoformat(settings["last_sync"]) if settings["last_sync"] else None
    asked = row.send_after - UNDO_TIME
    if settings["last_error"] or checked is None or checked < asked:  # not up to date with their replies
        if now - row.send_after > CHECK_PATIENCE:
            stop(session, reason="Stopped: Coldout couldn't check your mailbox for new replies first. "
                                 f"{settings['last_error'] or ''}".strip())
        return False
    problem = _problem_with(session, row)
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
        stop(session, reason="Stopped, because Coldout isn't sure whether the last email was sent.")
    except MailUnavailable as e:  # certainly not sent, and the next ones would fail too
        _finish(session, row, "approved", f"Stopped: {e}")
        stop(session, reason=f"Stopped: {e}")
    except Exception as e:
        log.error("Sending failed unexpectedly: %s", type(e).__name__)
        _finish(session, row, "unsure", "Something unexpected happened while sending.")
        stop(session, reason="Stopped after an unexpected problem.")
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


def start_background(engine, deliver=mailbox.send, pause: float = PAUSE, check_every: float = 1.0) -> threading.Event:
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
