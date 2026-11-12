"""Coldout — FastAPI application factory."""
import os
from contextlib import asynccontextmanager
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.engine import Engine
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import config
from app.config import BASE_DIR, DB_URL
from app.db import make_engine, run_migrations
from app.routes import campaigns, contacts, drafts, imports, inbox, review, sync
from app.services import mail_sync
from app.services.drafting import ClaudeWriter
from app.services.reply_sorting import JevSorter
from app.services.outlook import OutlookComSource, open_compose_window, open_reply_window
from app.web import render, templates, update_pending


def _hostname(host_header: str) -> str:
    """'127.0.0.1:8420' -> '127.0.0.1', '[::1]:8420' -> '[::1]'."""
    if host_header.startswith("["):
        return host_header.split("]")[0] + "]"
    return host_header.rsplit(":", 1)[0]


def create_app(engine: Engine | None = None, migrate: bool = True, background: bool | None = None,
               mail_source_factory=OutlookComSource, draft_writer=None, compose=None, compose_reply=None,
               reply_sorter=None) -> FastAPI:
    background = migrate if background is None else background  # tests: no background threads

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if migrate:
            url = _app.state.engine.url.render_as_string(hide_password=False)
            run_migrations(url)
        stop = (mail_sync.start_background(_app.state.engine, mail_source_factory, sorter=_app.state.reply_sorter)
                if background else None)
        yield
        if stop is not None:
            stop.set()

    app = FastAPI(title="Coldout", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.engine = engine or make_engine(DB_URL)
    app.state.mail_source_factory = mail_source_factory
    app.state.draft_writer = draft_writer or ClaudeWriter()  # tests pass a fake: no API calls, no cost
    app.state.compose = compose or open_compose_window       # opens an Outlook compose window
    app.state.compose_reply = compose_reply or open_reply_window  # opens a follow-up as a reply in Outlook
    app.state.reply_sorter = reply_sorter or JevSorter()     # tests pass a fake; does nothing without a key
    app.state.run_jobs_inline = not background               # tests: bulk drafting runs without threads
    templates.env.globals["needs_you_count"] = lambda: inbox.needs_you_count(app.state.engine)
    app.mount("/static", StaticFiles(directory=BASE_DIR / "app" / "static"), name="static")
    app.include_router(campaigns.router)
    app.include_router(contacts.router)
    app.include_router(imports.router)
    app.include_router(sync.router)
    app.include_router(drafts.router)
    app.include_router(inbox.router)
    app.include_router(review.router)

    @app.get("/healthz")
    def healthz():
        """Lets the launcher (run.py) tell whether a running Coldout is outdated and replace it."""
        return {"app": "coldout", "pid": os.getpid(), "update_pending": update_pending(force=True)}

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
