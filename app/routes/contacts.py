"""Contacts: campaign table, side panel (view/edit), manual add, and reusing people from another campaign."""
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlmodel import Session, select

from app.db import get_session
from app.models import Campaign, Company, Contact, Enrollment, Message, Stage, utcnow
from app.routes.drafts import email_context
from app.services.drafting import DraftError
from app.services import campaigns as camp_svc
from app.services import contacts as svc
from app.services import calendar_sync, draft_jobs, drafting, inbox, pipeline, referrals, sending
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
    """Everything the campaign page, its list and its stage tabs need."""
    calendar_sync.apply_meetings_done(session)  # meetings that ended since the last sync
    stages = camp_svc.get_stages(session, campaign.id)
    stage_id = int(stage) if stage.isdigit() and any(s.id == int(stage) for s in stages) else None
    sort = sort if sort in svc.SORTS else ("waiting" if stage_id and _is_waiting_stage(stages, stage_id) else "added")
    rows = svc.campaign_rows(session, campaign.id, q, stage_id, sort)
    counts = camp_svc.stage_counts(session, campaign.id)
    total = sum(counts.values())
    stage_now = next((s for s in stages if s.id == stage_id), None)
    role = stage_now.system_role if stage_now else None
    drafted = {m.enrollment_id for m in draft_jobs.drafts_to_review(session, campaign.id)}
    shown = {r.enrollment.id for r in rows}
    status = {r.enrollment.id: pipeline.card_status(r.enrollment, r.stage, campaign) for r in rows}
    return {
        "stage": stage_now,
        "replies": [i for i in inbox.decisions(session, campaign.id) if i.enrollment.id in shown]
                   if role == "replied" else None,
        "referral_items": inbox.referral_items(session, campaign.id),
        "questions": inbox.mail_questions(session, campaign.id),
        "to_draft": _to_draft(session, [r for r in rows if role == "new" or status[r.enrollment.id]["follow_up_due"]], drafted)
                    if role in ("new", *pipeline.WAITING_ROLES) else [],
        "campaign": campaign, "stages": stages, "rows": rows, "q": q, "stage_id": stage_id,
        "sort": sort, "sorts": svc.SORTS, "counts": counts, "total": total,
        "tab_total": counts.get(stage_id, 0) if stage_id else total,
        "status": status,
        "pipeline": pipeline.pipeline_status(session, campaign),
        "drafted": drafted, "said": _last_said(session, shown),
        "next_meetings": calendar_sync.next_meetings(session, campaign.id),
        "referred_by": referrals.referred_by(session, campaign.id),
    }


def _last_said(session: Session, enrollment_ids: set[int]) -> dict[int, str]:
    """What each person wrote, where the last word is theirs: {enrollment id: their email, shortened}."""
    last = {}
    for m in session.exec(select(Message).where(
            Message.enrollment_id.in_(enrollment_ids), Message.status.in_(("sent", "received")),
            Message.archived_at.is_(None)).order_by(Message.sent_at, Message.id)):
        last[m.enrollment_id] = m
    return {id: " ".join(m.body.split())[:160] for id, m in last.items() if m.direction == "in" and m.body}


def _to_draft(session: Session, rows: list, drafted: set[int]) -> list[int]:
    """Who "Draft N emails" is for: people shown here with an address and no draft yet, one run's worth."""
    opened = set(session.exec(select(Message.enrollment_id).where(
        Message.enrollment_id.in_([r.enrollment.id for r in rows]), Message.status == "approved",
        Message.archived_at.is_(None))))
    return [r.enrollment.id for r in rows if r.contact.email and r.enrollment.id not in drafted | opened
            ][:draft_jobs.MAX_PER_RUN]


def _is_waiting_stage(stages, stage_id) -> bool:
    """In Contacted / Follow-up sent, show who has waited longest first."""
    return any(s.id == stage_id and s.system_role in ("contacted", "follow_up", "their_turn") for s in stages)


@router.get("/campaigns/{campaign_id}")
def campaign_contacts(campaign_id: int, request: Request, session: SessionDep,
                      q: str = "", stage: str = "", sort: str = ""):
    campaign = _campaign(session, campaign_id)
    return render(request, "campaigns/contacts.html", {
        **_list_ctx(session, campaign, q, stage, sort), "nav": "campaigns", "tab": "contacts",
        "can_reuse": bool(svc.reusable_people(session, campaign.id))})


@router.get("/campaigns/{campaign_id}/rows")
def campaign_rows(campaign_id: int, request: Request, session: SessionDep,
                  q: str = "", stage: str = "", sort: str = ""):
    campaign = _campaign(session, campaign_id)
    return render(request, "contacts/_rows.html", {
        **_list_ctx(session, campaign, q, stage, sort), "oob": True})


