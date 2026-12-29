"""Email drafts in the contact panel, and the Settings page (sender name, Anthropic API key)."""
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.concurrency import run_in_threadpool
from sqlmodel import Session, select

from app.db import get_session
from app.models import Campaign, Contact, Enrollment, Message, Stage, utcnow
from app.services import drafting, inbox, jev, mail_sync, mailbox, pipeline, sending
from app.services.drafting import DraftError
from app.services.outlook import MailUnavailable
from app.web import hx_events, redirect, render

router = APIRouter()
SessionDep = Annotated[Session, Depends(get_session)]


def _enrollment(session: Session, enrollment_id: int) -> Enrollment:
    enrollment = session.get(Enrollment, enrollment_id)
    if enrollment is None or enrollment.archived_at is not None:
        raise HTTPException(404, "This contact is no longer in the campaign")
    return enrollment


def _draft(session: Session, message_id: int) -> Message:
    message = session.get(Message, message_id)
    if message is None or message.archived_at is not None or message.status not in ("draft", "approved"):
        raise HTTPException(404, "This draft no longer exists")
    if sending.entry(session, message.id) is not None:
        raise HTTPException(409, "This email is approved for sending. Take it back first to change it.")
    return message


def email_context(session: Session, enrollment: Enrollment) -> dict:
    """Everything the panel's Email section needs (also used by the panel itself)."""
    contact = session.get(Contact, enrollment.contact_id)
    draft = drafting.current_draft(session, enrollment)
    stage = session.get(Stage, enrollment.stage_id)
    campaign = session.get(Campaign, enrollment.campaign_id)
    history = session.exec(
        select(Message).where(Message.enrollment_id == enrollment.id, Message.status.in_(("sent", "received")))
        .order_by(Message.sent_at.desc(), Message.id.desc())
    ).all()
    verdicts = inbox.verdicts_for(session, [m.id for m in history if m.direction == "in"])
    return {
        "enrollment": enrollment, "contact": contact, "campaign": campaign, "draft": draft, "verdicts": verdicts,
        "outgoing": sending.entry(session, draft.id) if draft else None,
        "can_send": sending.can_send(campaign) or sending.can_send_to(session, enrollment), "box": mailbox.for_contact(session, enrollment),
        "marks": drafting.personal_spans(session, enrollment, draft) if draft else [],
        "is_follow_up": drafting.is_follow_up(session, enrollment), "email_history": history,
        "mode": drafting.draft_mode(session, enrollment),
        "answered": drafting.already_answered(session, enrollment),
        "reply_in_thread": drafting.draft_mode(session, enrollment) == "follow_up" and mailbox.can_open_replies(session, enrollment)
                           and drafting.thread_original_id(session, enrollment) is not None,
        # After a reply the conversation continues in Outlook: Claude only writes first emails and follow-ups.
        "in_conversation": stage.system_role in pipeline.CONVERSATION_ROLES, "stage": stage,
        "has_api_key": bool(drafting.api_key()),
    }


def _section(request: Request, session: Session, enrollment: Enrollment, events: dict | None = None,
             instruction: str = ""):
    return render(request, "contacts/_email.html", {**email_context(session, enrollment), "instruction": instruction},
                  headers=hx_events(**(events or {})))


@router.get("/enrollments/{enrollment_id}/email")
def email_section(enrollment_id: int, request: Request, session: SessionDep):
    return _section(request, session, _enrollment(session, enrollment_id))


@router.post("/messages/{message_id}/send")
def send_draft(message_id: int, request: Request, session: SessionDep,
            subject: Annotated[str | None, Form()] = None, body: Annotated[str | None, Form()] = None):
    """Send this email as shown, after the undo time."""
    draft = _draft(session, message_id)
    _apply_edits(draft, subject, body)
    try:
        sending.send_one(session, draft)
        events = {"sendingChanged": True, "contactsChanged": True}
    except sending.SendError as e:
        session.commit()  # keep the edits
        events = {"toast": (str(e), "error")}
    return _section(request, session, _enrollment(session, draft.enrollment_id), events)


@router.post("/messages/{message_id}/take-back")
def take_back(message_id: int, request: Request, session: SessionDep):
    """Approved for sending -> an ordinary draft again."""
    row = sending.entry(session, message_id)
    if row is None:
        raise HTTPException(404, "This email isn't approved for sending")
    enrollment_id = row.enrollment_id
    try:
        sending.take_back(session, row)
        toast = ("It's a draft again.", "success")
    except sending.SendError as e:
        toast = (str(e), "error")
    return _section(request, session, _enrollment(session, enrollment_id), {"toast": toast, "sendingChanged": True, "contactsChanged": True})


