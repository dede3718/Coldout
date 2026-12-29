"""Which mailbox Coldout works from: one address at a time, for all campaigns.

Three ways to connect it: signing in with Google, signing in with Microsoft, or the classic Outlook app on this PC
(for addresses whose organisation doesn't allow the sign-in). One for the whole app because contacts are shared
between campaigns: a reply has to be recognised whichever campaign the person is in. Everything else asks this
module and doesn't care which it is.
"""
import webbrowser
from urllib.parse import quote

from app.services import google_auth, gmail, graph, mail_sync, microsoft_auth, outlook

APP_NAMES = {"outlook": "Outlook", "google": "Gmail", "microsoft": "Outlook"}
SIGN_INS = {"google": google_auth.account, "microsoft": microsoft_auth.account}


def current() -> dict:
    """{"provider", "address", "app"}. An empty address = every mailbox in classic Outlook (older setups)."""
    settings = mail_sync.load_settings()
    return {"provider": settings["provider"], "address": settings["address"],
            "app": APP_NAMES[settings["provider"]]}


def use(session, provider: str, address: str, read_calendar: bool | None = None) -> None:
    """Work from this address from now on, and don't keep access to the one before."""
    before = current()["provider"]
    if before != provider and before in SIGN_INS:
        SIGN_INS[before].forget()
    mail_sync.use_account(session, provider, address, read_calendar)


def open_source():
    """The connection the sync reads from."""
    account = current()
    if account["provider"] == "google":
        return gmail.GmailSource(account["address"])
    if account["provider"] == "microsoft":
        return graph.GraphSource(account["address"])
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
    elif account["provider"] == "microsoft":  # opens in the mail app this PC uses
        text = quote(body.replace("\r\n", "\n").replace("\n", "\r\n"))
        open_link(f"mailto:{quote(to, safe='@')}?subject={quote(subject)}&body={text}")
    else:
        outlook.open_compose_window(to, subject, body, account["address"])


def can_open_replies() -> bool:
    """Can a follow-up be opened by hand inside the conversation? With Microsoft that would need the right to
    change emails, which Coldout doesn't ask for. Follow-ups that Coldout sends stay in the conversation."""
    return current()["provider"] != "microsoft"


def compose_reply(original_message_id: str | None, to: str, subject: str, body: str) -> bool:
    """Open a follow-up in the conversation of your earlier email. Returns True if it is. Never sends."""
    account = current()
    if account["provider"] == "google":
        return gmail.open_reply(account["address"], original_message_id, to, subject, body)
    if account["provider"] == "microsoft":
        compose(to, subject, body)
        return False
    return outlook.open_reply_window(original_message_id, to, subject, body, account["address"])


def send(email) -> None:
    """Send one approved email (see sending.py) from the chosen address."""
    account = current()
    way = {"google": gmail, "microsoft": graph}.get(account["provider"], outlook)
    way.send_email(email.to, email.subject, email.body, account["address"], email.original_id, email.answers_them)


def sign_out() -> None:
    if current()["provider"] in SIGN_INS:
        SIGN_INS[current()["provider"]].forget()
    mail_sync.save_settings({"enabled": False, "needs_sign_in": False, "last_error": None, "outbox_waiting": 0})
