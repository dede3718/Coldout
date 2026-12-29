"""Meetings with contacts from the Outlook calendar -> pipeline stages (plain code, no AI).

- A meeting with a contact appears          -> "Interview/Call scheduled"
- Their last planned meeting has ended      -> "Call done" (sales) or the good outcome ("Interview done")
- The meeting is cancelled or removed       -> back to "Scheduling"
- The meeting is moved to another time      -> the new time is shown, nothing else changes
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlmodel import Session, select

from app.models import Campaign, Contact, Enrollment, Meeting, Stage, utcnow
from app.services import pipeline

WINDOW_BACK = timedelta(days=30)
WINDOW_AHEAD = timedelta(days=180)
# Stages from which a meeting moves someone to "scheduled", most advanced first (used to pick the campaign
# when a contact is in several).
PRE_MEETING = ("meeting", "agreed", "their_turn", "your_turn", "replied", "follow_up", "contacted", "new")


@dataclass
class CalendarReport:
    found: int = 0
    done: int = 0
    cancelled: int = 0
    names: list[str] = field(default_factory=list)
    seen: set[str] = field(default_factory=set)  # Meeting.external_id of every meeting in the calendar

    def parts(self) -> list[str]:
        out = []
        if self.found:
            out.append(f"{self.found} meeting{'s' if self.found != 1 else ''} found in your calendar")
        if self.done:
            out.append(f"{self.done} meeting{'s' if self.done != 1 else ''} done")
        if self.cancelled:
            out.append(f"{self.cancelled} meeting{'s' if self.cancelled != 1 else ''} cancelled")
        return out


def _candidates(session: Session, contact: Contact, start: datetime) -> list[tuple[Enrollment, Stage]]:
    """Campaigns this meeting can belong to. Like emails, meetings from before they joined don't count."""
    rows = session.exec(
        select(Enrollment, Stage).join(Stage, Stage.id == Enrollment.stage_id)
        .join(Campaign, Campaign.id == Enrollment.campaign_id)
        .where(Enrollment.contact_id == contact.id, Enrollment.archived_at.is_(None), Campaign.archived_at.is_(None))
    ).all()
    usable = [(e, s) for e, s in rows if s.system_role in PRE_MEETING and start >= e.created_at
              and pipeline.role_stage(session, e.campaign_id, "meeting") is not None]
    return sorted(usable, key=lambda es: (PRE_MEETING.index(es[1].system_role), -es[0].id))


def _move(session: Session, enrollment: Enrollment, role: str, source: str, now: datetime) -> Stage | None:
    target = pipeline.role_stage(session, enrollment.campaign_id, role)
    if target is not None and enrollment.stage_id != target.id:
        pipeline.move_enrollments(session, [enrollment], target.id, source=source, now=now)
    return target


def _move_to_done(session: Session, enrollment: Enrollment, now: datetime) -> None:
    if _move(session, enrollment, "meeting_done", "rule", now) is None:
        _move(session, enrollment, "won", "rule", now)


def _undo_scheduled(session: Session, row: Meeting, status: str, now: datetime) -> None:
    """Cancelled or removed: back to Scheduling, unless another meeting with them is still planned, or an
    earlier one took place while they were waiting for this one (then they're done)."""
    row.status = status
    session.add(row)
    enrollment = session.get(Enrollment, row.enrollment_id) if row.enrollment_id else None
    if enrollment is None:
        return
    stage = session.get(Stage, enrollment.stage_id)
    other = session.exec(select(Meeting).where(Meeting.enrollment_id == enrollment.id, Meeting.id != row.id,
                                               Meeting.status == "scheduled")).first()
    if stage.system_role == "meeting" and other is None:
        took_place = session.exec(select(Meeting).where(
            Meeting.enrollment_id == enrollment.id, Meeting.status == "done",
            Meeting.end_at >= enrollment.stage_entered_at)).first()
        if took_place is not None:
            _move_to_done(session, enrollment, now)
        elif _move(session, enrollment, "agreed", "sync", now) is None:
            _move(session, enrollment, "replied", "sync", now)


