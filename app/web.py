"""Template rendering, flash messages and small view helpers shared by all routes."""
import json
import time
from datetime import datetime, timezone
from urllib.parse import quote, unquote

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from jinja2 import pass_context

from app.config import BASE_DIR, MODEL_CHOICES, STAGE_COLORS

templates = Jinja2Templates(directory=str(BASE_DIR / "app" / "templates"))
# Templates load once, like the Python code. Re-reading them live made a running app combine old
# code with new templates after an update (-> server errors). Instead we show an update banner.
templates.env.auto_reload = False
FLASH_COOKIE = "coldout_flash"

_STARTED_AT = time.time()
_CODE_DIRS = [BASE_DIR / "app", BASE_DIR / "migrations"]
_update_check = {"at": 0.0, "pending": False}


def update_pending(force: bool = False) -> bool:
    """True once Coldout's files changed after this process started (checked at most every 30 s)."""
    now = time.time()
    if not _update_check["pending"] and (force or now - _update_check["at"] > 30):
        _update_check["at"] = now
        for folder in _CODE_DIRS:
            for path in folder.rglob("*"):
                if path.suffix in (".py", ".html", ".css", ".js") and path.stat().st_mtime > _STARTED_AT:
                    _update_check["pending"] = True
                    break
            if _update_check["pending"]:
                break
    return _update_check["pending"]


def _localtime(value: datetime | None, fmt: str = "%d %b %Y") -> str:
    if value is None:
        return ""
    return value.astimezone().strftime(fmt)


def _timeago(value: datetime | None) -> str:
    if value is None:
        return ""
    seconds = (datetime.now(timezone.utc) - value).total_seconds()
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            n = int(seconds // size)
            return f"{n} {unit}{'s' if n > 1 else ''} ago"
    return "just now"


def static_url(path: str) -> str:
    """URL with the file's modification time, so browsers never use a stale cached copy."""
    try:
        version = int((BASE_DIR / "app" / "static" / path).stat().st_mtime)
    except OSError:
        version = 0
    return f"/static/{path}?v={version}"


def _sync_settings() -> dict:
    """The default email account, or the one with a problem if there is one."""
    from app.services.mail_sync import connected, load_settings  # local import keeps web.py light
    return next((a for a in connected() if a["last_error"]), None) or load_settings()


@pass_context
def _mailbox(context) -> dict:
    """The mailbox of the contact ("box") or campaign this page is about."""
    from app.services import mailbox
    if context.get("box"):
        return context["box"]
    campaign = context.get("campaign")
    return mailbox.for_campaign(campaign) if campaign else mailbox.current()


templates.env.globals["static_url"] = static_url
templates.env.globals["sync_settings"] = _sync_settings
templates.env.globals["mailbox"] = _mailbox
templates.env.globals["update_pending"] = update_pending
templates.env.filters["fromiso"] = lambda value: datetime.fromisoformat(value) if value else None
templates.env.filters["localtime"] = _localtime
templates.env.filters["timeago"] = _timeago
templates.env.globals["MODEL_CHOICES"] = MODEL_CHOICES
templates.env.globals["STAGE_COLORS"] = STAGE_COLORS


def render(request: Request, name: str, context: dict | None = None, status_code: int = 200,
           headers: dict | None = None) -> HTMLResponse:
    flash = None
    raw = request.cookies.get(FLASH_COOKIE)
    if raw:
        try:
            flash = json.loads(unquote(raw))
        except ValueError:
            flash = None
    response = templates.TemplateResponse(
        request, name, {"flash": flash, **(context or {})}, status_code=status_code, headers=headers
    )
    if raw:
        response.delete_cookie(FLASH_COOKIE)
    return response


def redirect(url: str, message: str | None = None, kind: str = "success") -> RedirectResponse:
    """Post/redirect/get with an optional one-time toast message."""
    response = RedirectResponse(url, status_code=303)
    if message:
        response.set_cookie(
            FLASH_COOKIE, quote(json.dumps({"message": message, "kind": kind})), max_age=30,
            httponly=True, samesite="strict",
        )
    return response


def toast_header(message: str, kind: str = "success") -> dict:
    """HX-Trigger header that makes the page show a toast after an htmx request."""
    return hx_events(toast=(message, kind))


def hx_events(**events) -> dict | None:
    """HX-Trigger header firing browser events, e.g. hx_events(toast=("Saved", "success"),
    contactsChanged=True). The page listens for these (toast, list refresh, close drawer)."""
    if not events:
        return None
    payload = {}
    for name, value in events.items():
        if name == "toast":  # (message, kind) or (message, kind, {"label": ..., "url": ...})
            message, kind, *action = value
            value = {"message": message, "kind": kind}
            if action:
                value["action"] = action[0]
        payload[name] = value
    return {"HX-Trigger": json.dumps(payload)}
