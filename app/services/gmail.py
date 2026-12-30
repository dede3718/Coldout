"""Gmail and Google Calendar as a mail source, with the same shape as OutlookComSource.

Privacy: Gmail is asked only for emails from Coldout contacts, so other people's emails never reach Coldout.
For emails you sent, only recipients, subject and date are fetched. For meetings, the subject is fetched only
when a contact takes part.
"""
import base64
import re
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import getaddresses
from html.parser import HTMLParser
from typing import Iterator
from urllib.parse import quote, urlencode

from app.links import open_link as open_in_browser
from app.services.google_auth import GMAIL, account as google
from app.services.outlook import CalendarMeeting, ReceivedEmail, RefusedEmail, SentEmail, is_auto_reply, reply_text

EVENTS = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
CONTACTS_PER_SEARCH = 30  # keeps the search text well below Gmail's limit
CACHE_LIMIT = 5000


def _addresses(*headers: str) -> list[str]:
    found = [address.strip().lower() for _, address in getaddresses([h for h in headers if h])]
    return list(dict.fromkeys(a for a in found if "@" in a))


def _headers(message: dict) -> dict[str, str]:
    """Header names in lowercase. A header that occurs twice keeps both values."""
    out: dict[str, str] = {}
    for h in message.get("payload", {}).get("headers", []):
        name = h["name"].lower()
        out[name] = f"{out[name]}, {h['value']}" if name in out else h["value"]
    return out


def _when(message: dict) -> datetime:
    return datetime.fromtimestamp(int(message["internalDate"]) / 1000, tz=timezone.utc).replace(microsecond=0)


class _Text(HTMLParser):
    """The readable text of an HTML-only email."""
    BREAKS = {"br", "p", "div", "tr", "li", "h1", "h2", "h3", "blockquote"}
    HIDDEN = {"style", "script", "head", "title"}

    def __init__(self):
        super().__init__()
        self.parts, self.hidden = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.HIDDEN:
            self.hidden += 1
        elif tag in self.BREAKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.HIDDEN:
            self.hidden = max(0, self.hidden - 1)
        elif tag in self.BREAKS and tag != "br":
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(re.sub(r"\s+", " ", data))


def _part_text(part: dict) -> str:
    data = part.get("body", {}).get("data")
    if not data:
        return ""
    raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    content_type = next((h["value"] for h in part.get("headers", []) if h["name"].lower() == "content-type"), "")
    named = re.search(r'charset="?([\w.:-]+)', content_type, re.IGNORECASE)
    for charset in ("utf-8", named.group(1) if named else "cp1252"):
        try:
            return raw.decode(charset)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _parts(part: dict) -> Iterator[dict]:
    yield part
    for child in part.get("parts", []):
        yield from _parts(child)


# Gmail breaks long lines, so "On Mon, ... <ana@coop.example>\nwrote:" can cover two lines.
_SPLIT_QUOTE_LINE = re.compile(r"^((?:On|Le|Am|El|Il) [^\n]{3,200})\n([^\n]{0,160}:)[ \t]*$", re.MULTILINE)
_WROTE = re.compile(r"\b(wrote|écrit|schrieb|escribió|scritto)\b", re.IGNORECASE)


def _join_quote_line(match: re.Match) -> str:
    joined = f"{match[1]} {match[2]}"
    return joined if _WROTE.search(joined) else match[0]


def body_text(message: dict) -> str:
    """What the person wrote, without the quoted earlier emails."""
    parts = [p for p in _parts(message.get("payload", {})) if not p.get("filename")]
    plain = "\n".join(_part_text(p) for p in parts if p.get("mimeType") == "text/plain")
    if not plain.strip():
        reader = _Text()
        reader.feed("\n".join(_part_text(p) for p in parts if p.get("mimeType") == "text/html"))
        reader.close()
        plain = "".join(reader.parts)
    return new_text(plain)


def new_text(plain: str) -> str:
    """Their new text only. Also puts back together a quote line that was broken in two."""
    plain = plain.replace("\r\n", "\n").replace("\xa0", " ")
    return reply_text(_SPLIT_QUOTE_LINE.sub(_join_quote_line, plain))


