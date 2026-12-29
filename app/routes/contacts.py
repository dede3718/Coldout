"""Contacts: campaign table, side panel (view/edit), manual add, and the global contact list."""
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlmodel import Session, select

from app.db import get_session
from app.models import Campaign, Company, Contact, Enrollment, Stage, utcnow
from app.routes.drafts import email_context
from app.services.drafting import DraftError
from app.services import campaigns as camp_svc
from app.services import contacts as svc
from app.services import calendar_sync, draft_jobs, drafting, pipeline, referrals, undo
from app.services.campaigns import ValidationError
from app.services.contacts import ContactForm
from app.web import hx_events, redirect, render

router = APIRouter()
SessionDep = Annotated[Session, Depends(get_session)]


def _campaign(session: Session, campaign_id: int) -> Campaign:
    campaign = session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(404, "Campaign not found")
    return campaign


def _enrollment(session: Session, enrollment_id: int) -> Enrollment:
    enrollment = session.get(Enrollment, enrollment_id)
    if enrollment is None or enrollment.archived_at is not None:
        raise HTTPException(404, "This contact is no longer in the campaign")
    return enrollment


def _contact(session: Session, contact_id: int) -> Contact:
    contact = session.get(Contact, contact_id)
    if contact is None or contact.archived_at is not None:
        raise HTTPException(404, "Contact not found")
    return contact


# ---- Campaign page: stage tabs + contact list ---------------------------------------------

def _list_ctx(session: Session, campaign: Campaign, q: str, stage: str, sort: str) -> dict:
    """Everything the campaign page, its list and its stage tabs need (also runs the follow-up rule)."""
    pipeline.apply_follow_up_rule(session, campaign)
    calendar_sync.apply_meetings_done(session)  # meetings that ended since the last sync
    stages = camp_svc.get_stages(session, campaign.id)
    stage_id = int(stage) if stage.isdigit() and any(s.id == int(stage) for s in stages) else None
    sort = sort if sort in svc.SORTS else ("waiting" if stage_id and _is_waiting_stage(stages, stage_id) else "added")
    rows = svc.campaign_rows(session, campaign.id, q, stage_id, sort)
    counts = camp_svc.stage_counts(session, campaign.id)
    total = sum(counts.values())
    return {
        "campaign": campaign, "stages": stages, "rows": rows, "q": q, "stage_id": stage_id,
        "sort": sort, "sorts": svc.SORTS, "counts": counts, "total": total,
        "tab_total": counts.get(stage_id, 0) if stage_id else total,
        "status": {r.enrollment.id: pipeline.card_status(r.enrollment, r.stage, campaign) for r in rows},
        "pipeline": pipeline.pipeline_status(session, campaign),
        "drafted": {m.enrollment_id for m in draft_jobs.drafts_to_review(session, campaign.id)},
        "draft_cost": drafting.estimate_draft_cost(session, campaign),
        "next_meetings": calendar_sync.next_meetings(session, campaign.id),
    }


def _is_waiting_stage(stages, stage_id) -> bool:
    """In Contacted / Follow-up due, show who has waited longest first."""
    return any(s.id == stage_id and s.system_role in ("contacted", "follow_up", "their_turn") for s in stages)


@router.get("/campaigns/{campaign_id}")
def campaign_contacts(campaign_id: int, request: Request, session: SessionDep,
                      q: str = "", stage: str = "", sort: str = ""):
    campaign = _campaign(session, campaign_id)
    return render(request, "campaigns/contacts.html", {
        **_list_ctx(session, campaign, q, stage, sort), "nav": "campaigns", "tab": "contacts"})


@router.get("/campaigns/{campaign_id}/rows")
def campaign_rows(campaign_id: int, request: Request, session: SessionDep,
                  q: str = "", stage: str = "", sort: str = ""):
    campaign = _campaign(session, campaign_id)
    return render(request, "contacts/_rows.html", {
        **_list_ctx(session, campaign, q, stage, sort), "oob": True})


@router.get("/campaigns/{campaign_id}/stage-tabs")
def campaign_stage_tabs(campaign_id: int, request: Request, session: SessionDep,
                        q: str = "", stage: str = "", sort: str = ""):
    campaign = _campaign(session, campaign_id)
    return render(request, "contacts/_stage_tabs.html", _list_ctx(session, campaign, q, stage, sort))


@router.get("/campaigns/{campaign_id}/table")
def campaign_table_redirect(campaign_id: int, request: Request):
    """The old Table view is now the "All" tab of the campaign page."""
    query = f"?{request.url.query}" if request.url.query else ""
    return redirect(f"/campaigns/{campaign_id}{query}")


