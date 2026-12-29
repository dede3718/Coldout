"""The email account: which address Coldout works from, what it may read, and "which campaign was this email about?".
The sync itself runs by itself in the background (services/mail_sync.py)."""
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlmodel import Session

from app import config
from app.db import get_session
from app.models import MailEvent
from app.services import google_auth, mail_sync, mailbox
from app.services.outlook import MailUnavailable
from app.web import hx_events, redirect, render

router = APIRouter()
SessionDep = Annotated[Session, Depends(get_session)]
CHOOSE = "/settings?choose=1#email"


@router.get("/sync")
def old_sync_page():
    """There used to be a page for this; the email account is now one line in Settings."""
    return redirect("/settings")


# ---- Choosing the address Coldout works from ------------------------------------------------------

@router.post("/sync/outlook")
def find_outlook_addresses(request: Request, session: SessionDep):
    """Look which addresses classic Outlook has. Only one: use it straight away."""
    try:
        found = mailbox.outlook_addresses(request.app.state.outlook_factory)
    except MailUnavailable as e:
        return redirect(CHOOSE, str(e), "error")
    if not found:
        return redirect(CHOOSE, "Classic Outlook has no email account yet. Add yours there first.", "error")
    request.app.state.outlook_found = found
    if len(found) > 1:
        return redirect(CHOOSE)
    return _use(session, "outlook", found[0])


@router.post("/sync/outlook/use")
def use_outlook_address(request: Request, session: SessionDep, address: Annotated[str, Form()]):
    if address not in getattr(request.app.state, "outlook_found", []):
        return redirect(CHOOSE, "Look for your Outlook addresses first.", "error")
    return _use(session, "outlook", address)


def _use(session: Session, provider: str, address: str):
    if mailbox.current()["provider"] == "google" and provider != "google":
        google_auth.forget()  # no longer needed: don't keep access to it
    mail_sync.use_account(session, provider, address)
    return redirect("/settings", f"Coldout now works from {address}.")


@router.post("/sync/google")
def sign_in_with_google(request: Request):
    """Google's page opens in your normal browser, where you're probably signed in already."""
    try:
        url = google_auth.start(f"http://127.0.0.1:{request.url.port or config.PORT}/sync/google/done")
    except MailUnavailable as e:
        return redirect(CHOOSE, str(e), "error")
    request.app.state.open_link(url)
    return redirect(CHOOSE, "Continue in your browser: Google is asking you to sign in.")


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
    return redirect("/settings", "Disconnected. Your contacts and history are still here.")


@router.post("/sync/settings")
def sync_settings(lookback_days: Annotated[str, Form()] = "14",
                  read_reply_text: Annotated[str, Form()] = "", read_calendar: Annotated[str, Form()] = ""):
    days = int(lookback_days) if lookback_days.isdigit() and 1 <= int(lookback_days) <= 90 else 14
    mail_sync.save_settings({"lookback_days": days, "read_reply_text": read_reply_text == "on",
                             "read_calendar": read_calendar == "on"})
    return redirect("/settings", "Saved.")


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
    return HTMLResponse("", headers=hx_events(toast=("Done: " + action.replace(" — ", ", ") + ".", "success"), contactsChanged=True))
