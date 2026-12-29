"""What waits for your decision in a campaign: replies (with Jev's suggestion and why it didn't act), people
you were referred to, and emails that could belong to several campaigns."""
from dataclasses import dataclass

from sqlmodel import Session, select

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
    email, name = by_key.get("referral_email"), by_key.get("referral_name")
    return reply_sorting.Verdict(
        language=by_key["reply_language"].answer, language_p=by_key["reply_language"].probability or 0,
        outcome=by_key["reply_outcome"].answer, outcome_p=by_key["reply_outcome"].probability or 0,
        stop_p=by_key["reply_stop"].probability or 0, model=by_key["reply_outcome"].model,
        referral_email=email.answer if email else None, referral_p=(email.probability or 0) if email else 0,
        referral_name=name.answer if name else None, referral_name_p=(name.probability or 0) if name else 0)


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


def _waiting_rows(session: Session, campaign_id: int):
    return session.exec(
        select(Enrollment, Contact, Campaign, Stage)
        .join(Contact, Contact.id == Enrollment.contact_id)
        .join(Campaign, Campaign.id == Enrollment.campaign_id)
        .join(Stage, Stage.id == Enrollment.stage_id)
        .where(Campaign.id == campaign_id, Stage.system_role == "replied", Enrollment.archived_at.is_(None),
               Contact.archived_at.is_(None))
        .order_by(Enrollment.stage_entered_at)
    ).all()


def decisions(session: Session, campaign_id: int) -> list[DecisionItem]:
    items = []
    for enrollment, contact, campaign, _stage in _waiting_rows(session, campaign_id):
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


@dataclass
class ReferralItem:
    referral: "object"
    referrer_name: str


def referral_items(session: Session, campaign_id: int) -> list[ReferralItem]:
    """People suggested to you in this campaign that Jev wasn't sure enough about to add by itself."""
    from app.services import referrals
    items = []
    for r in referrals.pending(session):
        enrollment = session.get(Enrollment, r.enrollment_id)
        if enrollment.campaign_id == campaign_id:
            items.append(ReferralItem(r, display_name(session.get(Contact, enrollment.contact_id))))
    return items


@dataclass
class MailQuestion:
    """An email with someone who is in several campaigns: which one was it about?"""
    event: MailEvent
    name: str
    options: list[tuple[Enrollment, Campaign]]


def mail_questions(session: Session, campaign_id: int | None = None) -> list[MailQuestion]:
    """All of them, or those this campaign could be the answer to."""
    questions = []
    for event in session.exec(select(MailEvent).where(MailEvent.status == "needs_review")
                              .order_by(MailEvent.mail_at.desc(), MailEvent.id.desc())):
        found = [session.get(Enrollment, i) for i in event.candidates]
        options = [(e, session.get(Campaign, e.campaign_id)) for e in found if e is not None and e.archived_at is None]
        if campaign_id is None or any(c.id == campaign_id for _e, c in options):
            contact = session.get(Contact, event.contact_id)
            questions.append(MailQuestion(event, display_name(contact) if contact else "A deleted contact", options))
    return questions
