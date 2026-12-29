"""CSV import flow: upload → map columns (live analysis) → import."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlmodel import Session
from starlette.datastructures import UploadFile  # what request.form() returns (FastAPI's is a subclass)

from app.db import get_session
from app.models import Campaign
from app.services import importer
from app.services.campaigns import ValidationError
from app.services.importer import ImportError_
from app.web import redirect, render

router = APIRouter()
SessionDep = Annotated[Session, Depends(get_session)]


def _campaign(session: Session, campaign_id: int) -> Campaign:
    campaign = session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(404, "Campaign not found")
    return campaign


@router.get("/campaigns/{campaign_id}/import")
def import_start(campaign_id: int, request: Request, session: SessionDep):
    return render(request, "imports/upload.html", {
        "campaign": _campaign(session, campaign_id), "nav": "campaigns", "error": None})


@router.post("/campaigns/{campaign_id}/import")
async def import_upload(campaign_id: int, request: Request, session: SessionDep):
    campaign = _campaign(session, campaign_id)
    form = await request.form()
    upload = form.get("file")
    error = None
    if not isinstance(upload, UploadFile) or not upload.filename:
        error = "Choose a CSV file first."
    else:
        raw = await upload.read(importer.MAX_BYTES + 1)
        try:
            token = importer.save_upload(importer.parse_csv(raw), upload.filename)
        except ImportError_ as e:
            error = str(e)
    if error:
        return render(request, "imports/upload.html",
                      {"campaign": campaign, "nav": "campaigns", "error": error}, status_code=422)
    return redirect(f"/campaigns/{campaign_id}/import/{token}")


def _mapping_from_form(form, upload: dict) -> list[str]:
    return [str(form.get(f"col_{i}", "extra")) for i in range(len(upload["headers"]))]


def _context(campaign: Campaign, token: str, upload: dict, mapping: list[str], strategy: str,
             analysis) -> dict:
    preview = [importer.row_values(upload["headers"], mapping, row) for row in upload["rows"][:5]]
    samples = []
    for i in range(len(upload["headers"])):
        values = [r[i] for r in upload["rows"] if r[i]][:3]
        samples.append(values)
    return {
        "campaign": campaign, "token": token, "upload": upload, "mapping": mapping,
        "strategy": strategy, "analysis": analysis, "preview": preview, "samples": samples,
        "field_choices": importer.FIELD_CHOICES, "strategies": importer.STRATEGIES,
        "nav": "campaigns",
    }


@router.get("/campaigns/{campaign_id}/import/{token}")
def import_map(campaign_id: int, token: str, request: Request, session: SessionDep):
    campaign = _campaign(session, campaign_id)
    try:
        upload = importer.load_upload(token)
    except ImportError_ as e:
        return redirect(f"/campaigns/{campaign_id}/import", str(e), "error")
    analysis = importer.analyse(session, campaign_id, upload, upload["mapping"])
    return render(request, "imports/map.html",
                  _context(campaign, token, upload, upload["mapping"], "fill", analysis))


@router.post("/campaigns/{campaign_id}/import/{token}/analyse")
async def import_analyse(campaign_id: int, token: str, request: Request, session: SessionDep):
    campaign = _campaign(session, campaign_id)
    try:
        upload = importer.load_upload(token)
    except ImportError_ as e:
        raise HTTPException(410, str(e))
    form = await request.form()
    mapping = _mapping_from_form(form, upload)
    strategy = str(form.get("strategy", "fill"))
    analysis = importer.analyse(session, campaign_id, upload, mapping, bool(form.get("skip_contacted")))
    return render(request, "imports/_analysis.html",
                  _context(campaign, token, upload, mapping, strategy, analysis))


@router.post("/campaigns/{campaign_id}/import/{token}")
async def import_commit(campaign_id: int, token: str, request: Request, session: SessionDep):
    campaign = _campaign(session, campaign_id)
    try:
        upload = importer.load_upload(token)
    except ImportError_ as e:
        return redirect(f"/campaigns/{campaign_id}/import", str(e), "error")
    form = await request.form()
    mapping = _mapping_from_form(form, upload)
    strategy = str(form.get("strategy", "fill"))
    analysis = importer.analyse(session, campaign_id, upload, mapping, bool(form.get("skip_contacted")))
    try:
        result = importer.commit(session, campaign_id, analysis, strategy)
    except ValidationError as e:
        ctx = _context(campaign, token, upload, mapping, strategy, analysis)
        return render(request, "imports/map.html", {**ctx, "error": next(iter(e.errors.values()))},
                      status_code=422)
    importer.delete_upload(token)
    return redirect(f"/campaigns/{campaign_id}", result.summary())
