"""People your contacts referred you to: add them to the campaign, or not. Replies themselves are sorted in
the campaign's Replied stage (routes/contacts.py)."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from sqlmodel import Session

from app.db import get_session
from app.models import Campaign, Contact, Enrollment, Referral
from app.services import referrals
from app.services.contacts import display_name
from app.web import hx_events, redirect

router = APIRouter()
SessionDep = Annotated[Session, Depends(get_session)]


@router.get("/inbox")
def old_needs_you_page():
    """There used to be a "Needs you" page; replies are now sorted inside their campaign."""
    return redirect("/campaigns")


def _pending(session: Session, referral_id: int) -> Referral:
    referral = session.get(Referral, referral_id)
    if referral is None or referral.status != "pending":
        raise HTTPException(404, "This suggestion was already handled")
    return referral


@router.post("/referrals/{referral_id}/add")
def referral_add(referral_id: int, session: SessionDep):
    referral = _pending(session, referral_id)
    contact, added = referrals.add_contact(session, referral, commit=False)
    declined = referrals.decline_referrer(session, referral)
    session.commit()
    enrollment = session.get(Enrollment, referral.enrollment_id)
    campaign = session.get(Campaign, enrollment.campaign_id)
    name = display_name(contact)
    message = (f"{name} added to “{campaign.name}” (To contact)." if added
               else f"{name} was already in “{campaign.name}”.")
    if declined is not None:
        message += f" {display_name(session.get(Contact, enrollment.contact_id))} moved to {declined.name}."
    return HTMLResponse("", headers=hx_events(toast=(message, "success"), contactsChanged=True))


@router.post("/referrals/{referral_id}/dismiss")
def referral_dismiss(referral_id: int, session: SessionDep):
    referral = _pending(session, referral_id)
    referral.status = "dismissed"
    session.add(referral)
    session.commit()
    return HTMLResponse("", headers=hx_events(toast=("Suggestion dismissed.", "success"), contactsChanged=True))
