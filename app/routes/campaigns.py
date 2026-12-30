from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from sqlmodel import Session, select

from app.db import get_session
from app.models import Campaign, Stage
from app.services import auto_follow_ups, drafting, email_texts, inbox, mailbox, sending
from app.services import campaigns as svc
from app.services import pipeline
from app.services.campaigns import CampaignForm, ValidationError
from app.web import hx_events, redirect, render

router = APIRouter()
SessionDep = Annotated[Session, Depends(get_session)]


def _get_campaign(session: Session, campaign_id: int) -> Campaign:
    campaign = session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(404, "Campaign not found")
    return campaign


def _get_stage(session: Session, stage_id: int) -> Stage:
    stage = session.get(Stage, stage_id)
    if stage is None or stage.archived_at is not None:
        raise HTTPException(404, "Stage not found")
    return stage


def _form_from_request(data, form: CampaignForm) -> CampaignForm:
    """What was typed, on top of `form` (the current values): a field the page doesn't show stays as it is."""
    for k in CampaignForm.__dataclass_fields__:
        if k != "errors" and k in data:
            setattr(form, k, str(data[k]))
    return form


@router.get("/")
def home():
    return redirect("/campaigns")


@router.get("/campaigns")
def campaign_list(request: Request, session: SessionDep, archived: bool = False):
    campaigns = svc.list_campaigns(session, archived=archived)
    summaries = []
    for c in campaigns:
        stages = svc.get_stages(session, c.id)
        counts = svc.stage_counts(session, c.id)
        summaries.append({"campaign": c, "stages": stages, "counts": counts,
                          "total": sum(counts.values()), "progress": svc.progress(stages, counts),
                          "to_sort": next(((s.id, counts.get(s.id, 0)) for s in stages if s.system_role == "replied"), None),
                          "follow_ups_due": pipeline.pipeline_status(session, c).follow_ups_due})
    return render(request, "campaigns/list.html", {
        "summaries": summaries, "archived": archived, "nav": "campaigns",
        "questions": [] if archived else inbox.mail_questions(session),
        "archived_count": len(svc.list_campaigns(session, archived=True)),
    })


def _template_choices(session: Session) -> list[dict]:
    """Built-in templates first, then the ones you saved, for the new-campaign page."""
    choices = [{"key": key, "name": name, "description": description, "saved_id": None,
                "stages": [{"name": n, "color": c, "role": r} for n, _k, c, r in stages]}
               for key, (name, description, stages) in svc.TEMPLATES.items()]
    for t in svc.list_templates(session):
        choices.append({"key": f"saved:{t.id}", "name": t.name, "description": "Saved from one of your campaigns.",
                        "saved_id": t.id, "stages": t.stages})
    return choices


def _senders(campaign: Campaign | None = None) -> dict:
    """What "Send from" offers. An address that is no longer connected stays in the list while the campaign uses it,
    so saving the page never changes the sender by itself."""
    now = mailbox.for_campaign(campaign or Campaign(name=""))
    choices = mailbox.connected()
    if now["address"] not in {a["address"] for a in choices}:
        choices.append(now)
    return {"senders": choices, "sender": now}


def _senders_for_new(session: Session) -> dict:
    """A new campaign starts with the address of your latest one, if that is still connected."""
    choices = mailbox.connected()
    if not choices:
        return _senders()
    latest = session.exec(select(Campaign).order_by(Campaign.id.desc())).first()
    used = mailbox.for_campaign(latest)["address"] if latest else ""
    return {"senders": choices, "sender": next((a for a in choices if a["address"] == used), choices[0])}


def _addresses(campaign: Campaign | None = None) -> set[str]:
    """What may be saved: what the list offers, or no change at all."""
    return {a["address"] for a in _senders(campaign)["senders"]} | {campaign.send_from if campaign else ""}


def _new_form(request: Request, session: Session, form: CampaignForm, template: str, status_code: int = 200):
    return render(request, "campaigns/form.html", {
        "form": form, "campaign": None, "nav": "campaigns",
        "templates": _template_choices(session), "chosen_template": template, **_senders_for_new(session),
    }, status_code=status_code)


@router.get("/campaigns/new")
def campaign_new(request: Request, session: SessionDep):
    return _new_form(request, session, CampaignForm(), svc.DEFAULT_TEMPLATE)