@router.post("/enrollments/{enrollment_id}/draft")
async def write_draft(enrollment_id: int, request: Request, session: SessionDep,
                      instruction: Annotated[str, Form()] = ""):
    enrollment = _enrollment(session, enrollment_id)
    if drafting.draft_mode(session, enrollment) is None:
        stage = session.get(Stage, enrollment.stage_id)
        why = ("They declined, so there's nothing to draft." if stage.system_role == "lost" else
               "You already answered their last email." if drafting.already_answered(session, enrollment) else
               "Their reply text wasn't read, so Claude can't answer it. Reply from their email in Outlook.")
        return _section(request, session, enrollment, {"toast": (why, "error")})
    writer = request.app.state.draft_writer
    try:
        # The Claude call takes a few seconds; run it off the event loop so the app stays responsive.
        await run_in_threadpool(drafting.generate_draft, session, enrollment, writer, instruction[:500])
    except DraftError as e:  # keep what was typed so a retry is one click
        return _section(request, session, enrollment, {"toast": (str(e), "error")}, instruction=instruction[:500])
    return _section(request, session, enrollment, {"toast": ("Draft ready. Read it below.", "success")})


def _apply_edits(draft: Message, subject: str | None, body: str | None) -> None:
    if subject is not None:
        draft.subject = subject.strip()[:300]
    if body is not None:
        draft.body = body.strip()


@router.post("/messages/{message_id}/save")
def save_draft(message_id: int, session: SessionDep, subject: Annotated[str | None, Form()] = None,
               body: Annotated[str | None, Form()] = None):
    """Autosave while typing."""
    draft = _draft(session, message_id)
    _apply_edits(draft, subject, body)
    session.add(draft)
    session.commit()
    return HTMLResponse(f"Saved {utcnow().astimezone().strftime('%H:%M')}")


def _box(session: Session, enrollment: Enrollment) -> dict:
    """The mailbox this contact's campaign works from."""
    return mailbox.for_contact(session, enrollment)


def _keep_open(box: dict) -> str:
    """Classic Outlook only sends while it's open."""
    return "" if box["provider"] != "outlook" else " Leave classic Outlook open until it's sent."


@router.post("/messages/{message_id}/outlook")
async def open_in_outlook(message_id: int, request: Request, session: SessionDep,
                          subject: Annotated[str | None, Form()] = None, body: Annotated[str | None, Form()] = None):
    draft = _draft(session, message_id)
    _apply_edits(draft, subject, body)  # the latest edits, even if autosave hasn't run yet
    enrollment = _enrollment(session, draft.enrollment_id)
    contact = session.get(Contact, enrollment.contact_id)
    if not contact.email:
        session.commit()
        return _section(request, session, enrollment, {"toast": ("This contact has no email address.", "error")})
    try:
        await run_in_threadpool(request.app.state.compose, contact.email, draft.subject, draft.body,
                                _box(session, enrollment)["address"])
    except MailUnavailable as e:
        session.commit()
        return _section(request, session, enrollment, {"toast": (f"{e} Use “Copy” instead and paste into your email.", "error")})
    draft.status = "approved"
    session.add(draft)
    session.commit()
    return _section(request, session, enrollment, {"toast": (
        f"Opened in {_box(session, enrollment)['app']}. Check it and press Send there.{_keep_open(_box(session, enrollment))} Coldout will notice.", "success")})


async def open_follow_up_as_reply(request: Request, session: Session, draft: Message,
                                  subject: str | None, body: str | None) -> tuple[str, str]:
    """Open a follow-up as a reply to your latest email in Outlook or Gmail. Returns (toast message, kind)."""
    _apply_edits(draft, subject, body)
    enrollment = _enrollment(session, draft.enrollment_id)
    contact = session.get(Contact, enrollment.contact_id)
    if not contact.email:
        session.commit()
        return "This contact has no email address.", "error"
    original = drafting.thread_original_id(session, enrollment)
    try:
        threaded = await run_in_threadpool(request.app.state.compose_reply, original, contact.email,
                                           draft.subject, draft.body, _box(session, enrollment)["address"])
    except MailUnavailable as e:
        session.commit()
        return f"{e} Use “Copy text” instead.", "error"
    draft.status = "approved"
    session.add(draft)
    session.commit()
    if threaded:
        return (f"Opened as a reply to your last email in {_box(session, enrollment)['app']}. Check it and press Send "
                f"there.{_keep_open(_box(session, enrollment))}", "success")
    return ("Couldn't find your last email to them in Sent Items, so it opened as a new email. Check it and press "
            "Send there.", "success")


@router.post("/messages/{message_id}/outlook-reply")
async def open_reply_in_outlook(message_id: int, request: Request, session: SessionDep,
                                subject: Annotated[str | None, Form()] = None,
                                body: Annotated[str | None, Form()] = None):
    draft = _draft(session, message_id)
    message, kind = await open_follow_up_as_reply(request, session, draft, subject, body)
    return _section(request, session, _enrollment(session, draft.enrollment_id), {"toast": (message, kind)})


