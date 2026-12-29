"""Coldout — FastAPI application factory."""
import os
import webbrowser
from contextlib import asynccontextmanager
from urllib.parse import urlparse

from fastapi import FastAPI, Form, Request
from fastapi.responses import PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.engine import Engine
from sqlmodel import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import config, presence
from app.config import BASE_DIR, DB_URL
from app.db import make_engine, run_migrations
from app.routes import campaigns, contacts, drafts, imports, inbox, review, sync
from app.services import campaigns as campaign_service
from app.services import gmail, mail_sync, mailbox, sending
from app.services.drafting import ClaudeWriter
from app.services.reply_sorting import JevSorter
from app.services.outlook import OutlookComSource
from app.web import render, templates, update_pending


def _hostname(host_header: str) -> str:
    """'127.0.0.1:8420' -> '127.0.0.1', '[::1]:8420' -> '[::1]'."""
    if host_header.startswith("["):
        return host_header.split("]")[0] + "]"
    return host_header.rsplit(":", 1)[0]


def create_app(engine: Engine | None = None, migrate: bool = True, background: bool | None = None,
               mail_source_factory=None, draft_writer=None, compose=None, compose_reply=None,
               reply_sorter=None, open_link=webbrowser.open, send_email=mailbox.send) -> FastAPI:
    background = migrate if background is None else background  # tests: no background threads

    source_factory = mail_source_factory or mailbox.open_source  # tests pass a fake mailbox

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if migrate:
            url = _app.state.engine.url.render_as_string(hide_password=False)
            run_migrations(url)
        stop = (mail_sync.start_background(_app.state.engine, source_factory, sorter=_app.state.reply_sorter)
                if background else None)
        stop_sending = sending.start_background(_app.state.engine, send_email) if background else None
        presence.also_busy = (lambda: sending.busy(_app.state.engine)) if background else None
        yield
        if stop is not None:
            stop.set()
            stop_sending.set()

    app = FastAPI(title="Coldout", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.engine = engine or make_engine(DB_URL)
    app.state.mail_source_factory = source_factory
    app.state.outlook_factory = mail_source_factory or OutlookComSource  # to list the addresses in Outlook
    app.state.open_link = open_link
    app.state.draft_writer = draft_writer or ClaudeWriter()  # tests pass a fake: no API calls, no cost
    app.state.compose = compose or mailbox.compose                  # opens a filled-in email
    app.state.compose_reply = compose_reply or mailbox.compose_reply  # opens a follow-up as a reply
    app.state.reply_sorter = reply_sorter or JevSorter()     # tests pass a fake; does nothing without a key
    app.state.run_jobs_inline = not background               # tests: bulk drafting runs without threads

    def rail(campaign) -> dict:
        """The campaign's stages with their counts, for the index on the left of every campaign page."""
        with Session(app.state.engine) as session:
            return campaign_service.rail(session, campaign.id)
    templates.env.globals["rail"] = rail
    templates.env.globals["YOUR_MOVE"] = campaign_service.YOUR_MOVE
    templates.env.globals["mailbox"] = mailbox.current
    templates.env.globals["gmail_compose_url"] = gmail.compose_url
    app.mount("/static", StaticFiles(directory=BASE_DIR / "app" / "static"), name="static")
    app.include_router(campaigns.router)
    app.include_router(contacts.router)
    app.include_router(imports.router)
    app.include_router(sync.router)
    app.include_router(drafts.router)
    app.include_router(inbox.router)
    app.include_router(review.router)

    @app.get("/healthz")
    def healthz(opening: bool = False):
        """Lets the launchers (run.py, Coldout.pyw) tell whether a running Coldout is outdated and replace it."""
        if opening:
            presence.expect_page()
        return {"app": "coldout", "pid": os.getpid(), "update_pending": update_pending(force=True)}

    @app.get("/presence")
    async def page_is_open():
        """Held open by every page, so Coldout knows when its window is closed (see app/presence.py)."""
        return StreamingResponse(presence.hold(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store"})

    @app.post("/open-link", status_code=204)
    def open_in_default_browser(url: str = Form()):
        """Links to websites clicked in Coldout's own window open in the browser you normally use."""
        if urlparse(url).scheme not in ("http", "https"):
            raise StarletteHTTPException(400, "Only web addresses can be opened")
        open_link(url)

    @app.middleware("http")
    async def same_origin_only(request: Request, call_next):
        if _hostname(request.headers.get("host") or "") not in config.TRUSTED_HOSTS:
            return PlainTextResponse("Unknown host", status_code=400)
        # Blocks other websites open in your browser from posting to this local app.
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if origin and urlparse(origin).netloc != request.headers.get("host"):
                return PlainTextResponse("Cross-site request blocked", status_code=403)
        return await call_next(request)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if request.headers.get("hx-request"):
            return PlainTextResponse(str(exc.detail), status_code=exc.status_code)
        return render(request, "error.html", {"status": exc.status_code, "detail": exc.detail},
                      status_code=exc.status_code)

    return app


app = create_app()