@router.post("/campaigns")
async def campaign_create(request: Request, session: SessionDep):
    data = await request.form()
    form = _form_from_request(data, CampaignForm())
    template = str(data.get("template") or svc.DEFAULT_TEMPLATE)
    try:
        values = form.validate(_addresses())
        svc.template_stages(session, template)  # unknown or deleted template -> error
    except ValidationError as e:
        form.errors = {**form.errors, **e.errors}
        return _new_form(request, session, form, template, status_code=422)
    campaign = svc.create_campaign(session, values, template)
    if _no_brackets(campaign):  # an email written to one person: that page says so and offers to fix it
        return redirect(f"/campaigns/{campaign.id}/settings", f"Campaign “{campaign.name}” created. Check your email first.")
    return redirect(f"/campaigns/{campaign.id}", f"Campaign “{campaign.name}” created.")


def _no_brackets(campaign: Campaign) -> bool:
    texts = email_texts.read(campaign)
    return bool(texts.first) and not email_texts.has_brackets(texts.first)


# The campaign page itself (stage tabs + contact list) lives in routes/contacts.py.


@router.get("/campaigns/{campaign_id}/settings")
def campaign_settings(campaign_id: int, request: Request, session: SessionDep):
    campaign = _get_campaign(session, campaign_id)
    return render(request, "campaigns/form.html", {
        "form": CampaignForm.from_campaign(campaign), "campaign": campaign, **_stage_ctx(session, campaign),
        "nav": "campaigns", "tab": "settings",
    })


@router.post("/campaigns/{campaign_id}/settings")
async def campaign_update(campaign_id: int, request: Request, session: SessionDep):
    campaign = _get_campaign(session, campaign_id)
    form = _form_from_request(await request.form(), CampaignForm.from_campaign(campaign))
    if (invalid := _save(request, session, campaign, form)) is not None:
        return invalid
    message = "Settings saved."
    if campaign.auto_follow_up and sending.can_send(campaign) and (n := auto_follow_ups.ready(session, campaign)):
        message = f"Settings saved. {n} follow-up{'s go' if n != 1 else ' goes'} out in a few minutes."
    return redirect(f"/campaigns/{campaign_id}/settings", message)


def _save(request: Request, session: Session, campaign: Campaign, form: CampaignForm):
    """Save the settings page; returns the page with the errors marked when something is wrong."""
    try:
        values = form.validate(_addresses(campaign))
    except ValidationError:
        return render(request, "campaigns/form.html", {
            "form": form, "campaign": campaign, **_stage_ctx(session, campaign),
            "nav": "campaigns", "tab": "settings",
        }, status_code=422)
    svc.update_campaign(session, campaign, values)
    return None


@router.post("/campaigns/{campaign_id}/write-emails")
async def write_emails(campaign_id: int, request: Request, session: SessionDep):
    """Save the page, then let Claude write the campaign emails that are still empty."""
    campaign = _get_campaign(session, campaign_id)
    form = _form_from_request(await request.form(), CampaignForm.from_campaign(campaign))
    if (invalid := _save(request, session, campaign, form)) is not None:
        return invalid
    back, automatic = f"/campaigns/{campaign_id}/settings", campaign.auto_follow_up
    try:
        calls = await run_in_threadpool(drafting.ensure_texts, session, campaign, request.app.state.draft_writer,
                                        True, campaign.max_follow_ups)
    except drafting.DraftError as e:
        return redirect(back, str(e), "error")
    if automatic and not campaign.auto_follow_up:
        return redirect(back, "Written. Read them, then switch automatic follow-ups on again.")
    return redirect(back, "Written. Read them and change what you like."
                    if calls else "Your emails are already written. Empty a box to get a new version.")


@router.post("/campaigns/{campaign_id}/add-brackets")
async def add_brackets(campaign_id: int, request: Request, session: SessionDep):
    """Save the page, then let Claude turn an email written to one person into one for every contact."""
    campaign = _get_campaign(session, campaign_id)
    form = _form_from_request(await request.form(), CampaignForm.from_campaign(campaign))
    if (invalid := _save(request, session, campaign, form)) is not None:
        return invalid
    back = f"/campaigns/{campaign_id}/settings"
    if not _no_brackets(campaign):
        return redirect(back, "Settings saved.")
    try:
        await run_in_threadpool(drafting.add_brackets, session, campaign, request.app.state.draft_writer)
    except drafting.DraftError as e:
        return redirect(back, str(e), "error")
    return redirect(back, "The personal parts are in [brackets] now. Check them.")


@router.post("/campaigns/{campaign_id}/archive")
def campaign_archive(campaign_id: int, session: SessionDep):
    campaign = _get_campaign(session, campaign_id)
    svc.set_archived(session, campaign, True)
    return redirect("/campaigns", f"“{campaign.name}” archived. You can restore it from Archived.")


@router.post("/campaigns/{campaign_id}/restore")
def campaign_restore(campaign_id: int, session: SessionDep):
    campaign = _get_campaign(session, campaign_id)
    svc.set_archived(session, campaign, False)
    return redirect(f"/campaigns/{campaign_id}", f"“{campaign.name}” restored.")


