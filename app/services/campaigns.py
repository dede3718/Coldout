"""Campaign and stage business rules, kept out of the routes so they are easy to test."""
from dataclasses import dataclass, field

from sqlmodel import Session, func, select

from app.config import MODEL_CHOICES, STAGE_COLORS
from app.models import STAGE_KINDS, Campaign, Contact, Enrollment, Stage, StageChange, utcnow

# (name, kind, color, system_role)
DEFAULT_STAGES = [
    ("To contact", "open", "slate", "new"),
    ("Contacted", "open", "blue", "contacted"),
    ("Follow-up due", "open", "amber", "follow_up"),
    ("Replied", "open", "violet", "replied"),
    ("Accepted", "won", "green", "won"),
    ("Declined", "lost", "red", "lost"),
]

ROLE_LABELS = {
    "new": "New contacts land here",
    "contacted": "Set when you mark an email as sent",
    "follow_up": "Cards move here when a follow-up is due",
    "replied": "Set when a reply comes in",
    "won": "Positive outcome",
    "lost": "Negative outcome",
}

CAMPAIGN_TEXT_FIELDS = ("name", "about_me", "the_ask", "why_them", "tone", "language", "model")


class ValidationError(Exception):
    def __init__(self, errors: dict[str, str]):
        super().__init__(errors)
        self.errors = errors


@dataclass
class CampaignForm:
    name: str = ""
    about_me: str = ""
    the_ask: str = ""
    why_them: str = ""
    tone: str = "Warm, concise and professional"
    language: str = "English"
    follow_up_days: str = "5"
    max_follow_ups: str = "2"
    model: str = MODEL_CHOICES[0][0]
    errors: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_campaign(cls, c: Campaign) -> "CampaignForm":
        return cls(
            **{f: getattr(c, f) for f in CAMPAIGN_TEXT_FIELDS},
            follow_up_days=str(c.follow_up_days),
            max_follow_ups=str(c.max_follow_ups),
        )

    def validate(self) -> dict:
        """Return clean values or raise ValidationError."""
        errors: dict[str, str] = {}
        clean = {f: (getattr(self, f) or "").strip() for f in CAMPAIGN_TEXT_FIELDS}
        if not clean["name"]:
            errors["name"] = "Give the campaign a name."
        elif len(clean["name"]) > 120:
            errors["name"] = "Keep the name under 120 characters."
        if clean["model"] not in {m for m, _ in MODEL_CHOICES}:
            errors["model"] = "Pick one of the listed models."
        for key, lo, hi in (("follow_up_days", 1, 60), ("max_follow_ups", 0, 5)):
            try:
                value = int(getattr(self, key))
                if not lo <= value <= hi:
                    raise ValueError
                clean[key] = value
            except (TypeError, ValueError):
                errors[key] = f"Enter a whole number between {lo} and {hi}."
        if errors:
            self.errors = errors
            raise ValidationError(errors)
        return clean


def create_campaign(session: Session, values: dict) -> Campaign:
    campaign = Campaign(**values)
    session.add(campaign)
    session.flush()
    for position, (name, kind, color, role) in enumerate(DEFAULT_STAGES):
        session.add(
            Stage(
                campaign_id=campaign.id,
                name=name,
                kind=kind,
                color=color,
                system_role=role,
                position=position,
            )
        )
    session.commit()
    session.refresh(campaign)
    return campaign


def update_campaign(session: Session, campaign: Campaign, values: dict) -> Campaign:
    for key, value in values.items():
        setattr(campaign, key, value)
    session.add(campaign)
    session.commit()
    session.refresh(campaign)
    return campaign


def set_archived(session: Session, campaign: Campaign, archived: bool) -> None:
    campaign.archived_at = utcnow() if archived else None
    session.add(campaign)
    session.commit()


def list_campaigns(session: Session, archived: bool = False) -> list[Campaign]:
    query = select(Campaign).order_by(Campaign.updated_at.desc())
    query = query.where(
        Campaign.archived_at.is_not(None) if archived else Campaign.archived_at.is_(None)
    )
    return list(session.exec(query))


def get_stages(session: Session, campaign_id: int) -> list[Stage]:
    """The campaign's visible stages, in pipeline order (deleted stages are left out)."""
    return list(
        session.exec(
            select(Stage)
            .where(Stage.campaign_id == campaign_id, Stage.archived_at.is_(None))
            .order_by(Stage.position, Stage.id)
        )
    )


