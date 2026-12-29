"""Outlook without the Outlook app: Microsoft's own mailbox and calendar, with the same shape as OutlookComSource.

Privacy: of emails you received, Coldout first sees only sender and date. The rest is fetched for emails from
contacts only. For meetings, the subject is fetched only when a contact takes part.
"""
import base64
import re
from datetime import datetime, timezone
from typing import Iterator
from urllib.parse import quote

from app.services.gmail import CACHE_LIMIT, answer_message, new_text
from app.services.microsoft_auth import GRAPH, account as microsoft
from app.services.outlook import CalendarMeeting, ReceivedEmail, RefusedEmail, SentEmail, is_auto_reply

NOT_INBOX = ("junkemail", "deleteditems", "sentitems")


def _when(value: str) -> datetime:
    """"2026-12-29T10:00:00Z", or calendar times like "2026-12-29T10:00:00.0000000" (we ask for UTC)."""
    return datetime.fromisoformat(value[:19]).replace(tzinfo=timezone.utc)


def _stamp(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _address(person: dict | None) -> str:
    return ((person or {}).get("emailAddress", {}).get("address") or "").strip().lower()


class GraphSource:
    """Reads the Microsoft account you signed in with."""

    def __init__(self, address: str):
        self.address = address
        self.last_calendar_read_ok = False
        self._microsoft = microsoft.of(address)
        self._client = microsoft.http()
        self._cache: dict[str, dict] = {}  # emails never change, so overlapping syncs don't fetch them again
        self._skip: set[str] | None = None

    def close(self) -> None:
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _get(self, url: str, params: dict | None = None, prefer: str = "") -> dict:
        return self._microsoft.request(self._client, "GET", url, headers={"Prefer": prefer} if prefer else None,
                                 **({"params": params} if params else {}))

    def _pages(self, url: str, params: dict, prefer: str = "") -> Iterator[dict]:
        page = self._get(url, params, prefer)
        while True:
            yield from page.get("value", [])
            if not page.get("@odata.nextLink"):
                return
            page = self._get(page["@odata.nextLink"], prefer=prefer)

    def accounts(self) -> list[str]:
        return [self.address]

    def sent_since(self, since: datetime) -> Iterator[SentEmail]:
        for m in self._pages(f"{GRAPH}/mailFolders/sentitems/messages", {
                "$filter": f"sentDateTime ge {_stamp(since)}", "$top": 100,
                "$select": "id,internetMessageId,sentDateTime,subject,toRecipients,ccRecipients"}):
            people = [_address(p) for p in [*m.get("toRecipients", []), *m.get("ccRecipients", [])]]
            yield SentEmail(external_id=m.get("internetMessageId") or m["id"], sent_at=_when(m["sentDateTime"]),
                            subject=m.get("subject") or "", recipients=[a for a in dict.fromkeys(people) if a])

    def received_since(self, since: datetime, known_senders: set[str] | None = None,
                       read_text: bool = False) -> Iterator[ReceivedEmail]:
        """Emails from contacts, in any folder except junk and deleted."""
        if self._skip is None:
            self._skip = {self._get(f"{GRAPH}/mailFolders/{name}", {"$select": "id"}).get("id") for name in NOT_INBOX}
        for found in self._pages(f"{GRAPH}/messages", {
                "$filter": f"receivedDateTime ge {_stamp(since)}", "$top": 100,
                "$select": "id,from,receivedDateTime,isDraft,parentFolderId"}):
            sender = _address(found.get("from"))
            if sender not in (known_senders or ()) or found.get("isDraft") or found.get("parentFolderId") in self._skip:
                continue
            m = self._message(found["id"], read_text)
            if not m:  # deleted a moment ago
                continue
            subject = m.get("subject") or ""
            headers = "\n".join(f"{h['name']}: {h['value']}" for h in m.get("internetMessageHeaders") or [])
            auto = is_auto_reply(subject, headers)
            yield ReceivedEmail(external_id=m.get("internetMessageId") or found["id"],
                                received_at=_when(found["receivedDateTime"]), subject=subject, sender=sender, auto_reply=auto,
                                body=new_text(m.get("body", {}).get("content") or "") if read_text and not auto else None)

    def _message(self, message_id: str, read_text: bool) -> dict:
        key = f"{message_id}|{read_text}"
        if key not in self._cache:
            if len(self._cache) >= CACHE_LIMIT:
                self._cache.clear()
            message = self._get(f"{GRAPH}/messages/{quote(message_id, safe='')}", {
                "$select": "subject,internetMessageId,internetMessageHeaders" + (",body" if read_text else "")},
                prefer='outlook.body-content-type="text"')
            if not message:
                return {}
            self._cache[key] = message
        return self._cache[key]

    def meetings_between(self, since: datetime, until: datetime, known_senders: set[str]) -> Iterator[CalendarMeeting]:
        """One-off meetings with at least one contact. Raises if the calendar can't be read."""
        self.last_calendar_read_ok = False
        events = list(self._pages(f"{GRAPH}/calendarView", {
            "startDateTime": _stamp(since), "endDateTime": _stamp(until), "$top": 100,
            "$select": "id,iCalUId,type,start,end,isCancelled,organizer,attendees"}, prefer='outlook.timezone="UTC"'))
        self.last_calendar_read_ok = True
        for event in events:
            if event.get("type", "singleInstance") != "singleInstance":
                continue
            people = [_address(p) for p in [event.get("organizer"), *event.get("attendees", [])]]
            attendees = list(dict.fromkeys(a for a in people if a in known_senders))
            if not attendees:
                continue
            subject = self._get(f"{GRAPH}/events/{quote(event['id'], safe='')}", {"$select": "subject"}).get("subject")
            yield CalendarMeeting(external_id=event.get("iCalUId") or event["id"], start=_when(event["start"]["dateTime"]),
                                  end=_when(event["end"]["dateTime"]), subject=subject or "", attendees=attendees,
                                  cancelled=bool(event.get("isCancelled")))


# ---- Sending -------------------------------------------------------------------

def _find(account, client, message_id: str | None) -> dict:
    """The email with this Message-ID in your mailbox, or {}."""
    if not message_id:
        return {}
    wanted = message_id.replace("'", "''")
    found = account.request(client, "GET", f"{GRAPH}/messages", params={
        "$filter": f"internetMessageId eq '{wanted}'", "$select": "id,subject,internetMessageHeaders"}).get("value", [])
    return found[0] if found else {}


def send_email(to: str, subject: str, body: str, address: str, original_id: str | None = None,
               answers_them: bool = False) -> None:
    """Send one approved email. It lands in Sent Items, like one you send yourself."""
    account = microsoft.of(address)
    with microsoft.http() as client:
        original = _find(account, client, original_id)
        if answers_them and not original:
            raise RefusedEmail("Couldn't find their email in Outlook to answer it.")
        earlier = next((h["value"] for h in original.get("internetMessageHeaders") or []
                        if h["name"].lower() == "references"), "")
        # As a complete email (MIME) rather than Microsoft's "reply", so it goes to exactly this one person.
        message = answer_message(address, to, subject, body, original_id if original else None,
                                 original.get("subject") or "", re.sub(r"\s+", " ", earlier))
        account.request(client, "POST", f"{GRAPH}/sendMail", sending=True, headers={"Content-Type": "text/plain"},
                        content=base64.b64encode(message.as_bytes()))