# ---- Panel: one contact within a campaign -------------------------------------------------

def _panel(request: Request, session: Session, enrollment: Enrollment, form: ContactForm | None = None,
           status_code: int = 200, headers: dict | None = None):
    contact = session.get(Contact, enrollment.contact_id)
    company = session.get(Company, contact.company_id) if contact.company_id else None
    campaign = session.get(Campaign, enrollment.campaign_id)
    return render(request, "contacts/_panel.html", {
        "enrollment": enrollment, "contact": contact, "company": company, "campaign": campaign,
        "history": pipeline.history(session, enrollment),
        "status": pipeline.card_status(enrollment, session.get(Stage, enrollment.stage_id), campaign),
        "stages": camp_svc.get_stages(session, enrollment.campaign_id),
        "form": form or ContactForm.from_contact(contact, company),
        "shared_company": svc.company_contact_count(session, contact.company_id) > 1,
        "other_campaigns": [c for c in svc.contact_campaigns(session, contact.id)
                            if c[0].id != enrollment.campaign_id],
        "company_names": svc.company_names(session), "name": svc.display_name(contact),
        "meetings": calendar_sync.meetings_for(session, enrollment.id),
        "referrals": referrals.for_enrollment(session, enrollment.id),
        **email_context(session, enrollment),
    }, status_code=status_code, headers=headers)


@router.get("/enrollments/{enrollment_id}/panel")
def enrollment_panel(enrollment_id: int, request: Request, session: SessionDep):
    return _panel(request, session, _enrollment(session, enrollment_id))


@router.post("/enrollments/{enrollment_id}/contact")
async def enrollment_save(enrollment_id: int, request: Request, session: SessionDep):
    enrollment = _enrollment(session, enrollment_id)
    contact = session.get(Contact, enrollment.contact_id)
    form = ContactForm.from_mapping(await request.form())
    try:
        clean = form.validate()
        if svc.email_taken(session, clean["email"], exclude_id=contact.id):
            form.errors = {"email": "Another contact already uses this email."}
            raise ValidationError(form.errors)
    except ValidationError:
        return _panel(request, session, enrollment, form, status_code=200,
                      headers=hx_events(toast=("Please fix the highlighted fields.", "error")))
    svc.apply_to_contact(session, contact, clean, "overwrite")
    session.commit()
    return _panel(request, session, enrollment,
                  headers=hx_events(toast=("Contact saved.", "success"), contactsChanged=True))


def _undo_action(token: str | None) -> list:
    return [{"label": "Undo", "url": f"/undo/{token}"}] if token else []


def _move_events(session: Session, moved: list[Enrollment], stage_id: int, token: str | None) -> dict:
    if not moved:
        return {}
    stage = session.get(Stage, stage_id)
    who = (svc.display_name(session.get(Contact, moved[0].contact_id)) if len(moved) == 1
           else f"{len(moved)} contacts")
    return {"toast": (f"Moved {who} to “{stage.name}”.", "success", *_undo_action(token)),
            "contactsChanged": True}


@router.post("/enrollments/{enrollment_id}/stage")
def enrollment_stage(enrollment_id: int, request: Request, session: SessionDep,
                     stage_id: Annotated[int, Form()]):
    """Stage picker in the side panel."""
    enrollment = _enrollment(session, enrollment_id)
    try:
        moved, token = pipeline.move_enrollments(session, [enrollment], stage_id)
    except ValidationError as e:
        return _panel(request, session, enrollment, headers=hx_events(toast=(e.errors["stage"], "error")))
    return _panel(request, session, enrollment, headers=hx_events(**_move_events(session, moved, stage_id, token)))


@router.post("/enrollments/{enrollment_id}/move")
def enrollment_move(enrollment_id: int, session: SessionDep, stage_id: Annotated[int, Form()]):
    """Drag and drop on the board."""
    enrollment = _enrollment(session, enrollment_id)
    try:
        moved, token = pipeline.move_enrollments(session, [enrollment], stage_id)
    except ValidationError as e:
        return HTMLResponse("", headers=hx_events(toast=(e.errors["stage"], "error"), contactsChanged=True))
    return HTMLResponse("", headers=hx_events(**_move_events(session, moved, stage_id, token)))