# ---- Stage editor (htmx partials) -------------------------------------------------------

def _stage_ctx(session: Session, campaign: Campaign) -> dict:
    return {"stages": svc.get_stages(session, campaign.id),
            "counts": svc.stage_counts(session, campaign.id), "role_labels": svc.ROLE_LABELS,
            "stage_offers": svc.stages_to_add(session, campaign.id),
            "no_brackets": _no_brackets(campaign), **_senders(campaign),
            "can_send": sending.can_send(campaign), "due_now": auto_follow_ups.ready(session, campaign),
            "has_samples": bool(email_texts.read(campaign).samples)}


def _stage_editor(request: Request, session: Session, campaign: Campaign,
                  message: str | None = None, kind: str = "success"):
    headers = hx_events(toast=(message, kind), contactsChanged=True) if message else None  # the rail lists them too
    return render(request, "campaigns/_stages.html",
                  {"campaign": campaign, **_stage_ctx(session, campaign)}, headers=headers)


@router.post("/campaigns/{campaign_id}/stages")
def stage_add(campaign_id: int, request: Request, session: SessionDep,
              name: Annotated[str, Form()] = "", kind: Annotated[str, Form()] = "open"):
    campaign = _get_campaign(session, campaign_id)
    try:
        stage = svc.add_stage(session, campaign_id, name, kind)
    except ValidationError as e:
        return _stage_editor(request, session, campaign, e.errors["stage"], "error")
    return _stage_editor(request, session, campaign, f"Stage “{stage.name}” added.")


@router.post("/stages/{stage_id}/update")
def stage_update(stage_id: int, request: Request, session: SessionDep,
                 name: Annotated[str | None, Form()] = None,
                 color: Annotated[str | None, Form()] = None):
    stage = _get_stage(session, stage_id)
    campaign = _get_campaign(session, stage.campaign_id)
    try:
        svc.update_stage(session, stage, name=name, color=color)
    except ValidationError as e:
        session.rollback()
        return _stage_editor(request, session, campaign, e.errors["stage"], "error")
    return _stage_editor(request, session, campaign, "Stage updated.")


@router.post("/stages/{stage_id}/delete")
def stage_delete(stage_id: int, request: Request, session: SessionDep):
    stage = _get_stage(session, stage_id)
    campaign = _get_campaign(session, stage.campaign_id)
    name = stage.name
    try:
        svc.delete_stage(session, stage)
    except ValidationError as e:
        return _stage_editor(request, session, campaign, e.errors["stage"], "error")
    return _stage_editor(request, session, campaign, f"Stage “{name}” deleted.")


@router.post("/campaigns/{campaign_id}/stages/reorder")
async def stage_reorder(campaign_id: int, request: Request, session: SessionDep):
    campaign = _get_campaign(session, campaign_id)
    form = await request.form()
    try:
        ids = [int(v) for v in form.getlist("order")]
        svc.reorder_stages(session, campaign_id, ids)
    except (ValueError, ValidationError) as e:
        msg = e.errors["stage"] if isinstance(e, ValidationError) else "Invalid order."
        return _stage_editor(request, session, campaign, msg, "error")
    return _stage_editor(request, session, campaign, "Stage order saved.")


@router.post("/campaigns/{campaign_id}/stages/from-template")
def stage_add_from_template(campaign_id: int, request: Request, session: SessionDep,
                            template: Annotated[str, Form()] = ""):
    """Add a template's automatic stages that this campaign doesn't have yet (e.g. an older campaign)."""
    campaign = _get_campaign(session, campaign_id)
    try:
        added = svc.add_template_stages(session, campaign_id, template)
    except ValidationError as e:
        return _stage_editor(request, session, campaign, e.errors["stage"], "error")
    names = ", ".join(f"“{s.name}”" for s in added)
    return _stage_editor(request, session, campaign, f"Added {names}. Rename them if you like.")


@router.post("/campaigns/{campaign_id}/templates")
def template_save(campaign_id: int, request: Request, session: SessionDep, name: Annotated[str, Form()] = ""):
    campaign = _get_campaign(session, campaign_id)
    try:
        template = svc.save_template(session, campaign_id, name)
    except ValidationError as e:
        return _stage_editor(request, session, campaign, e.errors["template"], "error")
    return _stage_editor(request, session, campaign,
                         f"Saved as template “{template.name}”. Pick it when you create a campaign.")


@router.post("/templates/{template_id}/delete")
def template_delete(template_id: int, session: SessionDep):
    svc.delete_template(session, template_id)
    return redirect("/campaigns/new", "Template deleted. Campaigns made from it keep their stages.")
