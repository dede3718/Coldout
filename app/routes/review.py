"""Reviewing drafts one at a time: check, edit, open in Outlook, next."""
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from sqlmodel import Session

from app.db import get_session
from app.models import Campaign, Company, Contact, Enrollment, Message, Stage, utcnow
from app.services import draft_jobs, drafting
from app.services.contacts import display_name
from app.services.drafting import DraftError
from app.web import hx_events, render

router = APIRouter()
SessionDep = Annotated[Session, Depends(get_session)]


def _campaign(session: Session, campaign_id: int) -> Campaign:
    campaign = session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(404, "Campaign not found")
    return campaign


def _draft(session: Session, campaign_id: int, message_id: int) -> Message:
    message = session.get(Message, message_id)
    enrollment = session.get(Enrollment, message.enrollment_id) if message else None
    if (message is None or enrollment is None or enrollment.campaign_id != campaign_id
            or message.archived_at is not None or message.status not in ("draft", "approved")):
        raise HTTPException(404, "This draft no longer exists")
    return message


def _names(session: Session, queue: list[Message]) -> list[tuple[int, str]]:
    """The waiting drafts and who they're for, for the list on the left."""
    people = [session.get(Contact, session.get(Enrollment, m.enrollment_id).contact_id) for m in queue]
    return [(m.id, display_name(contact)) for m, contact in zip(queue, people)]


def _card_context(session: Session, campaign: Campaign, after: int = 0) -> dict:
    """The next draft after `after` (Skip moves forward; when you reach the end, skipped ones remain)."""
    queue = draft_jobs.drafts_to_review(session, campaign.id)
    later = [m for m in queue if m.id > after]
    draft = later[0] if later else None
    ctx = {"campaign": campaign, "draft": draft, "remaining": len(queue), "skipped": len(queue) - len(later),
           "position": queue.index(draft) + 1 if draft else 0, "job": draft_jobs.current(campaign.id), "queue": _names(session, queue)}
    if draft is not None:
        enrollment = session.get(Enrollment, draft.enrollment_id)
        contact = session.get(Contact, enrollment.contact_id)
        ctx.update(enrollment=enrollment, contact=contact, name=display_name(contact),
                   company=session.get(Company, contact.company_id) if contact.company_id else None,
                   stage=session.get(Stage, enrollment.stage_id),
                   marks=drafting.personal_spans(session, enrollment, draft),
                   reply_in_thread=drafting.draft_mode(session, enrollment) == "follow_up"
                                   and drafting.thread_original_id(session, enrollment) is not None)
    return ctx


def _card(request: Request, session: Session, campaign: Campaign, after: int = 0, events: dict | None = None):
    return render(request, "review/_card.html", _card_context(session, campaign, after),
                  headers=hx_events(**(events or {})))


@router.get("/campaigns/{campaign_id}/review")
def review_page(campaign_id: int, request: Request, session: SessionDep):
    campaign = _campaign(session, campaign_id)
    return render(request, "review/page.html", {**_card_context(session, campaign), "nav": "campaigns", "whole_page": True})


@router.get("/campaigns/{campaign_id}/review/card")
def review_card(campaign_id: int, request: Request, session: SessionDep, after: int = 0):
    return _card(request, session, _campaign(session, campaign_id), after)


def _apply_edits(draft: Message, subject: str | None, body: str | None) -> None:
    if subject is not None:
        draft.subject = subject.strip()[:300]
    if body is not None:
        draft.body = body.strip()


@router.post("/campaigns/{campaign_id}/review/{message_id}/opened")
def review_opened(campaign_id: int, message_id: int, request: Request, session: SessionDep,
                  subject: Annotated[str | None, Form()] = None, body: Annotated[str | None, Form()] = None):
    """The browser opened the email in Outlook: remember it was used, then show the next draft."""
    campaign = _campaign(session, campaign_id)
    draft = _draft(session, campaign_id, message_id)
    _apply_edits(draft, subject, body)
    draft.status = "approved"
    session.add(draft)
    session.commit()
    return _card(request, session, campaign, message_id, {
        "toast": ("Opened in Outlook. Send it there; Coldout notices once it's sent.", "success")})


@router.post("/campaigns/{campaign_id}/review/{message_id}/outlook-reply")
async def review_outlook_reply(campaign_id: int, message_id: int, request: Request, session: SessionDep,
                               subject: Annotated[str | None, Form()] = None,
                               body: Annotated[str | None, Form()] = None):
    """Follow-up in the review queue: open it as a reply in classic Outlook, then show the next draft."""
    from app.routes.drafts import open_follow_up_as_reply
    campaign = _campaign(session, campaign_id)
    draft = _draft(session, campaign_id, message_id)
    message, kind = await open_follow_up_as_reply(request, session, draft, subject, body)
    after = message_id if kind == "success" else message_id - 1  # on failure, stay on this draft
    return _card(request, session, campaign, after, {"toast": (message, kind)})


@router.post("/campaigns/{campaign_id}/review/{message_id}/discard")
def review_discard(campaign_id: int, message_id: int, request: Request, session: SessionDep):
    campaign = _campaign(session, campaign_id)
    draft = _draft(session, campaign_id, message_id)
    draft.archived_at = utcnow()
    session.add(draft)
    session.commit()
    return _card(request, session, campaign, message_id, {"toast": ("Draft discarded.", "success")})


@router.post("/campaigns/{campaign_id}/review/{message_id}/rewrite")
async def review_rewrite(campaign_id: int, message_id: int, request: Request, session: SessionDep,
                         instruction: Annotated[str, Form()] = ""):
    campaign = _campaign(session, campaign_id)
    draft = _draft(session, campaign_id, message_id)
    enrollment = session.get(Enrollment, draft.enrollment_id)
    try:
        await run_in_threadpool(drafting.generate_draft, session, enrollment, request.app.state.draft_writer,
                                instruction[:500])
    except DraftError as e:
        return _card(request, session, campaign, message_id - 1, {"toast": (str(e), "error")})
    # after = id - 1 shows the same draft again (a rewrite keeps the draft's id)
    return _card(request, session, campaign, message_id - 1, {"toast": ("Rewritten.", "success")})