@router.get("/campaigns/{campaign_id}/stage-tabs")
def campaign_stage_tabs(campaign_id: int, request: Request, session: SessionDep,
                        stage: str = "", here: bool = True):
    """The stages in the rail. here=0: seen from another page of the campaign, so no stage is the current one."""
    campaign = _campaign(session, campaign_id)
    return render(request, "contacts/_stage_tabs.html", {
        "campaign": campaign, **camp_svc.rail(session, campaign.id),
        "here": here, "stage_id": int(stage) if stage.isdigit() else None})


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
        "referrals": referrals.panel_view(session, enrollment),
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
        toast=(f"{name} removed from this campaign.", "success", *_undo_action(token)),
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
        return HTMLResponse("", headers=hx_events(toast=("No contacts to draft for." + skipped_note, "error")))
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
    job = draft_jobs.snapshot(campaign_id)
    events = {}
    if job is not None and job.finished and not job.announced:
        draft_jobs.current(campaign_id).announced = True
        message = f"{job.done} draft{'s' if job.done != 1 else ''} ready to review."
        if job.skipped:
            message += f" {job.skipped} skipped: they changed meanwhile (new draft, reply...)."
        if job.stopped:
            message = f"Stopped after {job.done} draft{'s' if job.done != 1 else ''}: {job.stopped}"
        events = {"toast": (message, "error" if job.stopped else "success"), "contactsChanged": True}
    return render(request, "contacts/_draft_job.html", {
        "campaign": campaign, "job": job, "can_send": sending.can_send(campaign), "to_review": len(draft_jobs.drafts_to_review(session, campaign_id)),
    }, headers=hx_events(**events))


@router.post("/campaigns/{campaign_id}/discard-drafts")
def discard_all_drafts(campaign_id: int, session: SessionDep):
    """Every draft that is still waiting in this campaign, with one undo for all of them."""
    drafts = draft_jobs.drafts_to_review(session, _campaign(session, campaign_id).id)
    if not drafts:
        return HTMLResponse("", headers=hx_events(toast=("There are no drafts to discard.", "error"), contactsChanged=True))
    token = drafting.discard(session, drafts)
    n = len(drafts)
    return HTMLResponse("", headers=hx_events(
        toast=(f"{n} draft{'s' if n != 1 else ''} discarded.", "success", {"label": "Undo", "url": f"/undo-discard/{token}"}),
        contactsChanged=True, reviewChanged=True))


@router.post("/undo-discard/{token}")
def undo_discard(token: str, session: SessionDep):
    restored = drafting.undo_discard(session, token)
    toast = (("Too late to undo that.", "error") if restored is None else
             ("Not restored: there is a newer draft.", "error") if not restored else
             (f"{restored} draft{'s' if restored != 1 else ''} restored.", "success"))
    return HTMLResponse("", headers=hx_events(toast=toast, contactsChanged=True, reviewChanged=True))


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


# ---- Add from another campaign ------------------------------------------------------------

@router.get("/campaigns/{campaign_id}/contacts/reuse")
def contacts_reuse(campaign_id: int, request: Request, session: SessionDep, source: str = ""):
    """Pick people you already have, from another campaign, instead of importing them again."""
    campaign = _campaign(session, campaign_id)
    sources = svc.reusable_people(session, campaign_id)
    return render(request, "contacts/_reuse.html", {
        "campaign": campaign, "sources": sources,
        "source": next((s for s in sources if s.key == source), sources[0] if sources else None),
        "contacted": svc.contacted_elsewhere(session, campaign_id),
    })


@router.post("/campaigns/{campaign_id}/contacts/reuse")
async def contacts_reuse_add(campaign_id: int, request: Request, session: SessionDep):
    campaign = _campaign(session, campaign_id)
    ids = {int(v) for v in (await request.form()).getlist("ids") if str(v).isdigit()}
    contacts = [c for c in session.exec(select(Contact).where(Contact.id.in_(ids))) if c.archived_at is None] \
        if ids else []
    if not contacts:
        return HTMLResponse("", headers=hx_events(toast=("Select at least one contact.", "error")))
    results = [svc.enroll(session, campaign_id, contact) for contact in contacts]
    session.commit()
    added = [enrollment for enrollment, new in results if new]
    if not added:
        return HTMLResponse("", headers=hx_events(toast=("They're already in this campaign.", "success"),
                                                  contactsChanged=True, closeDrawer=True))
    who = svc.display_name(contacts[0]) if len(contacts) == 1 else f"{len(added)} contacts"
    stage = svc.stage_for_role(session, campaign_id, "new")
    return HTMLResponse("", headers=hx_events(
        toast=(f"{who} added to “{campaign.name}” ({stage.name}).", "success",
               *_undo_action(pipeline.undo_added(added))),
        contactsChanged=True, closeDrawer=True))


# ---- Contacts, whichever campaigns they're in ----------------------------------------------

@router.get("/contacts")
def old_contacts_page():
    """There used to be an "All contacts" page; people are now managed inside their campaigns."""
    return redirect("/campaigns")


@router.post("/contacts/{contact_id}/archive")
def contact_archive(contact_id: int, session: SessionDep):
    """The UI's "Delete contact": hidden from every campaign and list, but recoverable (Undo)."""
    contact = _contact(session, contact_id)
    contact.archived_at = utcnow()
    session.add(contact)
    session.commit()
    return HTMLResponse("", headers=hx_events(
        toast=(f"{svc.display_name(contact)} deleted from every campaign.", "success",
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