class GmailSource:
    """Reads the Gmail account you signed in with."""

    def __init__(self, address: str):
        self.address = address
        self.last_calendar_read_ok = False
        self._google = google.of(address)
        self._client = google.http()
        self._cache: dict[tuple, dict] = {}  # emails never change, so overlapping syncs don't fetch them again

    def close(self) -> None:
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _get(self, url: str, **params) -> dict:
        return self._google.request(self._client, "GET", url, params=params)

    def _pages(self, url: str, key: str, **params) -> Iterator[dict]:
        while True:
            page = self._get(url, **params)
            yield from page.get(key, [])
            if not page.get("nextPageToken"):
                return
            params["pageToken"] = page["nextPageToken"]

    def _search(self, query: str) -> Iterator[str]:
        for found in self._pages(f"{GMAIL}/messages", "messages", q=query, maxResults=500):
            yield found["id"]

    def _message(self, message_id: str, **params) -> dict:
        key = (message_id, params["format"])
        if key not in self._cache:
            if len(self._cache) >= CACHE_LIMIT:
                self._cache.clear()
            message = self._get(f"{GMAIL}/messages/{message_id}", **params)
            if not message:  # deleted a moment ago
                return {}
            self._cache[key] = message
        return self._cache[key]

    def accounts(self) -> list[str]:
        return [self.address]

    def sent_since(self, since: datetime) -> Iterator[SentEmail]:
        for message_id in self._search(f"in:sent after:{int(since.timestamp())}"):
            message = self._message(message_id, format="metadata",
                                    metadataHeaders=["To", "Cc", "Subject", "Message-ID"])
            if not message:
                continue
            headers = _headers(message)
            yield SentEmail(external_id=headers.get("message-id") or message_id, sent_at=_when(message),
                            subject=headers.get("subject", ""),
                            recipients=_addresses(headers.get("to", ""), headers.get("cc", "")))

    def received_since(self, since: datetime, known_senders: set[str] | None = None,
                       read_text: bool = False) -> Iterator[ReceivedEmail]:
        """Emails from contacts, wherever they are in Gmail (also archived or labelled), except spam and trash."""
        senders = sorted(a for a in known_senders or () if not re.search(r"[\s(){}\"]", a))
        seen = set()
        for i in range(0, len(senders), CONTACTS_PER_SEARCH):
            people = " OR ".join(f"from:{a}" for a in senders[i:i + CONTACTS_PER_SEARCH])
            for message_id in self._search(f"({people}) -in:sent -in:drafts after:{int(since.timestamp())}"):
                if message_id in seen:
                    continue
                seen.add(message_id)
                message = self._message(message_id, format="full" if read_text else "metadata")
                if not message:
                    continue
                headers = _headers(message)
                sender = next(iter(_addresses(headers.get("from", ""))), "")
                if sender not in known_senders:  # Gmail's search is looser than an exact match
                    continue
                subject = headers.get("subject", "")
                auto = is_auto_reply(subject, "\n".join(f"{k}: {v}" for k, v in headers.items()))
                yield ReceivedEmail(external_id=headers.get("message-id") or message_id, received_at=_when(message),
                                    subject=subject, sender=sender, auto_reply=auto,
                                    body=body_text(message) if read_text and not auto else None)

    def meetings_between(self, since: datetime, until: datetime, known_senders: set[str]) -> Iterator[CalendarMeeting]:
        """One-off meetings with at least one contact. Raises if the calendar can't be read."""
        self.last_calendar_read_ok = False
        events = list(self._pages(
            EVENTS, "items", singleEvents="true", maxResults=2500, timeMin=since.isoformat(), timeMax=until.isoformat(),
            fields="nextPageToken,items(id,iCalUID,status,recurringEventId,start,end,organizer/email,attendees/email)"))
        self.last_calendar_read_ok = True
        for event in events:
            start, end = _event_time(event.get("start")), _event_time(event.get("end"))
            if event.get("recurringEventId") or start is None or end is None:
                continue
            people = [event.get("organizer", {}), *event.get("attendees", [])]
            attendees = list(dict.fromkeys(
                p["email"].lower() for p in people if p.get("email", "").lower() in known_senders))
            if not attendees:
                continue
            subject = self._get(f"{EVENTS}/{quote(event['id'], safe='')}", fields="summary").get("summary", "")
            yield CalendarMeeting(external_id=event.get("iCalUID") or event["id"], start=start, end=end,
                                  subject=subject, attendees=attendees, cancelled=event.get("status") == "cancelled")