def sync_meetings(session: Session, meetings, since: datetime, until: datetime,
                  now: datetime | None = None, check_removed: bool = True,
                  keep: set[str] = frozenset()) -> CalendarReport:
    """keep: meetings from the calendar of an address used before. Not being in this calendar means nothing."""
    now = now or utcnow()
    report = CalendarReport()
    contacts = {c.email: c for c in session.exec(select(Contact).where(Contact.archived_at.is_(None))) if c.email}
    seen = report.seen
    for m in meetings:
        for address in m.attendees:
            contact = contacts.get(address)
            if contact is None:
                continue
            key = f"{m.external_id}|{contact.id}"
            seen.add(key)
            row = session.exec(select(Meeting).where(Meeting.external_id == key)).first()
            if m.cancelled:
                if row is not None and row.status == "scheduled":
                    _undo_scheduled(session, row, "cancelled", now)
                    report.cancelled += 1
                session.commit()
                continue
            if row is None:
                picked = _candidates(session, contact, m.start)
                enrollment = picked[0][0] if picked else None
                row = Meeting(external_id=key, contact_id=contact.id, start_at=m.start, end_at=m.end,
                              subject=m.subject, enrollment_id=enrollment.id if enrollment else None)
                session.add(row)
                if enrollment is not None:
                    _move(session, enrollment, "meeting", "sync", now)
                report.found += 1
                report.names.append(contact.first_name or contact.email)
            else:  # moved to another time, renamed, or put back after being cancelled
                row.start_at, row.end_at, row.subject = m.start, m.end, m.subject
                if row.status in ("cancelled", "gone"):
                    row.status = "scheduled"
                    if row.enrollment_id:
                        _move(session, session.get(Enrollment, row.enrollment_id), "meeting", "sync", now)
                session.add(row)
            session.commit()
    # Planned meetings that disappeared from the calendar (only within the window we looked at).
    for row in (session.exec(select(Meeting).where(Meeting.status == "scheduled")).all() if check_removed else []):
        if row.external_id not in seen and row.external_id not in keep and since <= row.start_at <= until and row.start_at > now:
            _undo_scheduled(session, row, "gone", now)
            report.cancelled += 1
    session.commit()
    report.done = apply_meetings_done(session, now)
    return report


def apply_meetings_done(session: Session, now: datetime | None = None) -> int:
    """Meetings that have ended: "Call done" if the campaign has it, otherwise the good outcome.
    Someone with another meeting still planned stays in "scheduled"."""
    now = now or utcnow()
    count = 0
    for row in session.exec(select(Meeting).where(Meeting.status == "scheduled", Meeting.end_at <= now)).all():
        row.status = "done"
        session.add(row)
        count += 1
        enrollment = session.get(Enrollment, row.enrollment_id) if row.enrollment_id else None
        if enrollment is not None and enrollment.archived_at is None:
            stage = session.get(Stage, enrollment.stage_id)
            planned = session.exec(select(Meeting).where(
                Meeting.enrollment_id == enrollment.id, Meeting.status == "scheduled", Meeting.end_at > now)).first()
            if stage.system_role == "meeting" and planned is None:
                _move_to_done(session, enrollment, now)
    if count:
        session.commit()
    return count


def meetings_for(session: Session, enrollment_id: int) -> list[Meeting]:
    return list(session.exec(select(Meeting).where(Meeting.enrollment_id == enrollment_id)
                             .order_by(Meeting.start_at.desc())))


def next_meetings(session: Session, campaign_id: int) -> dict[int, datetime]:
    """Upcoming meeting per enrollment, for the campaign list."""
    rows = session.exec(
        select(Meeting).join(Enrollment, Enrollment.id == Meeting.enrollment_id)
        .where(Enrollment.campaign_id == campaign_id, Meeting.status == "scheduled").order_by(Meeting.start_at)
    ).all()
    out: dict[int, datetime] = {}
    for row in rows:
        out.setdefault(row.enrollment_id, row.start_at)
    return out