@router.post("/enrollments/{enrollment_id}/remove")
def enrollment_remove(enrollment_id: int, session: SessionDep):
    enrollment = _enrollment(session, enrollment_id)
    name = svc.display_name(session.get(Contact, enrollment.contact_id))
    token = pipeline.remove_enrollments(session, [enrollment])
    return HTMLResponse("", headers=hx_events(
        toast=(f"{name} removed from this campaign. The contact itself is kept.", "success", *_undo_action(token)),
        contactsChanged=True, closeDrawer={"contact": enrollment.contact_id}))


@router.post("/campaigns/{campaign_id}/bulk")
async def campaign_bulk(campaign_id: int, request: Request, session: SessionDep):
    """Table selection: move many contacts to a stage, or remove them from the campaign."""
    _campaign(session, campaign_id)
    form = await request.form()
    ids = {int(v) for v in form.getlist("ids") if str(v).isdigit()}
    enrollments = [e for e in session.exec(select(Enrollment).where(Enrollment.id.in_(ids)))
                   if e.campaign_id == campaign_id and e.archived_at is None] if ids else []
    if not enrollments:
        return HTMLResponse("", headers=hx_events(toast=("Select at least one contact.", "error")))
    action = form.get("action")
    if action == "draft":
        return _start_drafting(request, session, campaign_id, enrollments)
    if action == "remove":
        token = pipeline.remove_enrollments(session, enrollments)
        return HTMLResponse("", headers=hx_events(
            toast=(f"{len(enrollments)} contacts removed from this campaign.", "success", *_undo_action(token)),
            contactsChanged=True, selectionDone=True))
    stage_id = str(form.get("stage_id", ""))
    if action != "move" or not stage_id.isdigit():
        return HTMLResponse("", headers=hx_events(toast=("Pick a stage to move them to.", "error")))
    try:
        moved, token = pipeline.move_enrollments(session, enrollments, int(stage_id))
    except ValidationError as e:
        return HTMLResponse("", headers=hx_events(toast=(e.errors["stage"], "error")))
    events = _move_events(session, moved, int(stage_id), token) or {
        "toast": ("They're already in that stage.", "success")}
    return HTMLResponse("", headers=hx_events(**events, selectionDone=True))


def _start_drafting(request: Request, session: Session, campaign_id: int, enrollments: list[Enrollment]):
    writer = request.app.state.draft_writer
    if not getattr(writer, "available", lambda: True)():
        return HTMLResponse("", headers=hx_events(toast=("Add your Anthropic API key in Settings first.", "error")))
    todo, skipped = draft_jobs.eligible(session, enrollments)
    skipped_note = (" Skipped: " + ", ".join(f"{n} {why}" for why, n in skipped.items()) + ".") if skipped else ""
    if not todo:
        return HTMLResponse("", headers=hx_events(toast=("Nobody to draft for." + skipped_note, "error")))
    if len(todo) > draft_jobs.MAX_PER_RUN:
        return HTMLResponse("", headers=hx_events(toast=(
            f"That's {len(todo)} drafts; please pick at most {draft_jobs.MAX_PER_RUN} at a time.", "error")))
    try:
        draft_jobs.start(request.app.state.engine, campaign_id, [e.id for e in todo], writer,
                         inline=request.app.state.run_jobs_inline)
    except DraftError as e:
        return HTMLResponse("", headers=hx_events(toast=(str(e), "error")))
    n = len(todo)
    return HTMLResponse("", headers=hx_events(
        toast=(f"Claude is writing {n} draft{'s' if n != 1 else ''}. Keep working, they'll appear as they're ready."
               + skipped_note, "success"),
        selectionDone=True, draftJobChanged=True))


@router.get("/campaigns/{campaign_id}/draft-job")
def draft_job_status(campaign_id: int, request: Request, session: SessionDep):
    """Progress banner on the campaign page: writing / ready to review. Polls while a run is going."""
    campaign = _campaign(session, campaign_id)
    job = draft_jobs.current(campaign_id)
    events = {}
    if job is not None and job.finished and not job.announced:
        job.announced = True
        message = f"{job.done} draft{'s' if job.done != 1 else ''} ready to review."
        if job.skipped:
            message += f" {job.skipped} skipped: they changed meanwhile (new draft, reply...)."
        if job.stopped:
            message = f"Stopped after {job.done} draft{'s' if job.done != 1 else ''}: {job.stopped}"
        events = {"toast": (message, "error" if job.stopped else "success"), "contactsChanged": True}
    return render(request, "contacts/_draft_job.html", {
        "campaign": campaign, "job": job, "to_review": len(draft_jobs.drafts_to_review(session, campaign_id)),
    }, headers=hx_events(**events))


