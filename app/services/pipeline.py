"""Moving contacts through a campaign's pipeline: moves, removals, undo, the follow-up rule, history.

Rules (plain code, no AI):
- Moving someone to the "contacted" stage records today as last_contacted_at. Coming from
  "follow_up" means a follow-up was sent, so follow_up_count goes up by one.
- The follow-up rule moves people who have been in "contacted" for follow_up_days without a reply
  to "follow_up", until max_follow_ups is reached. It is evaluated when a campaign is viewed,
  so it needs no background scheduler and is safe to run repeatedly.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlmodel import Session, select

from app.models import Campaign, Contact, Enrollment, Stage, StageChange, utcnow
from app.services import undo
from app.services.campaigns import ValidationError

SOURCE_LABELS = {"manual": "by you", "rule": "automatically (follow-up rule)", "import": "by import",
                 "ai": "by Jev", "sync": "by email sync"}


def _state(e: Enrollment) -> dict:
    """What an action changes about a contact in a campaign, and so what Undo restores."""
    return {"stage_id": e.stage_id, "stage_entered_at": e.stage_entered_at,
            "last_contacted_at": e.last_contacted_at, "follow_up_count": e.follow_up_count,
            "archived_at": e.archived_at}


def _snapshot(e: Enrollment) -> dict:
    """The state before an action. "after" is filled in once it's done: Undo only applies if that still holds."""
    return {**_state(e), "enrollment_id": e.id, "change_ids": [], "after": None}


# Stages reached only after the contact replied: the conversation continues in Outlook from here.
CONVERSATION_ROLES = ("replied", "your_turn", "their_turn", "agreed", "meeting", "meeting_done", "won", "lost")


def role_stage(session: Session, campaign_id: int, role: str) -> Stage | None:
    return session.exec(
        select(Stage).where(Stage.campaign_id == campaign_id, Stage.system_role == role)
    ).first()


def _apply_move(session: Session, e: Enrollment, from_stage: Stage | None, to: Stage,
                source: str, now: datetime) -> StageChange:
    change = StageChange(enrollment_id=e.id, from_stage_id=e.stage_id, to_stage_id=to.id, source=source,
                         created_at=now, updated_at=now)
    session.add(change)
    if to.system_role == "contacted":
        if from_stage is not None and from_stage.system_role == "follow_up":
            e.follow_up_count += 1
        e.last_contacted_at = now
    e.stage_id = to.id
    e.stage_entered_at = now
    session.add(e)
    return change


def move_enrollments(session: Session, enrollments: list[Enrollment], stage_id: int,
                     source: str = "manual", now: datetime | None = None,
                     commit: bool = True) -> tuple[list[Enrollment], str | None]:
    """Move enrollments (all from one campaign) to a stage. Returns (moved, undo_token).

    commit=False: the caller saves it together with its own changes, or not at all (no undo token then)."""
    now = now or utcnow()
    to = session.get(Stage, stage_id)
    campaign_ids = {e.campaign_id for e in enrollments}
    if to is None or to.archived_at is not None or campaign_ids - {to.campaign_id}:
        raise ValidationError({"stage": "That stage doesn't belong to this campaign."})
    stages = {s.id: s for s in session.exec(select(Stage).where(Stage.campaign_id == to.campaign_id))}
    moved, snapshots, changes = [], [], []
    for e in enrollments:
        if e.stage_id == stage_id or e.archived_at is not None:
            continue
        snapshots.append(_snapshot(e))
        changes.append(_apply_move(session, e, stages.get(e.stage_id), to, source, now))
        moved.append(e)
    session.flush()
    for snap, change in zip(snapshots, changes):
        snap["change_ids"] = [change.id]
    for snap, e in zip(snapshots, moved):
        snap["after"] = _state(e)
    if not commit:
        return moved, None
    session.commit()
    return moved, (undo.register("move", snapshots) if snapshots else None)


def remove_enrollments(session: Session, enrollments: list[Enrollment]) -> str | None:
    snapshots = []
    now = utcnow()
    for e in enrollments:
        if e.archived_at is None:
            snap = _snapshot(e)
            e.archived_at = now
            session.add(e)
            snapshots.append({**snap, "after": _state(e)})
    session.commit()
    return undo.register("remove", snapshots) if snapshots else None


def undo_added(enrollments: list[Enrollment]) -> str | None:
    """Undo token for people just added to a campaign (already saved): undoing takes them out again."""
    now = utcnow()
    snapshots = [{**_snapshot(e), "archived_at": now, "after": _state(e)} for e in enrollments]
    return undo.register("remove", snapshots) if snapshots else None


@dataclass
class UndoResult:
    restored: int = 0
    changed_since: int = 0  # something newer happened to them (a reply, another move): left alone