def _event_time(value: dict | None) -> datetime | None:
    if not value:
        return None
    if value.get("dateTime"):
        return datetime.fromisoformat(value["dateTime"]).astimezone(timezone.utc)
    return datetime.fromisoformat(value["date"]).astimezone().astimezone(timezone.utc)  # all day: local midnight


# ---- Opening and sending emails -----------------------------------------------

def compose_url(address: str, to: str, subject: str = "", body: str = "") -> str:
    """A filled-in new email in Gmail, in the right account even if the browser is signed in to several."""
    fields = {"authuser": address, "view": "cm", "fs": "1", "to": to}
    fields.update({k: v for k, v in (("su", subject), ("body", body)) if v})
    return "https://mail.google.com/mail/?" + urlencode(fields, quote_via=quote)


def _find(account, client, message_id: str | None) -> dict:
    """The email with this Message-ID in your Gmail, or {}."""
    if not message_id:
        return {}
    found = account.request(client, "GET", f"{GMAIL}/messages", params={
        "q": f"rfc822msgid:{message_id.strip('<> ')}", "maxResults": 1}).get("messages", [])
    return account.request(client, "GET", f"{GMAIL}/messages/{found[0]['id']}", params={
        "format": "metadata", "metadataHeaders": ["Subject", "References"]}) if found else {}


def _build(address: str, to: str, subject: str, body: str, original_id: str | None, original: dict) -> dict:
    """The email as Gmail wants it, in the conversation of the original if there is one."""
    headers = _headers(original) if original else {}
    message = answer_message(address, to, subject, body, original_id if original else None,
                             headers.get("subject", ""), headers.get("references", ""))
    out = {"threadId": original["threadId"]} if original else {}
    return {**out, "raw": base64.urlsafe_b64encode(message.as_bytes()).decode()}


def answer_message(address: str, to: str, subject: str, body: str, original_id: str | None = None,
                   first_subject: str = "", references: str = "") -> EmailMessage:
    """A plain email, or with original_id one that belongs to that email's conversation."""
    message = EmailMessage()
    message["From"], message["To"] = address, to
    if original_id:
        # Mail apps only keep an answer in the conversation when the subject stays the same.
        subject = (first_subject if re.match(r"\s*re\s*:", first_subject, re.IGNORECASE)
                   else f"Re: {first_subject}") if first_subject else subject
        message["In-Reply-To"] = original_id
        message["References"] = f"{references} {original_id}".strip()
    message["Subject"] = " ".join(subject.split())
    message.set_content(body)
    return message


def open_reply(address: str, original_message_id: str | None, to: str, subject: str, body: str,
               open_link=open_in_browser) -> bool:
    """Put a follow-up as a draft in the conversation of your earlier email and open that conversation.
    Without an earlier email: a filled-in new email. Returns True if it is in the conversation. Never sends."""
    account = google.of(address)
    with google.http() as client:
        original = _find(account, client, original_message_id)
        if original:
            account.request(client, "POST", f"{GMAIL}/drafts", json={
                "message": _build(address, to, subject, body, original_message_id, original)})
    if not original:
        open_link(compose_url(address, to, subject, body))
        return False
    open_link(f"https://mail.google.com/mail/?authuser={quote(address)}#all/{original['threadId']}")
    return True


def send_email(to: str, subject: str, body: str, address: str, original_id: str | None = None,
               answers_them: bool = False) -> None:
    """Send one approved email."""
    account = google.of(address)
    with google.http() as client:
        original = _find(account, client, original_id)
        if answers_them and not original:
            raise RefusedEmail("Couldn't find their email in Gmail to answer it.")
        account.request(client, "POST", f"{GMAIL}/messages/send", sending=True,
                        json=_build(address, to, subject, body, original_id, original))
