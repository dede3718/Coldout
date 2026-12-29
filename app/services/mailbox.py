"""Which mailbox Coldout works from: one address at a time, for all campaigns, from Outlook or Google.

One for the whole app because contacts are shared between campaigns: a reply has to be recognised whichever
campaign the person is in. Everything else asks this module and doesn't care which provider it is.
"""
import webbrowser

from app.services import google_auth, gmail, mail_sync, outlook

APP_NAMES = {"outlook": "Outlook", "google": "Gmail"}


def current() -> dict:
    """{"provider", "address", "app"}. An empty address = every mailbox in classic Outlook (older setups)."""
    settings = mail_sync.load_settings()
    return {"provider": settings["provider"], "address": settings["address"],
            "app": APP_NAMES[settings["provider"]]}


def open_source():
    """The connection the sync reads from."""
    account = current()
    if account["provider"] == "google":
        return gmail.GmailSource(account["address"])
    return outlook.OutlookComSource(account["address"])


def outlook_addresses(open_outlook=outlook.OutlookComSource) -> list[str]:
    """The addresses signed in to classic Outlook on this PC."""
    with open_outlook() as source:
        return list(dict.fromkeys(a.strip().lower() for a in source.accounts() if a.strip()))


def compose(to: str, subject: str, body: str, open_link=webbrowser.open) -> None:
    """Open a filled-in new email. Never sends."""
    account = current()
    if account["provider"] == "google":
        open_link(gmail.compose_url(account["address"], to, subject, body))
    else:
        outlook.open_compose_window(to, subject, body, account["address"])


def compose_reply(original_message_id: str | None, to: str, subject: str, body: str) -> bool:
    """Open a follow-up in the conversation of your earlier email. Returns True if it is. Never sends."""
    account = current()
    if account["provider"] == "google":
        return gmail.open_reply(account["address"], original_message_id, to, subject, body)
    return outlook.open_reply_window(original_message_id, to, subject, body, account["address"])


def send(email) -> None:
    """Send one approved email (see sending.py) from the chosen address."""
    account = current()
    send_email = gmail.send_email if account["provider"] == "google" else outlook.send_email
    send_email(email.to, email.subject, email.body, account["address"], email.original_id, email.answers_them)


def sign_out() -> None:
    if current()["provider"] == "google":
        google_auth.forget()
    mail_sync.save_settings({"enabled": False, "needs_sign_in": False, "last_error": None, "outbox_waiting": 0})
