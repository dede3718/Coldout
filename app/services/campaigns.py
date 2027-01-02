"""Campaign and stage business rules, kept out of the routes so they are easy to test."""
from dataclasses import dataclass, field

from sqlmodel import Session, func, select

from app.config import MODEL_CHOICES, STAGE_COLORS
from app.models import (STAGE_KINDS, SYSTEM_ROLES, Campaign, Contact, Enrollment, PipelineTemplate, Stage,
                        StageChange, utcnow)
from app.services import email_texts

# Built-in stages have a fixed "job" (system_role) that the automation relies on; only their visible name
# differs between templates. Stages without a role are the user's own and only move by hand.
ROLE_LABELS = {
    "new": "New contacts land here",
    "contacted": "Set when your first email to them is sent",
    "follow_up": "Set when a follow-up to them is sent",
    "replied": "A new reply you still need to look at",
    "your_turn": "They asked something: your turn to answer",
    "their_turn": "Set when you answer someone who replied: their turn",
    "agreed": "They agreed to meet: find a time",
    "meeting": "A meeting with them is in your calendar",
    "meeting_done": "The meeting has taken place",
    "won": "Good outcome",
    "lost": "Negative outcome",
}

# (name, kind, color, system_role) per template, in pipeline order
TEMPLATES = {
    "interview": ("Interview", "Research interviews: from first email to interview done.", [
        ("To contact", "open", "slate", "new"),
        ("Contacted", "open", "blue", "contacted"),
        ("Follow-up sent", "open", "amber", "follow_up"),
        ("Replied", "open", "violet", "replied"),
        ("Reply to them", "open", "pink", "your_turn"),
        ("Waiting for their reply", "open", "slate", "their_turn"),
        ("Scheduling", "open", "teal", "agreed"),
        ("Interview scheduled", "open", "blue", "meeting"),
        ("Interview done", "won", "green", "won"),
        ("Declined", "lost", "red", "lost"),
    ]),
    "sales": ("Sales", "Prospects: from first email to a call, a proposal and a deal.", [
        ("To contact", "open", "slate", "new"),
        ("Contacted", "open", "blue", "contacted"),
        ("Follow-up sent", "open", "amber", "follow_up"),
        ("Replied", "open", "violet", "replied"),
        ("Reply to them", "open", "pink", "your_turn"),
        ("Waiting for their reply", "open", "slate", "their_turn"),
        ("Call to schedule", "open", "teal", "agreed"),
        ("Call scheduled", "open", "blue", "meeting"),
        ("Call done", "open", "violet", "meeting_done"),
        ("Proposal sent", "open", "amber", None),
        ("Won", "won", "green", "won"),
        ("Lost", "lost", "red", "lost"),
    ]),
    "custom": ("Custom", "The basics only: add your own stages afterwards.", [
        ("To contact", "open", "slate", "new"),
        ("Contacted", "open", "blue", "contacted"),
        ("Follow-up sent", "open", "amber", "follow_up"),
        ("Replied", "open", "violet", "replied"),
        ("Won", "won", "green", "won"),
        ("Lost", "lost", "red", "lost"),
    ]),
}
DEFAULT_TEMPLATE = "interview"
DEFAULT_STAGES = TEMPLATES[DEFAULT_TEMPLATE][2]
# Generic name and kind used when a missing built-in stage is added later from the stage editor.
ROLE_DEFAULTS = {
    "new": ("To contact", "open"), "contacted": ("Contacted", "open"), "follow_up": ("Follow-up sent", "open"),
    "replied": ("Replied", "open"), "your_turn": ("Reply to them", "open"),
    "their_turn": ("Waiting for their reply", "open"), "agreed": ("Scheduling", "open"),
    "meeting": ("Meeting scheduled", "open"), "meeting_done": ("Meeting done", "open"),
    "won": ("Won", "won"), "lost": ("Lost", "lost"),
}

CAMPAIGN_TEXT_FIELDS = ("name", "the_ask", "model", "booking_link")
EMAIL_FIELDS = ("subject", "first_email", "follow_ups")  # kept by email_texts, not columns of their own


class ValidationError(Exception):
    def __init__(self, errors: dict[str, str]):
        super().__init__(errors)
        self.errors = errors