@router.post("/messages/{message_id}/opened")
def mark_opened(message_id: int, request: Request, session: SessionDep,
                subject: Annotated[str | None, Form()] = None, body: Annotated[str | None, Form()] = None):
    """The browser opened the draft in the default mail app (the new Outlook) via a mailto: link."""
    draft = _draft(session, message_id)
    _apply_edits(draft, subject, body)
    draft.status = "approved"
    session.add(draft)
    session.commit()
    enrollment = _enrollment(session, draft.enrollment_id)
    return _section(request, session, enrollment, {"toast": (
        f"Opened in {_box(session, enrollment)['app']}. Check it and press Send there. Coldout will notice once it's sent.", "success")})


@router.post("/messages/{message_id}/copied")
def mark_copied(message_id: int, request: Request, session: SessionDep,
                subject: Annotated[str | None, Form()] = None, body: Annotated[str | None, Form()] = None):
    """The browser copied the draft to the clipboard; remember it was used."""
    draft = _draft(session, message_id)
    _apply_edits(draft, subject, body)
    draft.status = "approved"
    session.add(draft)
    session.commit()
    enrollment = _enrollment(session, draft.enrollment_id)
    message = (f"Copied. In {_box(session, enrollment)['app']}, click Reply on their email and paste it (Ctrl+V)."
               if drafting.draft_mode(session, enrollment) == "reply"
               else "Copied. Paste it into your email. Coldout will notice once it's sent.")
    return _section(request, session, enrollment, {"toast": (message, "success")})


@router.post("/messages/{message_id}/discard")
def discard_draft(message_id: int, request: Request, session: SessionDep):
    draft = _draft(session, message_id)
    token = drafting.discard(session, [draft])
    return _section(request, session, _enrollment(session, draft.enrollment_id), {
        "toast": ("Draft discarded.", "success", {"label": "Undo", "url": f"/undo-discard/{token}"}),
        "contactsChanged": True, "reviewChanged": True})


# ---- Settings ------------------------------------------------------------------------------------

@router.get("/settings")
def settings_page(request: Request, choose: bool = False):
    mail, accounts = mail_sync.load_settings(), mail_sync.connected()
    return render(request, "settings/page.html", {
        "nav": "settings", "profile": drafting.load_profile(), "masked_key": drafting.masked_key(),
        "jev_masked_key": jev.masked_key(), "mail": mail, "accounts": accounts, "app_names": {**mailbox.APP_NAMES, "outlook": "Classic Outlook"},
        "choosing": choose or not accounts,
        "outlook_found": getattr(request.app.state, "outlook_found", []),
        "sign_ins": [{"provider": p, "name": a.mail_name, "ready": a.configured()} for p, a in mailbox.SIGN_INS.items()],
    })


@router.post("/settings/profile")
def save_profile(sender_name: Annotated[str, Form()] = ""):
    drafting.save_profile({"sender_name": sender_name.strip()[:100]})
    return redirect("/settings", "Saved.")


@router.post("/settings/api-key")
def save_api_key(api_key: Annotated[str, Form()] = ""):
    try:
        drafting.save_api_key(api_key)
    except DraftError as e:
        return redirect("/settings", str(e), "error")
    return redirect("/settings", "API key saved. Click “Test key” to check it works.")


@router.post("/settings/api-key/test")
async def test_api_key():
    def check():
        import anthropic
        anthropic.Anthropic(api_key=drafting.api_key(), max_retries=0, timeout=20).models.list(limit=1)
    if not drafting.api_key():
        return redirect("/settings", "Add a key first.", "error")
    try:
        await run_in_threadpool(check)  # free call: lists models, generates nothing
    except Exception as e:
        name = type(e).__name__
        message = ("The key was rejected. Check you copied it completely." if name == "AuthenticationError"
                   else f"Couldn't check the key ({name}). Check your internet connection.")
        return redirect("/settings", message, "error")
    return redirect("/settings", "The key works. You can draft emails now.")


@router.post("/settings/typesafe-key")
def save_typesafe_key(api_key: Annotated[str, Form()] = ""):
    try:
        jev.save_api_key(api_key)
    except jev.JevError as e:
        return redirect("/settings", str(e), "error")
    return redirect("/settings", "TypeSafe key saved. Click “Test key” to check it works.")


@router.post("/settings/typesafe-key/test")
async def test_typesafe_key():
    try:
        await run_in_threadpool(jev.check_key)
    except jev.JevError as e:
        return redirect("/settings", str(e), "error")
    return redirect("/settings", "The TypeSafe key works. Jev is ready.")
