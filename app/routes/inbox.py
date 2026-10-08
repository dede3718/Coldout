"""The "Needs you" page: replies Jev didn't (or couldn't) sort, decided with one click."""
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlmodel import Session

from app.db import get_session
from app.models import Enrollment, Stage
from app.services import inbox as svc
from app.services import pipeline
from app.services.campaigns import ValidationError
from app.services.inbox import needs_you_count  # noqa: F401  (used by main.py for the sidebar badge)
from app.web import hx_events, render

router = APIRouter()
SessionDep = Annotated[Session, Depends(get_session)]


def _context(session: Session, oob: bool = True) -> dict:
    """oob: also update the sidebar badge (partial renders only)."""
    items, reviews = svc.decisions(session), svc.review_count(session)
    return {"nav": "inbox", "items": items, "reviews": reviews, "oob": oob, "count": len(items) + reviews}


@router.get("/inbox")
def inbox_page(request: Request, session: SessionDep):
    return render(request, "inbox/page.html", _context(session, oob=False))


@router.get("/inbox/list")
def inbox_list(request: Request, session: SessionDep):
    return render(request, "inbox/_list.html", _context(session))


@router.post("/inbox/{enrollment_id}/move")
def inbox_move(enrollment_id: int, request: Request, session: SessionDep, stage_id: Annotated[str, Form()] = ""):
    enrollment = session.get(Enrollment, enrollment_id)
    if enrollment is None or enrollment.archived_at is not None:
        raise HTTPException(404, "This contact is no longer in the campaign")
    if not stage_id.isdigit():
        return render(request, "inbox/_list.html", _context(session),
                      headers=hx_events(toast=("Pick a stage.", "error")))
    try:
        moved, token = pipeline.move_enrollments(session, [enrollment], int(stage_id))
    except ValidationError as e:
        return render(request, "inbox/_list.html", _context(session),
                      headers=hx_events(toast=(e.errors["stage"], "error")))
    stage = session.get(Stage, int(stage_id))
    undo = [{"label": "Undo", "url": f"/undo/{token}"}] if token else []
    return render(request, "inbox/_list.html", _context(session), headers=hx_events(
        toast=(f"Moved to “{stage.name}”.", "success", *undo), contactsChanged=True))