def apply_undo(session: Session, token: str) -> UndoResult | None:
    """Restore what an action changed. None = the token expired, was used, or isn't a pipeline action."""
    entry = undo.pop(token)
    if entry is None:
        return None
    kind, snapshots = entry
    if kind not in ("move", "remove"):  # e.g. a contact-delete token sent here: not ours to undo
        return None
    result = UndoResult()
    for snap in snapshots:
        e = session.get(Enrollment, snap["enrollment_id"])
        if e is None or _state(e) != snap["after"]:
            result.changed_since += 1
            continue
        result.restored += 1
        old_stage = session.get(Stage, snap["stage_id"])
        keys = ["last_contacted_at", "follow_up_count", "archived_at"]
        if old_stage is not None and old_stage.archived_at is None:  # never back onto a deleted stage
            keys += ["stage_id", "stage_entered_at"]
        for key in keys:
            setattr(e, key, snap[key])
        session.add(e)
        for change_id in snap["change_ids"]:  # the undone move never happened: drop its history entry
            change = session.get(StageChange, change_id)
            if change is not None:
                session.delete(change)
    session.commit()
    return result


# ---- Follow-up rule ------------------------------------------------------------------------

def is_overdue(e: Enrollment, campaign: Campaign, now: datetime) -> bool:
    since = e.last_contacted_at or e.stage_entered_at
    return now - since >= timedelta(days=campaign.follow_up_days)


def apply_follow_up_rule(session: Session, campaign: Campaign, now: datetime | None = None) -> int:
    """Move overdue 'contacted' people to 'follow_up'. Returns how many were moved."""
    now = now or utcnow()
    contacted = role_stage(session, campaign.id, "contacted")
    follow_up = role_stage(session, campaign.id, "follow_up")
    if contacted is None or follow_up is None or campaign.archived_at is not None:
        return 0
    due = [
        e for e, _ in session.exec(
            select(Enrollment, Contact).join(Contact, Contact.id == Enrollment.contact_id)
            .where(Enrollment.campaign_id == campaign.id, Enrollment.stage_id == contacted.id,
                   Enrollment.archived_at.is_(None), Contact.archived_at.is_(None))
        )
        if is_overdue(e, campaign, now) and e.follow_up_count < campaign.max_follow_ups
    ]
    for e in due:
        _apply_move(session, e, contacted, follow_up, "rule", now)
    if due:
        session.commit()
    return len(due)


@dataclass
class PipelineStatus:
    follow_ups_due: int
    exhausted: int  # still no reply after the maximum number of follow-ups
    follow_up_stage: Stage | None
    quiet: int = 0  # you answered, then no reply for follow_up_days ("Waiting on them" for too long)
    quiet_stage: Stage | None = None


def quiet_days(e: Enrollment, stage: Stage, campaign: Campaign, now: datetime) -> int | None:
    """Days without an answer after you replied, once it reaches the campaign's follow-up delay."""
    if stage.system_role != "their_turn":
        return None
    days = (now - e.stage_entered_at).days
    return days if days >= campaign.follow_up_days else None


def pipeline_status(session: Session, campaign: Campaign, now: datetime | None = None) -> PipelineStatus:
    now = now or utcnow()
    contacted = role_stage(session, campaign.id, "contacted")
    follow_up = role_stage(session, campaign.id, "follow_up")
    rows = session.exec(
        select(Enrollment).join(Contact, Contact.id == Enrollment.contact_id)
        .where(Enrollment.campaign_id == campaign.id, Enrollment.archived_at.is_(None),
               Contact.archived_at.is_(None))
    ).all()
    due = sum(1 for e in rows if follow_up and e.stage_id == follow_up.id)
    exhausted = sum(1 for e in rows if contacted and e.stage_id == contacted.id
                    and e.follow_up_count >= campaign.max_follow_ups and is_overdue(e, campaign, now))
    their_turn = role_stage(session, campaign.id, "their_turn")
    quiet = sum(1 for e in rows if their_turn and e.stage_id == their_turn.id
                and quiet_days(e, their_turn, campaign, now) is not None)
    return PipelineStatus(due, exhausted, follow_up, quiet, their_turn)


def card_status(e: Enrollment, stage: Stage, campaign: Campaign, now: datetime | None = None) -> dict:
    """Small facts shown on a card: when contacted, follow-ups sent, whether follow-ups ran out."""
    now = now or utcnow()
    info = {"contacted_at": e.last_contacted_at, "follow_ups": e.follow_up_count,
            "max_follow_ups": campaign.max_follow_ups, "exhausted": False,
            "quiet_days": quiet_days(e, stage, campaign, now)}
    if stage.system_role == "contacted" and e.follow_up_count >= campaign.max_follow_ups \
            and is_overdue(e, campaign, now):
        info["exhausted"] = True
    return info


# ---- History -------------------------------------------------------------------------------

def history(session: Session, enrollment: Enrollment) -> list[dict]:
    stages = {s.id: s for s in session.exec(select(Stage).where(Stage.campaign_id == enrollment.campaign_id))}
    changes = session.exec(
        select(StageChange).where(StageChange.enrollment_id == enrollment.id)
        .order_by(StageChange.id.desc())  # entry order: robust even when a move is backdated (e.g. a sent email found later)
    ).all()
    events = []
    for c in changes:
        to = stages.get(c.to_stage_id)
        frm = stages.get(c.from_stage_id) if c.from_stage_id else None
        events.append({
            "at": c.created_at, "to": to, "from": frm,
            "text": f"Added to the campaign in “{to.name}”" if frm is None
                    else f"Moved from “{frm.name}” to “{to.name}”",
            "by": SOURCE_LABELS.get(c.source, c.source),
        })
    return events