def stage_counts(session: Session, campaign_id: int) -> dict[int, int]:
    """Visible contacts per stage: excludes people removed from the campaign AND deleted contacts."""
    rows = session.exec(
        select(Enrollment.stage_id, func.count(Enrollment.id))
        .join(Contact, Contact.id == Enrollment.contact_id)
        .where(Enrollment.campaign_id == campaign_id, Enrollment.archived_at.is_(None),
               Contact.archived_at.is_(None))
        .group_by(Enrollment.stage_id)
    )
    return {stage_id: count for stage_id, count in rows}


def _clean_stage_name(name: str) -> str:
    name = (name or "").strip()
    if not name:
        raise ValidationError({"stage": "A stage needs a name."})
    if len(name) > 60:
        raise ValidationError({"stage": "Keep stage names under 60 characters."})
    return name


def _check_unique_name(session: Session, campaign_id: int, name: str, exclude_id=None) -> None:
    for stage in get_stages(session, campaign_id):
        if stage.id != exclude_id and stage.name.casefold() == name.casefold():
            raise ValidationError({"stage": f"There is already a stage called “{stage.name}”."})


def add_stage(session: Session, campaign_id: int, name: str, kind: str = "open") -> Stage:
    name = _clean_stage_name(name)
    if kind not in STAGE_KINDS:
        raise ValidationError({"stage": "Unknown stage type."})
    _check_unique_name(session, campaign_id, name)
    stages = get_stages(session, campaign_id)
    # New open stages go before the first closed (won/lost) stage; closed ones go last.
    if kind == "open":
        closed = [s for s in stages if s.kind != "open"]
        position = closed[0].position if closed else len(stages)
        for s in stages:
            if s.position >= position:
                s.position += 1
                session.add(s)
    else:
        position = max((s.position for s in stages), default=-1) + 1
    used = {s.color for s in stages}
    color = next((c for c in STAGE_COLORS if c not in used), "slate")
    stage = Stage(campaign_id=campaign_id, name=name, kind=kind, color=color, position=position)
    session.add(stage)
    session.commit()
    session.refresh(stage)
    return stage


def update_stage(session: Session, stage: Stage, name=None, color=None) -> Stage:
    if name is not None:
        name = _clean_stage_name(name)
        _check_unique_name(session, stage.campaign_id, name, exclude_id=stage.id)
        stage.name = name
    if color is not None:
        if color not in STAGE_COLORS:
            raise ValidationError({"stage": "Unknown colour."})
        stage.color = color
    session.add(stage)
    session.commit()
    session.refresh(stage)
    return stage


def delete_stage(session: Session, stage: Stage) -> None:
    if stage.system_role:
        raise ValidationError(
            {"stage": f"“{stage.name}” is used by the automation, so it can be renamed but not deleted."}
        )
    if stage_counts(session, stage.campaign_id).get(stage.id):
        raise ValidationError({"stage": f"Move the contacts out of “{stage.name}” before deleting it."})
    # People removed from the campaign or deleted may still sit on this stage. Park them on the
    # first stage so they reappear somewhere visible if restored. Their history is kept.
    first = session.exec(
        select(Stage).where(Stage.campaign_id == stage.campaign_id, Stage.system_role == "new")
    ).first()
    for enrollment in session.exec(select(Enrollment).where(Enrollment.stage_id == stage.id)):
        session.add(StageChange(enrollment_id=enrollment.id, from_stage_id=stage.id,
                                to_stage_id=first.id, source="rule"))
        enrollment.stage_id = first.id
        enrollment.stage_entered_at = utcnow()
        session.add(enrollment)
    stage.archived_at = utcnow()
    session.add(stage)
    session.flush()
    for position, s in enumerate(get_stages(session, stage.campaign_id)):
        s.position = position  # keep positions contiguous
        session.add(s)
    session.commit()


def reorder_stages(session: Session, campaign_id: int, ordered_ids: list[int]) -> None:
    stages = {s.id: s for s in get_stages(session, campaign_id)}
    if sorted(ordered_ids) != sorted(stages):
        raise ValidationError({"stage": "The stage list changed; reload the page and try again."})
    for position, stage_id in enumerate(ordered_ids):
        stages[stage_id].position = position
        session.add(stages[stage_id])
    session.commit()
