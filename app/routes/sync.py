"""The email account: connect it, choose what is read, and answer "which campaign was this email about?".
The sync itself runs by itself in the background (services/mail_sync.py)."""
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlmodel import Session

from app.db import get_session
from app.models import MailEvent
from app.services import mail_sync
from app.services.outlook import OutlookUnavailable
from app.web import hx_events, redirect

router = APIRouter()
SessionDep = Annotated[Session, Depends(get_session)]


@router.get("/sync")
def old_sync_page():
    """There used to be an "Outlook sync" page; the email account is now one line in Settings."""
    return redirect("/settings")


@router.get("/sync/state")
def sync_state():
    """Changes after every sync, so an open page knows when to refresh its list."""
    return {"last_sync": mail_sync.load_settings()["last_sync"]}


@router.post("/sync/connect")
def sync_connect(request: Request):
    try:
        with request.app.state.mail_source_factory() as source:
            accounts = source.accounts()
    except OutlookUnavailable as e:
        mail_sync.save_settings({"last_error": str(e)})
        return redirect("/settings", str(e), "error")
    mail_sync.save_settings({"enabled": True, "auto": True, "accounts": accounts, "last_error": None})
    who = ", ".join(accounts) if accounts else "your Outlook mailbox"
    return redirect("/settings", f"Connected to {who}. Coldout keeps itself up to date from now on.")


@router.post("/sync/disconnect")
def sync_disconnect():
    mail_sync.save_settings({"enabled": False})
    return redirect("/settings", "Email account disconnected. Nothing was deleted.")


@router.post("/sync/settings")
def sync_settings(read_reply_text: Annotated[str, Form()] = "", read_calendar: Annotated[str, Form()] = ""):
    mail_sync.save_settings({"auto": True, "read_reply_text": read_reply_text == "on",
                             "read_calendar": read_calendar == "on"})
    return redirect("/settings", "Saved.")


def _run(request: Request, session: Session) -> tuple[str, str]:
    settings = mail_sync.load_settings()
    if not settings["enabled"]:
        return "Connect your email account in Settings first.", "error"
    try:
        report = mail_sync.run_sync(session, request.app.state.mail_source_factory,
                                    sorter=request.app.state.reply_sorter)
    except RuntimeError as e:
        return str(e), "error"
    except OutlookUnavailable as e:
        return str(e), "error"
    except Exception as e:  # unexpected Outlook/COM failure: show it, keep the app running
        return f"The sync failed: {e}", "error"
    return report.summary(), "success"


@router.post("/sync/run")
def sync_run(request: Request, session: SessionDep):
    """"Try again" in Settings, after a sync that failed."""
    message, kind = _run(request, session)
    if request.headers.get("hx-request"):
        return HTMLResponse("", headers=hx_events(toast=(message, kind), contactsChanged=kind == "success"))
    return redirect("/settings", message, kind)


@router.post("/sync/review/{event_id}")
def sync_review(event_id: int, request: Request, session: SessionDep, enrollment_id: Annotated[str, Form()] = ""):
    row = session.get(MailEvent, event_id)
    if row is None or row.status != "needs_review":
        raise HTTPException(404, "This email was already handled")
    action = mail_sync.resolve_review(session, row, int(enrollment_id) if enrollment_id.isdigit() else None,
                                      sorter=request.app.state.reply_sorter)
    return HTMLResponse("", headers=hx_events(toast=(f"Done: {action}.", "success"), contactsChanged=True))
