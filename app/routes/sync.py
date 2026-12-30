"""The email account: which address Coldout works from, what it may read, and "which campaign was this email about?".
The sync itself runs by itself in the background (services/mail_sync.py)."""
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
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
CHOOSE = "/settings?choose=1#email"  # with the ways to connect an address unfolded
ACCOUNTS = "/settings#email"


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
    mailbox.use(session, provider, address)
    return redirect(ACCOUNTS, f"{address} is connected.")


def _sign_in(provider: str):
    if provider not in mailbox.SIGN_INS:
        raise HTTPException(404)
    return mailbox.SIGN_INS[provider]


@router.post("/sync/sign-in/{provider}")
def sign_in(provider: str, request: Request, address: Annotated[str, Form()] = ""):
    """Google's or Microsoft's page opens in your normal browser, where you're probably signed in already.
    address: signing in again, with the key that address was connected with."""
    return _open_sign_in(provider, request, _sign_in(provider).of(address).own_key() if address else None)


@router.post("/sync/google-key")
async def google_key(request: Request, key_file: Annotated[UploadFile, File()]):
    """Connect a Gmail address with a key of its own: the file Google gave you when you made it."""
    try:
        key = google_auth.read_key_file(await key_file.read(100_000))
    except MailUnavailable as e:
        return redirect(CHOOSE, str(e), "error")
    return _open_sign_in("google", request, key)


def _open_sign_in(provider: str, request: Request, own_key: dict | None):
    account = _sign_in(provider)
    try:
        url = account.start(request.url.port or config.PORT, f"/sync/{provider}/done", own_key)
    except MailUnavailable as e:
        return redirect(CHOOSE, str(e), "error")
    request.app.state.open_link(url)
    return redirect(CHOOSE, f"Continue in your browser: {account.name} is asking you to sign in.")


@router.get("/sync/{provider}/done")
def signed_in(provider: str, request: Request, session: SessionDep, state: str = "", code: str = "", error: str = ""):
    """They send your browser here after signing in."""
    account = _sign_in(provider)
    try:
        address, calendar = account.finish(state, code, error)
    except MailUnavailable as e:
        return render(request, "sync/signed_in.html", {"problem": str(e)}, status_code=400)
    mailbox.use(session, provider, address, read_calendar=calendar)
    return render(request, "sync/signed_in.html", {"address": address, "calendar": calendar})


@router.post("/sync/disconnect")
def sync_disconnect(session: SessionDep, address: Annotated[str, Form()] = ""):
    """address: which one. Without it, the default one."""
    address = address or mailbox.current()["address"]
    mailbox.disconnect(session, address)
    return redirect(ACCOUNTS, f"{address or 'Outlook'} is disconnected. Your contacts and history are still here.")


@router.post("/sync/default")
def sync_default(session: SessionDep, address: Annotated[str, Form()]):
    mail_sync.set_default(session, address)
    return redirect(ACCOUNTS, f"New campaigns now send from {address}.")


@router.post("/sync/settings")
def sync_settings(read_reply_text: Annotated[str, Form()] = "", read_calendar: Annotated[str, Form()] = ""):
    for account in mail_sync.connected() or [mail_sync.load_settings()]:
        mail_sync.save_settings({"read_reply_text": read_reply_text == "on",
                                 "read_calendar": read_calendar == "on" and account["calendar_granted"]},
                                account["address"])
    return redirect("/settings", "Saved.")


@router.post("/sync/nudge", status_code=204)
def sync_nudge():
    """The window came back to the front: check for new emails now."""
    if mail_sync.connected():
        mail_sync.nudge()


@router.post("/sync/review/{event_id}")
def sync_review(event_id: int, request: Request, session: SessionDep, enrollment_id: Annotated[str, Form()] = ""):
    row = session.get(MailEvent, event_id)
    if row is None or row.status != "needs_review":
        raise HTTPException(404, "This email was already handled")
    action = mail_sync.resolve_review(session, row, int(enrollment_id) if enrollment_id.isdigit() else None,
                                      sorter=request.app.state.reply_sorter)
    return HTMLResponse("", headers=hx_events(toast=("Done: " + action.replace(" — ", ", ") + ".", "success"), contactsChanged=True))
