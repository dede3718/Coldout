"""Automatic follow-ups: in campaigns where you switched them on, someone who never answered gets the campaign's
next follow-up by itself.

- Only the campaign's own follow-up text goes out, with the contact's details filled in. If Claude would have to
  write a part of it, or there is no text for this follow-up yet, the contact simply waits in "Follow-up due".
- Never to someone who wrote back, in any way Coldout knows of, and never after you discarded or took back one.
- It then takes the same road as every other email (sending.py): a minute to undo, a fresh look in the mailbox
  right before, one every few seconds, never twice.
"""
from datetime import datetime, timedelta

from sqlmodel import Session, select

from app.models import Campaign, Contact, Enrollment, MailEvent, Message, Outgoing, Stage, utcnow
from app.services import drafting, mail_sync, pipeline, sending
from app.services.drafting import DraftError

RECENT = timedelta(minutes=3)   # only start from an up-to-date mailbox
REST = timedelta(minutes=10)    # after sending was stopped, don't try again at once


class _NoClaude:
    """Nothing Claude writes is sent unseen, and nothing is spent while you're away."""

    def available(self):
        return False

    def write(self, *_):
        raise DraftError("Claude would have to write this follow-up.")
    fill = write


def due(session: Session, campaign: Campaign, now: datetime | None = None) -> list[Enrollment]:
    """Who would get a follow-up now if it is (or were) switched on."""
    now = now or utcnow()
    if campaign.archived_at is not None:
        return []
    rows = session.exec(
        select(Enrollment, Contact).join(Contact, Contact.id == Enrollment.contact_id)
        .join(Stage, Stage.id == Enrollment.stage_id)
        .where(Enrollment.campaign_id == campaign.id, Stage.system_role.in_(("contacted", "follow_up")),
               Enrollment.archived_at.is_(None), Contact.archived_at.is_(None)).order_by(Enrollment.id)).all()
    return [e for e, contact in rows if contact.email and e.last_contacted_at is not None
            and e.follow_up_count < campaign.max_follow_ups and pipeline.is_overdue(e, campaign, now)
            and _untouched(session, e, contact)]


def _untouched(session: Session, enrollment: Enrollment, contact: Contact) -> bool:
    """You wrote to them, they never answered, and nothing else is going on with them."""
    if drafting.thread_original_id(session, enrollment) is None:
        return False  # moved by hand: Coldout never saw an email to them
    messages = session.exec(select(Message).where(Message.enrollment_id == enrollment.id)).all()
    last = max(m.sent_at for m in messages if m.direction == "out" and m.status == "sent" and m.sent_at)
    if any(m.direction == "in" for m in messages):
        return False
    # A draft is waiting, or you discarded one since the last email: this one is in your hands.
    if any(m.status in ("draft", "approved") and (m.archived_at is None or m.created_at > last) for m in messages):
        return False
    # A reply Coldout couldn't place, because they're in several campaigns.
    return session.exec(select(MailEvent.id).where(MailEvent.contact_id == contact.id, MailEvent.direction == "in",
                                                   MailEvent.status == "needs_review")).first() is None


def run(session: Session, now: datetime | None = None) -> int:
    """Write and schedule every follow-up that is due. Returns how many."""
    now = now or utcnow()
    settings = mail_sync.load_settings()
    checked = datetime.fromisoformat(settings["last_sync"]) if settings["last_sync"] else None
    if (not sending.can_send() or settings["needs_sign_in"] or settings["last_error"] or checked is None
            or checked < now - RECENT or (sending.stopped_at and now < sending.stopped_at + REST)):
        return 0
    count = 0
    for campaign in session.exec(select(Campaign).where(Campaign.auto_follow_up, Campaign.archived_at.is_(None))).all():
        pipeline.apply_follow_up_rule(session, campaign, now)
        for enrollment in due(session, campaign, now):
            try:
                message = drafting.generate_draft(session, enrollment, _NoClaude())
            except DraftError:
                session.rollback()
                continue
            row = sending.approve(session, message)
            row.auto, row.status, row.batch = True, "scheduled", now.isoformat()
            row.sender, row.send_after, row.updated_at = settings["address"], now + sending.UNDO_TIME, now
            session.add(row)
            session.commit()
            count += 1
    if count:
        mail_sync.nudge(force=True)
    return count