@router.post("/undo/{token}")
def undo_action(token: str, session: SessionDep):
    result = pipeline.apply_undo(session, token)
    if result is None:
        return HTMLResponse("", headers=hx_events(toast=("Too late to undo that.", "error")))
    if not result.restored:
        return HTMLResponse("", headers=hx_events(
            toast=("Not undone: something changed since, for example a newer move or reply.", "error"),
            contactsChanged=True))
    message = "Undone." + (f" {result.changed_since} changed since and stayed where they are."
                           if result.changed_since else "")
    return HTMLResponse("", headers=hx_events(toast=(message, "success"), contactsChanged=True))


# ---- Manual add ---------------------------------------------------------------------------

@router.get("/campaigns/{campaign_id}/contacts/new")
def contact_new(campaign_id: int, request: Request, session: SessionDep):
    campaign = _campaign(session, campaign_id)
    return render(request, "contacts/_new.html", {
        "campaign": campaign, "form": ContactForm(), "company_names": svc.company_names(session),
    })


@router.post("/campaigns/{campaign_id}/contacts")
async def contact_create(campaign_id: int, request: Request, session: SessionDep):
    campaign = _campaign(session, campaign_id)
    data = await request.form()
    form = ContactForm.from_mapping(data)
    ctx = {"campaign": campaign, "form": form, "company_names": svc.company_names(session)}
    try:
        clean = form.validate()
    except ValidationError:
        return render(request, "contacts/_new.html", ctx,
                      headers=hx_events(toast=("Please fix the highlighted fields.", "error")))

    existing = svc.find_existing_contact(session, clean["email"], clean["first_name"],
                                         clean["last_name"], clean["company"])
    if existing and data.get("use_existing") != str(existing.id):
        company = session.get(Company, existing.company_id) if existing.company_id else None
        memberships = svc.contact_campaigns(session, existing.id)
        here = next((en for camp, _, en in memberships if camp.id == campaign_id), None)
        return render(request, "contacts/_new.html", {
            **ctx, "duplicate": existing, "duplicate_name": svc.display_name(existing),
            "duplicate_company": company.name if company else "",
            "duplicate_campaigns": memberships, "duplicate_here": here,
        })

    if existing:
        contact = svc.apply_to_contact(session, existing, clean, "fill")
    else:
        contact = svc.apply_to_contact(session, Contact(), clean, "overwrite")
    enrollment, added = svc.enroll(session, campaign_id, contact)
    session.commit()
    name = svc.display_name(contact)
    message = f"{name} added to the campaign." if added else f"{name} was already in this campaign."
    return _panel(request, session, enrollment,
                  headers=hx_events(toast=(message, "success"), contactsChanged=True))


# ---- All contacts (across campaigns) ------------------------------------------------------

@router.get("/contacts")
def contacts_list(request: Request, session: SessionDep, q: str = "", sort: str = "name"):
    rows = svc.all_contact_rows(session, q, sort)
    return render(request, "contacts/list.html", {
        "rows": rows, "q": q, "sort": sort, "nav": "contacts",
        "total": len(svc.all_contact_rows(session)),
    })


@router.get("/contacts/rows")
def contacts_list_rows(request: Request, session: SessionDep, q: str = "", sort: str = "name"):
    rows = svc.all_contact_rows(session, q, sort)
    return render(request, "contacts/_list_rows.html", {
        "rows": rows, "q": q, "oob_count": True, "total": len(svc.all_contact_rows(session)),
    })


def _contact_panel(request: Request, session: Session, contact: Contact,
                   form: ContactForm | None = None, headers: dict | None = None):
    company = session.get(Company, contact.company_id) if contact.company_id else None
    memberships = [m for m in svc.contact_campaigns(session, contact.id) if m[0].archived_at is None]
    joined = {camp.id for camp, _, _ in memberships}
    return render(request, "contacts/_contact_panel.html", {
        "contact": contact, "company": company, "name": svc.display_name(contact),
        "form": form or ContactForm.from_contact(contact, company),
        "campaigns": memberships,
        "available_campaigns": [c for c in camp_svc.list_campaigns(session) if c.id not in joined],
        "has_campaigns": bool(camp_svc.list_campaigns(session)),
        "shared_company": svc.company_contact_count(session, contact.company_id) > 1,
        "company_names": svc.company_names(session),
    }, headers=headers)


@router.get("/contacts/{contact_id}/panel")
def contact_panel(contact_id: int, request: Request, session: SessionDep):
    return _contact_panel(request, session, _contact(session, contact_id))


