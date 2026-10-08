"""The "Needs you" page: replies waiting for your decision, with Jev's suggestion and why it didn't act."""
from dataclasses import dataclass

from sqlmodel import Session, func, select

from app.models import Campaign, Contact, Enrollment, Judgment, MailEvent, Message, Stage
from app.services import reply_sorting
from app.services.contacts import display_name

# Stages offered as one-click answers, in this order (only those the campaign has).
DECISION_ROLES = ("your_turn", "agreed", "their_turn", "won", "lost")


def verdict_from_judgments(rows: list[Judgment]) -> reply_sorting.Verdict | None:
    by_key = {j.question_key: j for j in rows}
    if not {"reply_language", "reply_outcome", "reply_stop"} <= set(by_key):
        return None
    if by_key["reply_outcome"].answer not in reply_sorting.OUTCOMES:
        return None
    return reply_sorting.Verdict(
        language=by_key["reply_language"].answer, language_p=by_key["reply_language"].probability or 0,
        outcome=by_key["reply_outcome"].answer, outcome_p=by_key["reply_outcome"].probability or 0,
        stop_p=by_key["reply_stop"].probability or 0, model=by_key["reply_outcome"].model)


@dataclass
class VerdictView:
    verdict: reply_sorting.Verdict

    @property
    def text(self) -> str:
        v = self.verdict
        parts = [v.summary()]
        if v.language != "english":
            parts.append(f"written in {reply_sorting.LANGUAGES.get(v.language, 'another language')}")
        if v.stop_p >= reply_sorting.STOP_MAYBE:
            parts.append(f"may ask not to be contacted ({round(v.stop_p * 100)}%)")
        return " · ".join(parts)


def verdicts_for(session: Session, message_ids: list[int]) -> dict[int, VerdictView]:
    if not message_ids:
        return {}
    rows = session.exec(select(Judgment).where(Judgment.message_id.in_(message_ids))).all()
    grouped: dict[int, list[Judgment]] = {}
    for row in rows:
        grouped.setdefault(row.message_id, []).append(row)
    views = {}
    for message_id, judgments in grouped.items():
        verdict = verdict_from_judgments(judgments)
        if verdict is not None:
            views[message_id] = VerdictView(verdict)
    return views


@dataclass
class DecisionItem:
    enrollment: Enrollment
    contact: Contact
    campaign: Campaign
    name: str
    reply: Message | None
    verdict: reply_sorting.Verdict | None
    reason: str
    choices: list[Stage]         # one-click stages
    suggested_stage_id: int | None
    other_stages: list[Stage]    # everything else, for the "Other stage" menu


def _waiting_rows(session: Session):
    return session.exec(
        select(Enrollment, Contact, Campaign, Stage)
        .join(Contact, Contact.id == Enrollment.contact_id)
        .join(Campaign, Campaign.id == Enrollment.campaign_id)
        .join(Stage, Stage.id == Enrollment.stage_id)
        .where(Stage.system_role == "replied", Enrollment.archived_at.is_(None), Contact.archived_at.is_(None),
               Campaign.archived_at.is_(None))
        .order_by(Enrollment.stage_entered_at)
    ).all()


def decisions(session: Session) -> list[DecisionItem]:
    items = []
    for enrollment, contact, campaign, _stage in _waiting_rows(session):
        reply = session.exec(
            select(Message).where(Message.enrollment_id == enrollment.id, Message.direction == "in")
            .order_by(Message.sent_at.desc(), Message.id.desc())
        ).first()
        verdict = verdict_from_judgments(list(session.exec(
            select(Judgment).where(Judgment.message_id == reply.id)))) if reply else None
        stages = list(session.exec(select(Stage).where(Stage.campaign_id == campaign.id, Stage.archived_at.is_(None))
                                   .order_by(Stage.position)))
        roles = {s.system_role for s in stages}
        if reply is None:
            reason = "moved here by hand"
        elif not reply.body:
            reason = "the reply text wasn't read (switched off, or it arrived before Coldout read replies)"
        else:
            reason = reply_sorting.decide(verdict, roles).reason if verdict else \
                "Jev hasn't read this reply (add the TypeSafe key in Settings, then the next replies get sorted)"
        by_role = {s.system_role: s for s in stages if s.system_role}
        choices = [by_role[r] for r in DECISION_ROLES if r in by_role]
        suggested = by_role.get(reply_sorting.suggested_role(verdict) or "")
        suggested_id = suggested.id if suggested is not None and suggested in choices else None
        other = [s for s in stages if s not in choices and s.system_role != "replied"]
        items.append(DecisionItem(enrollment, contact, campaign, display_name(contact), reply, verdict, reason,
                                  choices, suggested_id, other))
    return items


def needs_you_count(engine) -> int:
    """For the sidebar badge: replies to decide + emails waiting for a campaign choice + referrals."""
    from app.services import referrals
    with Session(engine) as session:
        replies = len(_waiting_rows(session))
        reviews = session.exec(select(func.count(MailEvent.id)).where(MailEvent.status == "needs_review")).one()
        suggested = len(referrals.pending(session))
    return replies + reviews + suggested


@dataclass
class ReferralItem:
    referral: "object"
    referrer_name: str
    campaign: Campaign


def referral_items(session: Session) -> list[ReferralItem]:
    from app.services import referrals
    items = []
    for r in referrals.pending(session):
        enrollment = session.get(Enrollment, r.enrollment_id)
        items.append(ReferralItem(r, display_name(session.get(Contact, enrollment.contact_id)),
                                  session.get(Campaign, enrollment.campaign_id)))
    return items


def review_count(session: Session) -> int:
    return session.exec(select(func.count(MailEvent.id)).where(MailEvent.status == "needs_review")).one()
