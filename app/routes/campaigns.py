from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlmodel import Session

from app.db import get_session
from app.models import Campaign, Stage
from app.services import drafting
from app.services import campaigns as svc
from app.services import pipeline
from app.services.campaigns import CampaignForm, ValidationError
from app.web import redirect, render, toast_header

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


def _form_from_request(form) -> CampaignForm:
    fields = CampaignForm.__dataclass_fields__
    return CampaignForm(**{k: form.get(k, "") for k in fields if k != "errors"})


@router.get("/")
def home():
    return redirect("/campaigns")


@router.get("/campaigns")
def campaign_list(request: Request, session: SessionDep, archived: bool = False):
    campaigns = svc.list_campaigns(session, archived=archived)
    summaries = []
    for c in campaigns:
        pipeline.apply_follow_up_rule(session, c)
        stages = svc.get_stages(session, c.id)
        counts = svc.stage_counts(session, c.id)
        summaries.append({"campaign": c, "stages": stages, "counts": counts,
                          "total": sum(counts.values()),
                          "follow_ups_due": pipeline.pipeline_status(session, c).follow_ups_due})
    return render(request, "campaigns/list.html", {
        "summaries": summaries, "archived": archived, "nav": "campaigns",
        "archived_count": len(svc.list_campaigns(session, archived=True)),
    })


@router.get("/campaigns/new")
def campaign_new(request: Request):
    return render(request, "campaigns/form.html", {"form": CampaignForm(), "campaign": None,
                                                   "nav": "campaigns"})


@router.post("/campaigns")
async def campaign_create(request: Request, session: SessionDep):
    form = _form_from_request(await request.form())
    try:
        values = form.validate()
    except ValidationError:
        return render(request, "campaigns/form.html",
                      {"form": form, "campaign": None, "nav": "campaigns"}, status_code=422)
    campaign = svc.create_campaign(session, values)
    return redirect(f"/campaigns/{campaign.id}", f"Campaign “{campaign.name}” created.")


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
    form = _form_from_request(await request.form())
    try:
        values = form.validate()
    except ValidationError:
        return render(request, "campaigns/form.html", {
            "form": form, "campaign": campaign, **_stage_ctx(session, campaign),
            "nav": "campaigns", "tab": "settings",
        }, status_code=422)
    svc.update_campaign(session, campaign, values)
    return redirect(f"/campaigns/{campaign_id}/settings", "Settings saved.")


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
            "ai_cost": drafting.campaign_cost(session, campaign.id)}


def _stage_editor(request: Request, session: Session, campaign: Campaign,
                  message: str | None = None, kind: str = "success"):
    headers = toast_header(message, kind) if message else None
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