# Registered before /contacts/{contact_id} so "bulk-delete" isn't taken for a contact id.
@router.post("/contacts/bulk-delete")
async def contacts_bulk_delete(request: Request, session: SessionDep):
    """All contacts: delete the ticked contacts (hidden everywhere, recoverable with Undo)."""
    form = await request.form()
    ids = {int(v) for v in form.getlist("ids") if str(v).isdigit()}
    contacts = [c for c in session.exec(select(Contact).where(Contact.id.in_(ids))) if c.archived_at is None] \
        if ids else []
    if not contacts:
        return HTMLResponse("", headers=hx_events(toast=("Select at least one contact.", "error")))
    now = utcnow()
    for contact in contacts:
        contact.archived_at = now
        session.add(contact)
    session.commit()
    token = undo.register("contacts_delete", [{"id": c.id} for c in contacts])
    n = len(contacts)
    return HTMLResponse("", headers=hx_events(
        toast=(f"{n} contact{'s' if n != 1 else ''} deleted from all contacts and campaigns.", "success",
               {"label": "Undo", "url": f"/contacts/bulk-delete/undo/{token}"}),
        contactsChanged=True, selectionDone=True, closeDrawer=True))


@router.post("/contacts/bulk-delete/undo/{token}")
def contacts_bulk_delete_undo(token: str, session: SessionDep):
    entry = undo.pop(token)
    if entry is None or entry[0] != "contacts_delete":
        return HTMLResponse("", headers=hx_events(toast=("Too late to undo that.", "error")))
    contacts = [session.get(Contact, snap["id"]) for snap in entry[1]]
    for contact in contacts:
        if contact is not None:
            contact.archived_at = None
            session.add(contact)
    session.commit()
    n = len(contacts)
    return HTMLResponse("", headers=hx_events(
        toast=(f"{n} contact{'s' if n != 1 else ''} restored.", "success"), contactsChanged=True))


@router.post("/contacts/{contact_id}")
async def contact_save(contact_id: int, request: Request, session: SessionDep):
    contact = _contact(session, contact_id)
    form = ContactForm.from_mapping(await request.form())
    try:
        clean = form.validate()
        if svc.email_taken(session, clean["email"], exclude_id=contact.id):
            form.errors = {"email": "Another contact already uses this email."}
            raise ValidationError(form.errors)
    except ValidationError:
        return _contact_panel(request, session, contact, form,
                              headers=hx_events(toast=("Please fix the highlighted fields.", "error")))
    svc.apply_to_contact(session, contact, clean, "overwrite")
    session.commit()
    return _contact_panel(request, session, contact,
                          headers=hx_events(toast=("Contact saved.", "success"), contactsChanged=True))


@router.post("/contacts/{contact_id}/enroll")
def contact_enroll(contact_id: int, request: Request, session: SessionDep,
                   campaign_id: Annotated[str, Form()] = ""):
    contact = _contact(session, contact_id)
    campaign = session.get(Campaign, int(campaign_id)) if campaign_id.isdigit() else None
    if campaign is None or campaign.archived_at is not None:
        return _contact_panel(request, session, contact,
                              headers=hx_events(toast=("Pick a campaign first.", "error")))
    _, added = svc.enroll(session, campaign.id, contact)
    session.commit()
    name = svc.display_name(contact)
    message = (f"{name} added to “{campaign.name}” (To contact)." if added
               else f"{name} is already in “{campaign.name}”.")
    return _contact_panel(request, session, contact,
                          headers=hx_events(toast=(message, "success"), contactsChanged=True))


@router.post("/contacts/{contact_id}/archive")
def contact_archive(contact_id: int, session: SessionDep):
    """The UI's "Delete contact": hidden from every campaign and list, but recoverable (Undo)."""
    contact = _contact(session, contact_id)
    contact.archived_at = utcnow()
    session.add(contact)
    session.commit()
    return HTMLResponse("", headers=hx_events(
        toast=(f"{svc.display_name(contact)} deleted from all contacts and campaigns.", "success",
               {"label": "Undo", "url": f"/contacts/{contact.id}/restore"}),
        contactsChanged=True, closeDrawer={"contact": contact.id}))


@router.post("/contacts/{contact_id}/restore")
def contact_restore(contact_id: int, session: SessionDep):
    contact = session.get(Contact, contact_id)
    if contact is None:
        raise HTTPException(404, "Contact not found")
    contact.archived_at = None
    session.add(contact)
    session.commit()
    return HTMLResponse("", headers=hx_events(
        toast=(f"{svc.display_name(contact)} restored.", "success"), contactsChanged=True))