@dataclass
class CampaignForm:
    name: str = ""
    the_ask: str = ""  # shown as "About this campaign"
    follow_up_days: str = "5"
    max_follow_ups: str = "2"
    auto_follow_up: str = ""  # "1" when switched on
    send_from: str = ""  # one of the connected addresses; "" = none chosen: the first one connected
    model: str = MODEL_CHOICES[0][0]
    booking_link: str = ""
    subject: str = ""
    first_email: str = ""
    follow_ups: str = ""  # separated by a line of dashes
    errors: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_campaign(cls, c: Campaign) -> "CampaignForm":
        texts = email_texts.read(c)
        form = cls(
            **{f: getattr(c, f) for f in CAMPAIGN_TEXT_FIELDS},
            follow_up_days=str(c.follow_up_days),
            max_follow_ups=str(c.max_follow_ups),
            auto_follow_up="1" if c.auto_follow_up else "",
            send_from=c.send_from,
            subject=texts.subject, first_email=texts.first,
            follow_ups=email_texts.SEPARATOR.join(texts.follow_ups),
        )
        # Older campaigns stored these separately.
        form.the_ask = "\n\n".join(t.strip() for t in (c.about_me, c.the_ask, c.why_them) if t.strip())
        return form

    def validate(self, addresses: set[str] | None = None) -> dict:
        """Return clean values or raise ValidationError. addresses: what this campaign may send from."""
        errors: dict[str, str] = {}
        if addresses is not None and self.send_from not in addresses:
            errors["send_from"] = "Choose one of your connected addresses."
        clean = {f: (getattr(self, f) or "").strip() for f in (*CAMPAIGN_TEXT_FIELDS, *EMAIL_FIELDS)}
        if not clean["name"]:
            errors["name"] = "Give the campaign a name."
        elif len(clean["name"]) > 120:
            errors["name"] = "Keep the name under 120 characters."
        if len(clean["subject"]) > 300:
            errors["subject"] = "Keep the subject under 300 characters."
        if len(clean["first_email"]) > 8000:
            errors["first_email"] = "Keep the email under 8,000 characters."
        elif email_texts.has_separator(clean["first_email"]):
            errors["first_email"] = "Keep one email here: remove the line of dashes (---)."
        if len(clean["follow_ups"]) > 8000:
            errors["follow_ups"] = "Keep the follow-ups under 8,000 characters."
        if clean["booking_link"] and (not clean["booking_link"].startswith(("https://", "http://"))
                                      or len(clean["booking_link"]) > 300 or " " in clean["booking_link"]):
            errors["booking_link"] = "Paste the full link, starting with https://"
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
        clean["auto_follow_up"] = bool(self.auto_follow_up)
        clean["send_from"] = self.send_from
        clean["about_me"] = clean["why_them"] = ""  # now part of the_ask, see from_campaign
        return clean


def _apply_values(campaign: Campaign, values: dict) -> None:
    for key, value in values.items():
        if key not in EMAIL_FIELDS:
            setattr(campaign, key, value)
    if any(values.get(key) for key in EMAIL_FIELDS) or (
            any(key in values for key in EMAIL_FIELDS) and campaign.example_fidelity < email_texts.LOOSE):
        texts = email_texts.read(campaign)
        email_texts.store(campaign, values.get("subject", texts.subject), values.get("first_email", texts.first),
                          email_texts.split(values["follow_ups"]) if "follow_ups" in values else texts.follow_ups)


def template_stages(session: Session, template: str) -> list[tuple]:
    """Stages for a template key: "interview", "sales", "custom" or "saved:<id>"."""
    if template in TEMPLATES:
        return TEMPLATES[template][2]
    if template.startswith("saved:") and template[6:].isdigit():
        saved = session.get(PipelineTemplate, int(template[6:]))
        if saved is not None:
            return [(st["name"], st["kind"], st["color"], st.get("role")) for st in saved.stages]
    raise ValidationError({"template": "Pick one of the pipeline templates."})


def create_campaign(session: Session, values: dict, template: str = DEFAULT_TEMPLATE) -> Campaign:
    stages = template_stages(session, template)
    campaign = Campaign(name=values["name"])
    _apply_values(campaign, values)
    session.add(campaign)
    session.flush()
    for position, (name, kind, color, role) in enumerate(stages):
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
    _apply_values(campaign, values)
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


# ---- Built-in stages missing from a campaign, and saved templates -------------------------------

