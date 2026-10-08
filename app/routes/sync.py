"""Outlook sync page: connect, sync now, auto-sync setting, and decisions for ambiguous emails."""
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlmodel import Session

from app.db import get_session
from app.models import Campaign, Contact, Enrollment, MailEvent, Stage
from app.services import mail_sync
from app.services.contacts import display_name
from app.services.outlook import OutlookUnavailable
from app.web import hx_events, redirect, render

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
def sync_page(request: Request, session: SessionDep):
    return render(request, "sync/page.html", {
        "nav": "sync", "settings": mail_sync.load_settings(), "running": mail_sync.is_running(),
        "reviews": _describe(session, mail_sync.pending_reviews(session)),
        "activity": _describe(session, mail_sync.recent_activity(session)),
    })


@router.post("/sync/connect")
def sync_connect(request: Request):
    try:
        with request.app.state.mail_source_factory() as source:
            accounts = source.accounts()
    except OutlookUnavailable as e:
        mail_sync.save_settings({"last_error": str(e)})
        return redirect("/sync", str(e), "error")
    mail_sync.save_settings({"enabled": True, "accounts": accounts, "last_error": None})
    who = ", ".join(accounts) if accounts else "your Outlook mailbox"
    return redirect("/sync", f"Connected to {who}. Click “Sync now” to check your sent emails.")


@router.post("/sync/disconnect")
def sync_disconnect():
    mail_sync.save_settings({"enabled": False})
    return redirect("/sync", "Outlook sync turned off. Nothing was deleted.")


@router.post("/sync/settings")
def sync_settings(auto: Annotated[str, Form()] = "", lookback_days: Annotated[str, Form()] = "14",
                  read_reply_text: Annotated[str, Form()] = "", read_calendar: Annotated[str, Form()] = ""):
    days = int(lookback_days) if lookback_days.isdigit() and 1 <= int(lookback_days) <= 90 else 14
    mail_sync.save_settings({"auto": auto == "on", "lookback_days": days, "read_reply_text": read_reply_text == "on",
                              "read_calendar": read_calendar == "on"})
    return redirect("/sync", "Sync settings saved.")


def _run(request: Request, session: Session) -> tuple[str, str]:
    settings = mail_sync.load_settings()
    if not settings["enabled"]:
        return "Connect Outlook first (Outlook sync page).", "error"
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
    message, kind = _run(request, session)
    if request.headers.get("hx-request"):
        return HTMLResponse("", headers=hx_events(toast=(message, kind), contactsChanged=kind == "success"))
    return redirect("/sync", message, kind)


@router.post("/sync/review/{event_id}")
def sync_review(event_id: int, request: Request, session: SessionDep, enrollment_id: Annotated[str, Form()] = ""):
    row = session.get(MailEvent, event_id)
    if row is None or row.status != "needs_review":
        raise HTTPException(404, "This email was already handled")
    action = mail_sync.resolve_review(session, row, int(enrollment_id) if enrollment_id.isdigit() else None,
                                      sorter=request.app.state.reply_sorter)
    return redirect("/sync", f"Done: {action}.")
