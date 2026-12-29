"""Email account page: which address Coldout works from, and decisions for ambiguous emails."""
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlmodel import Session

from app import config
from app.db import get_session
from app.models import Campaign, Contact, Enrollment, MailEvent, Stage
from app.services import google_auth, mail_sync, mailbox
from app.services.contacts import display_name
from app.services.outlook import MailUnavailable
from app.web import redirect, render

router = APIRouter()
SessionDep = Annotated[Session, Depends(get_session)]


def _describe(session: Session, rows: list[MailEvent]) -> list[dict]:
    """Attach contact names and campaign/stage names for the templates."""
    out = []
    for row in rows:
        contact = session.get(Contact, row.contact_id)
        enrollment = session.get(Enrollment, row.enrollment_id) if row.enrollment_id else None
        campaign = session.get(Campaign, enrollment.campaign_id) if enrollment else None
        options = []
        for enrollment_id in row.candidates:
            e = session.get(Enrollment, enrollment_id)
            if e is not None and e.archived_at is None:
                options.append({"id": e.id, "campaign": session.get(Campaign, e.campaign_id),
                                "stage": session.get(Stage, e.stage_id)})
        out.append({"row": row, "name": display_name(contact) if contact else "Deleted contact",
                    "email": contact.email if contact else "", "campaign": campaign, "options": options})
    return out


@router.get("/sync")
def sync_page(request: Request, session: SessionDep, choose: bool = False):
    settings = mail_sync.load_settings()
    return render(request, "sync/page.html", {
        "nav": "sync", "settings": settings, "choosing": choose or not settings["enabled"],
        "outlook_found": getattr(request.app.state, "outlook_found", []),
        "google_ready": google_auth.configured(),
        "reviews": _describe(session, mail_sync.pending_reviews(session)),
        "activity": _describe(session, mail_sync.recent_activity(session)),
    })


# ---- Choosing the address Coldout works from ------------------------------------------------------

@router.post("/sync/outlook")
def find_outlook_addresses(request: Request, session: SessionDep):
    """Look which addresses classic Outlook has. Only one: use it straight away."""
    try:
        found = mailbox.outlook_addresses(request.app.state.outlook_factory)
    except MailUnavailable as e:
        return redirect("/sync?choose=1", str(e), "error")
    if not found:
        return redirect("/sync?choose=1", "Classic Outlook has no email account yet. Add yours there first.", "error")
    request.app.state.outlook_found = found
    if len(found) > 1:
        return redirect("/sync?choose=1")
    return _use(session, "outlook", found[0])


@router.post("/sync/outlook/use")
def use_outlook_address(request: Request, session: SessionDep, address: Annotated[str, Form()]):
    if address not in getattr(request.app.state, "outlook_found", []):
        return redirect("/sync?choose=1", "Look for your Outlook addresses first.", "error")
    return _use(session, "outlook", address)


def _use(session: Session, provider: str, address: str):
    if mailbox.current()["provider"] == "google" and provider != "google":
        google_auth.forget()  # no longer needed: don't keep access to it
    mail_sync.use_account(session, provider, address)
    return redirect("/sync", f"Coldout now works from {address}.")


@router.post("/sync/google")
def sign_in_with_google(request: Request):
    """Google's page opens in your normal browser, where you're probably signed in already."""
    try:
        url = google_auth.start(f"http://127.0.0.1:{request.url.port or config.PORT}/sync/google/done")
    except MailUnavailable as e:
        return redirect("/sync?choose=1", str(e), "error")
    request.app.state.open_link(url)
    return redirect("/sync?choose=1", "Continue in your browser: Google is asking you to sign in.")


@router.get("/sync/google/done")
def google_signed_in(request: Request, session: SessionDep, state: str = "", code: str = "", error: str = ""):
    """Google sends your browser here after signing in."""
    try:
        address, calendar = google_auth.finish(state, code, error)
    except MailUnavailable as e:
        return render(request, "sync/signed_in.html", {"problem": str(e)}, status_code=400)
    mail_sync.use_account(session, "google", address, read_calendar=calendar)
    return render(request, "sync/signed_in.html", {"address": address, "calendar": calendar})


@router.post("/sync/disconnect")
def sync_disconnect():
    mailbox.sign_out()
    return redirect("/sync", "Disconnected. Your contacts and history are still here.")


@router.post("/sync/settings")
def sync_settings(lookback_days: Annotated[str, Form()] = "14",
                  read_reply_text: Annotated[str, Form()] = "", read_calendar: Annotated[str, Form()] = ""):
    days = int(lookback_days) if lookback_days.isdigit() and 1 <= int(lookback_days) <= 90 else 14
    mail_sync.save_settings({"lookback_days": days, "read_reply_text": read_reply_text == "on",
                             "read_calendar": read_calendar == "on"})
    return redirect("/sync", "Saved.")


@router.post("/sync/nudge", status_code=204)
def sync_nudge():
    """The window came back to the front: check for new emails now."""
    if mail_sync.load_settings()["enabled"]:
        mail_sync.nudge()


@router.post("/sync/review/{event_id}")
def sync_review(event_id: int, request: Request, session: SessionDep, enrollment_id: Annotated[str, Form()] = ""):
    row = session.get(MailEvent, event_id)
    if row is None or row.status != "needs_review":
        raise HTTPException(404, "This email was already handled")
    action = mail_sync.resolve_review(session, row, int(enrollment_id) if enrollment_id.isdigit() else None,
                                      sorter=request.app.state.reply_sorter)
    return redirect("/sync", f"Done: {action}.")