def stages_to_add(session: Session, campaign_id: int) -> list[dict]:
    """Per built-in template: the automatic stages this campaign lacks, e.g. to upgrade an older campaign.

    Only templates that would add something are listed; "custom" never adds anything.
    """
    present = {s.system_role for s in get_stages(session, campaign_id)}
    offers = []
    for key in ("interview", "sales"):
        name, description, stages = TEMPLATES[key]
        missing = [(n, c, r) for n, _k, c, r in stages if r and r not in present]
        if len(missing) > 1:  # one odd stage out of a set (such as "Call done" for interviews) helps nobody
            offers.append({"key": key, "name": name, "description": description, "stages": [n for n, _c, _r in missing]})
    return offers


def add_template_stages(session: Session, campaign_id: int, template: str) -> list[Stage]:
    """Add the automatic stages of a built-in template that this campaign doesn't have yet."""
    if template not in ("interview", "sales"):
        raise ValidationError({"stage": "Pick the Interview or Sales stages."})
    present = {s.system_role for s in get_stages(session, campaign_id)}
    added = [add_role_stage(session, campaign_id, role, name, color)
             for name, _k, color, role in TEMPLATES[template][2] if role and role not in present]
    if not added:
        raise ValidationError({"stage": "This campaign already has all of those stages."})
    return added


def add_role_stage(session: Session, campaign_id: int, role: str, name: str | None = None,
                   color: str | None = None) -> Stage:
    """Add a missing built-in stage at its natural place in the pipeline order."""
    stages = get_stages(session, campaign_id)
    if role not in ROLE_DEFAULTS or role in {s.system_role for s in stages}:
        raise ValidationError({"stage": "That automated stage can't be added here."})
    default_name, kind = ROLE_DEFAULTS[role]
    name = name or default_name
    while any(s.name.casefold() == name.casefold() for s in stages):
        name += " (auto)"
    order = list(SYSTEM_ROLES)
    # Insert before the first built-in stage whose job comes later in the standard order.
    later = [s for s in stages if s.system_role and order.index(s.system_role) > order.index(role)]
    position = later[0].position if later else len(stages)
    for s in stages:
        if s.position >= position:
            s.position += 1
            session.add(s)
    if color is None:
        used = {s.color for s in stages}
        color = next((c for c in STAGE_COLORS if c not in used), "slate")
    stage = Stage(campaign_id=campaign_id, name=name, kind=kind, color=color, system_role=role, position=position)
    session.add(stage)
    session.commit()
    session.refresh(stage)
    return stage


def list_templates(session: Session) -> list[PipelineTemplate]:
    return list(session.exec(select(PipelineTemplate).order_by(PipelineTemplate.name)))


def save_template(session: Session, campaign_id: int, name: str) -> PipelineTemplate:
    name = (name or "").strip()
    if not name:
        raise ValidationError({"template": "Give the template a name."})
    if len(name) > 60:
        raise ValidationError({"template": "Keep the template name under 60 characters."})
    taken = {t.name.casefold() for t in list_templates(session)} | {n.casefold() for n, _, _ in TEMPLATES.values()}
    if name.casefold() in taken:
        raise ValidationError({"template": f"There is already a template called “{name}”."})
    template = PipelineTemplate(name=name, stages=[
        {"name": s.name, "kind": s.kind, "color": s.color, "role": s.system_role}
        for s in get_stages(session, campaign_id)])
    session.add(template)
    session.commit()
    session.refresh(template)
    return template


def delete_template(session: Session, template_id: int) -> None:
    template = session.get(PipelineTemplate, template_id)
    if template is not None:
        session.delete(template)
        session.commit()


# ---- What the pages show about a campaign's stages --------------------------------------------------------

# Stages where the next move is yours: their count stands out.
YOUR_MOVE = {"replied", "your_turn", "agreed"}


def rail(session: Session, campaign_id: int) -> dict:
    counts = stage_counts(session, campaign_id)
    return {"stages": get_stages(session, campaign_id), "counts": counts, "total": sum(counts.values())}


def progress(stages: list[Stage], counts: dict[int, int]) -> list[tuple[str, int]]:
    """Where the people of a campaign are, in four steps, for the bar on the campaign list."""
    def group(stage: Stage) -> int:
        if stage.kind != "open" or stage.system_role in ("meeting_done", "won", "lost"):
            return 3
        return {"new": 0, "contacted": 1, "follow_up": 1}.get(stage.system_role, 2)
    totals = [0, 0, 0, 0]
    for stage in stages:
        totals[group(stage)] += counts.get(stage.id, 0)
    return list(zip(("to contact", "contacted", "in conversation", "done"), totals))
