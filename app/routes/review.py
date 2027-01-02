"""Reading drafts one at a time: edit, send, next. Reading them first is optional: all can be sent together."""
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from sqlmodel import Session, select

from app.db import get_session
from app.models import Campaign, Company, Contact, Enrollment, Message, Outgoing, Stage
from app.services import draft_jobs, drafting, mailbox, sending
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
    if sending.entry(session, message.id) is not None:
        raise HTTPException(409, "This email is already approved")
    return message


def _names(session: Session, queue: list[Message]) -> list[tuple[int, str]]:
    """The waiting drafts and who they're for, for the list on the left."""
    people = dict(session.exec(select(Enrollment.id, Contact).join(Contact, Contact.id == Enrollment.contact_id)
                               .where(Enrollment.id.in_({m.enrollment_id for m in queue}))).all())
    return [(m.id, display_name(people[m.enrollment_id])) for m in queue]


def _card_context(session: Session, campaign: Campaign, after: int = 0) -> dict:
    """The next draft after `after` (Skip moves forward; when you reach the end, skipped ones remain)."""
    job = draft_jobs.snapshot(campaign.id)  # before counting the drafts, so a run that ends now is asked for again
    queue = draft_jobs.drafts_to_review(session, campaign.id)
    later = [m for m in queue if m.id > after]
    draft = later[0] if later else None
    ctx = {"can_send": sending.can_send(campaign), "campaign": campaign, "draft": draft, "remaining": len(queue), "skipped": len(queue) - len(later),
           "position": queue.index(draft) + 1 if draft else 0, "job": job, "queue": _names(session, queue)}
    if draft is not None:
        enrollment = session.get(Enrollment, draft.enrollment_id)
        contact = session.get(Contact, enrollment.contact_id)
        ctx.update(can_send=ctx["can_send"] or sending.can_send_to(session, enrollment), box=mailbox.for_contact(session, enrollment))
        ctx.update(enrollment=enrollment, contact=contact, name=display_name(contact),
                   company=session.get(Company, contact.company_id) if contact.company_id else None,
                   stage=session.get(Stage, enrollment.stage_id),
                   marks=drafting.personal_spans(session, enrollment, draft),
                   reply_in_thread=drafting.draft_mode(session, enrollment) == "follow_up" and mailbox.can_open_replies(session, enrollment)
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


@router.post("/campaigns/{campaign_id}/review/{message_id}/send")
def review_send(campaign_id: int, message_id: int, request: Request, session: SessionDep,
                   subject: Annotated[str | None, Form()] = None, body: Annotated[str | None, Form()] = None):
    """Send this email as shown, after the undo time, and show the next draft."""
    campaign = _campaign(session, campaign_id)
    draft = _draft(session, campaign_id, message_id)
    _apply_edits(draft, subject, body)
    try:
        sending.send_one(session, draft)
    except sending.SendError as e:
        session.commit()  # keep the edits
        return _card(request, session, campaign, message_id - 1, {"toast": (str(e), "error")})
    return _card(request, session, campaign, message_id, {"sendingChanged": True})


def _bar(request: Request, session: Session, campaign: Campaign, events: dict | None = None):
    outgoing = sending.view(session, campaign.id)
    return render(request, "review/_sending.html", {
        "campaign": campaign, "outgoing": outgoing, "sender": " and ".join(outgoing.senders),
        "on_review": "/review" in request.headers.get("hx-current-url", ""),
        "to_review": len(draft_jobs.drafts_to_review(session, campaign.id)),
    }, headers=hx_events(**(events or {})))


@router.get("/campaigns/{campaign_id}/sending")
def sending_bar(campaign_id: int, request: Request, session: SessionDep):
    return _bar(request, session, _campaign(session, campaign_id))


@router.post("/campaigns/{campaign_id}/send")
def send_approved(campaign_id: int, request: Request, session: SessionDep):
    campaign = _campaign(session, campaign_id)
    try:
        sending.send_approved(session, campaign_id)
    except sending.SendError as e:
        return _bar(request, session, campaign, {"toast": (str(e), "error")})
    return _bar(request, session, campaign)


@router.post("/campaigns/{campaign_id}/send-all")
def send_all(campaign_id: int, request: Request, session: SessionDep):
    """Every draft goes out, read or not, after the usual minute to undo."""
    campaign = _campaign(session, campaign_id)
    try:
        count, left_out = sending.send_all(session, campaign_id)
    except sending.SendError as e:
        return _bar(request, session, campaign, {"toast": (str(e), "error")})
    events = {"reviewChanged": True}
    if left_out or not count:
        events["toast"] = ((f"{left_out} draft{'s' if left_out != 1 else ''} not sent: no email address, no text, or a "
                            "[bracket] left in it.") if left_out else "There are no drafts to send.", "error")
    return _bar(request, session, campaign, events)


@router.post("/campaigns/{campaign_id}/send/stop")
def stop_sending(campaign_id: int, request: Request, session: SessionDep):
    campaign = _campaign(session, campaign_id)
    count = sending.stop(session, campaign_id)
    toast = ((f"Not sent. {count} email{'s are drafts' if count != 1 else ' is a draft'} again.", "success") if count
             else ("Too late: they were already on their way.", "error"))
    return _bar(request, session, campaign, {"toast": toast, "reviewChanged": True})


@router.post("/campaigns/{campaign_id}/outgoing/{outgoing_id}/{answer}")
def answer_outgoing(campaign_id: int, outgoing_id: int, answer: str, request: Request, session: SessionDep):
    """take-back: a draft again · was-sent / not-sent: your answer when Coldout wasn't sure."""
    campaign = _campaign(session, campaign_id)
    row = session.get(Outgoing, outgoing_id)
    if row is None or row.campaign_id != campaign_id or answer not in ("take-back", "was-sent", "not-sent"):
        raise HTTPException(404, "This email is no longer waiting")
    events = {}
    try:
        if answer == "take-back":
            sending.take_back(session, row)
            events = {"reviewChanged": True}
        else:
            sending.settle(session, row, answer == "was-sent")
    except sending.SendError as e:
        events = {"toast": (str(e), "error")}
    return _bar(request, session, campaign, events)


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
        "toast": (f"Opened in {mailbox.for_contact(session, session.get(Enrollment, draft.enrollment_id))['app']}. Send it there; Coldout notices once it's sent.", "success")})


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
    token = drafting.discard(session, [draft])
    return _card(request, session, campaign, message_id, {
        "toast": ("Draft discarded.", "success", {"label": "Undo", "url": f"/undo-discard/{token}"})})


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
