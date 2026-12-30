"""The connected mailboxes: one or more addresses, and each campaign sends from one of them.

Three ways to connect an address: signing in with Google, signing in with Microsoft, or the classic Outlook app on
this PC (for addresses whose organisation doesn't allow the sign-in). They're connected for the whole app because
contacts are shared between campaigns: a reply has to be recognised whichever campaign the contact is in. Everything
else asks this module and doesn't care which kind it is.
"""
from urllib.parse import quote

from app.links import open_link as open_in_browser
from app.services import google_auth, gmail, graph, mail_sync, microsoft_auth, outlook

APP_NAMES = {"outlook": "Outlook", "google": "Gmail", "microsoft": "Outlook"}
SIGN_INS = {"google": google_auth.account, "microsoft": microsoft_auth.account}


def _about(settings: dict) -> dict:
    return {"provider": settings["provider"], "address": settings["address"], "app": APP_NAMES[settings["provider"]],
            "connected": settings["enabled"]}


def current(address: str | None = None) -> dict:
    """{"provider", "address", "app", "connected"} of this address, or of the default one. An empty address =
    every mailbox in classic Outlook (older setups)."""
    return _about(mail_sync.load_settings(address))


def for_campaign(campaign) -> dict:
    """The mailbox this campaign works from."""
    return _about(mail_sync.campaign_settings(campaign))


def for_contact(session, enrollment) -> dict:
    """The mailbox emails to this contact go out from: the one their conversation is in, else the campaign's."""
    return _about(mail_sync.contact_settings(session, enrollment))


def connected() -> list[dict]:
    """The addresses a campaign can send from, the default one first."""
    return [{**_about(a), "default": i == 0} for i, a in enumerate(mail_sync.connected()) if a["address"]]


def use(session, provider: str, address: str, read_calendar: bool | None = None) -> None:
    """Connect this address too, or connect it another way than before."""
    before = current(address.strip().lower())["provider"]
    if before != provider and before in SIGN_INS:
        SIGN_INS[before].of(address).forget()
    mail_sync.use_account(session, provider, address, read_calendar)


def open_source(address: str | None = None):
    """The connection the sync reads this address from."""
    account = current(address)
    if account["provider"] == "google":
        return gmail.GmailSource(account["address"])
    if account["provider"] == "microsoft":
        return graph.GraphSource(account["address"])
    return outlook.OutlookComSource(account["address"])


def outlook_addresses(open_outlook=outlook.OutlookComSource) -> list[str]:
    """The addresses signed in to classic Outlook on this PC."""
    with open_outlook() as source:
        return list(dict.fromkeys(a.strip().lower() for a in source.accounts() if a.strip()))


def compose(to: str, subject: str, body: str, address: str | None = None, open_link=open_in_browser) -> None:
    """Open a filled-in new email from this address. Never sends."""
    account = current(address)
    if account["provider"] == "google":
        open_link(gmail.compose_url(account["address"], to, subject, body))
    elif account["provider"] == "microsoft":  # opens in the mail app this PC uses
        text = quote(body.replace("\r\n", "\n").replace("\n", "\r\n"))
        open_link(f"mailto:{quote(to, safe='@')}?subject={quote(subject)}&body={text}")
    else:
        outlook.open_compose_window(to, subject, body, account["address"])


def can_open_replies(session, enrollment) -> bool:
    """Can a follow-up be opened by hand inside the conversation? With Microsoft that would need the right to
    change emails, which Coldout doesn't ask for. Follow-ups that Coldout sends stay in the conversation."""
    return for_contact(session, enrollment)["provider"] != "microsoft"


def compose_reply(original_message_id: str | None, to: str, subject: str, body: str,
                  address: str | None = None) -> bool:
    """Open a follow-up in the conversation of your earlier email. Returns True if it is. Never sends."""
    account = current(address)
    if account["provider"] == "google":
        return gmail.open_reply(account["address"], original_message_id, to, subject, body)
    if account["provider"] == "microsoft":
        compose(to, subject, body, address)
        return False
    return outlook.open_reply_window(original_message_id, to, subject, body, account["address"])


def send(email) -> None:
    """Send one approved email (see sending.py) from its address."""
    account = current(email.sender)
    way = {"google": gmail, "microsoft": graph}.get(account["provider"], outlook)
    way.send_email(email.to, email.subject, email.body, account["address"], email.original_id, email.answers_them)


def disconnect(session, address: str) -> None:
    """Stop using this address, and don't keep access to it."""
    provider = current(address)["provider"]
    if provider in SIGN_INS:
        SIGN_INS[provider].of(address).forget()
    mail_sync.disconnect(session, address)
