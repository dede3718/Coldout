"""Read Sent Items and Inbox from classic Outlook on this PC (via COM / pywin32). Read-only.

Only metadata (sender/recipients, date, subject) is read, except for replies from Coldout contacts:
their text is read so Jev can understand it. Emails from anyone else are never opened.

Uses the Outlook app that is already signed in, so no app registration or IT approval is needed.
Only works with *classic* Outlook (the "new Outlook" has no COM interface).

Outlook quirks handled here:
- Exchange (university/work) recipients have internal "EX" addresses; we resolve the real SMTP address.
- SentOn comes back as local time wrongly labelled UTC; we reinterpret it as local time.
- Items.Restrict() date filters depend on the Windows locale, so we sort by SentOn and
  walk newest-first until we pass the cutoff instead.
"""
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterator, Protocol

OL_FOLDER_OUTBOX = 4
OL_FOLDER_CALENDAR = 9
OL_MEETING_CANCELED = (5, 7)  # olMeetingCanceled, olMeetingReceivedAndCanceled
OL_FOLDER_SENT_MAIL = 5
OL_FOLDER_INBOX = 6
OL_MAIL_ITEM = 43
OL_TO, OL_CC = 1, 2
PR_SMTP_ADDRESS = "http://schemas.microsoft.com/mapi/proptag/0x39FE001E"
PR_INTERNET_MESSAGE_ID = "http://schemas.microsoft.com/mapi/proptag/0x1035001F"
PR_TRANSPORT_HEADERS = "http://schemas.microsoft.com/mapi/proptag/0x007D001F"

# Subject starts of out-of-office / automatic replies (EN, FR, DE, IT, ES), compared lowercase.
AUTO_REPLY_SUBJECTS = (
    "automatic reply", "auto reply", "auto-reply", "autoreply", "out of office", "out of the office",
    "réponse automatique", "reponse automatique", "absence du bureau", "absent du bureau",
    "automatische antwort", "abwesenheitsnotiz", "abwesenheit", "risposta automatica",
    "fuori sede", "respuesta automática", "respuesta automatica", "fuera de la oficina",
)


def is_auto_reply(subject: str, headers: str = "", message_class: str = "") -> bool:
    """Recognise out-of-office and other automatic replies without reading the email text.

    Uses the standard technical markers first (Auto-Submitted, X-Autoreply, Exchange's
    out-of-office message class), then common subject lines in five languages.
    """
    if "oof" in (message_class or "").lower():  # Exchange: IPM.Note.Rules.OofTemplate.Microsoft
        return True
    lowered = (headers or "").lower()
    for line in lowered.splitlines():
        if line.startswith("auto-submitted:") and "no" not in line.split(":", 1)[1].strip()[:2]:
            return True
        if line.startswith(("x-autoreply:", "x-autorespond:", "x-auto-response:")):
            return True
        if line.startswith("precedence:") and "auto_reply" in line:
            return True
    subject = (subject or "").strip().lower()
    for prefix in ("re:", "aw:", "tr:", "fw:", "wg:"):  # some autoresponders prefix the original subject
        if subject.startswith(prefix):
            subject = subject[len(prefix):].strip()
    return subject.startswith(AUTO_REPLY_SUBJECTS)


@dataclass
class SentEmail:
    external_id: str
    sent_at: datetime  # aware UTC
    subject: str
    recipients: list[str] = field(default_factory=list)  # lowercase SMTP addresses (To + Cc)


@dataclass
class ReceivedEmail:
    external_id: str
    received_at: datetime  # aware UTC
    subject: str
    sender: str  # lowercase SMTP address
    auto_reply: bool = False
    body: str | None = None  # their new text (quoted earlier emails removed); only for Coldout contacts


@dataclass
class CalendarMeeting:
    external_id: str           # Outlook's GlobalAppointmentID (stays the same when the meeting is moved)
    start: datetime            # aware UTC
    end: datetime
    subject: str
    attendees: list[str] = field(default_factory=list)  # Coldout contacts only (lowercase SMTP)
    cancelled: bool = False


def _utc(value) -> datetime:
    """StartUTC / EndUTC are real UTC times (unlike Start/SentOn, which are local times labelled UTC)."""
    return datetime(value.year, value.month, value.day, value.hour, value.minute, value.second, tzinfo=timezone.utc)


class MailSource(Protocol):
    def accounts(self) -> list[str]: ...
    def sent_since(self, since: datetime) -> Iterator[SentEmail]: ...
    def received_since(self, since: datetime, known_senders: set[str] | None = None,
                       read_text: bool = False) -> Iterator[ReceivedEmail]: ...


# Where the quoted earlier conversation starts in a plain-text reply (EN, FR, DE, IT, ES).
_QUOTE_SEPARATOR = re.compile(
    r"^\s*(-{2,}\s*(original message|message d'origine|ursprüngliche nachricht|messaggio originale|mensaje original)"
    r"|_{8,}\s*$"
    r"|on\s.{3,200}\bwrote\s*:\s*$"
    r"|le\s.{3,200}\ba\s+écrit\s*:\s*$"
    r"|am\s.{3,200}\bschrieb\b.{0,200}:\s*$"
    r"|el\s.{3,200}\bescribió\s*:\s*$"
    r"|il\s.{3,200}\bha\s+scritto\s*:\s*$)",
    re.IGNORECASE)
_HEADER_FROM = re.compile(r"^\s*\*?(from|de|von|da)\s*:", re.IGNORECASE)
_HEADER_NEXT = re.compile(r"^\s*\*?(sent|envoyé|gesendet|date|datum|inviato|enviado|to|à|an|a|para"
                          r"|subject|objet|betreff|oggetto|asunto|cc)\s*:", re.IGNORECASE)
REPLY_TEXT_LIMIT = 5000


def reply_text(body: str | None) -> str:
    """Their new text only: cut at the quoted earlier conversation, drop "> quoted" lines, tidy up."""
    lines = (body or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    kept = []
    for i, line in enumerate(lines):
        if _QUOTE_SEPARATOR.match(line):
            break
        # A quoted email header block ("From: ..." followed by "Sent:/To:/Subject: ...") starts the history.
        if _HEADER_FROM.match(line) and any(_HEADER_NEXT.match(nxt) for nxt in lines[i + 1:i + 5]):
            break
        if line.lstrip().startswith(">"):
            continue
        kept.append(line.rstrip())
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
    return text if len(text) <= REPLY_TEXT_LIMIT else text[:REPLY_TEXT_LIMIT].rstrip() + " …"


class MailUnavailable(Exception):
    """The mailbox (Outlook or Gmail) can't be reached; the message is shown to the user."""


class RefusedEmail(MailUnavailable):
    """This one email can't be sent (e.g. an invalid address). It certainly wasn't sent; others may be fine."""


class MaybeSent(MailUnavailable):
    """The connection failed at the moment of sending: the email may or may not have left."""


class OutlookUnavailable(MailUnavailable):
    """Classic Outlook can't be reached; the message is shown to the user."""


def _local_to_utc(value) -> datetime:
    naive = datetime(value.year, value.month, value.day, value.hour, value.minute, value.second)
    return naive.astimezone().astimezone(timezone.utc)  # naive = local wall-clock time


def _smtp(recipient) -> str:
    try:
        address = recipient.PropertyAccessor.GetProperty(PR_SMTP_ADDRESS)
        if address:
            return address.strip().lower()
    except Exception:
        pass
    try:
        entry = recipient.AddressEntry
        if entry is not None and entry.Type == "EX":
            user = entry.GetExchangeUser()
            if user is not None and user.PrimarySmtpAddress:
                return user.PrimarySmtpAddress.strip().lower()
    except Exception:
        pass
    address = (recipient.Address or "").strip().lower()
    return address if "@" in address else ""


class OutlookComSource:
    """Talks to classic Outlook. Create and use it inside one thread (COM is per-thread).

    address: read only this account's mailbox. Empty = every mailbox in Outlook.
    """

    def __init__(self, address: str = ""):
        self.address = address.lower()
        try:
            import pythoncom
            import win32com.client
        except ImportError as e:  # pragma: no cover - only on machines without pywin32
            raise OutlookUnavailable("The Outlook connector (pywin32) isn't installed.") from e
        pythoncom.CoInitialize()
        self._pythoncom = pythoncom
        # If Outlook isn't already open we start it in the background; it then needs about a minute
        # to download recent mail from the server, so a sync right now may not see the latest emails.
        try:
            win32com.client.GetActiveObject("Outlook.Application")
            self.started_now = False
        except Exception:
            self.started_now = True
        try:
            self._ns = win32com.client.Dispatch("Outlook.Application").GetNamespace("MAPI")
        except Exception as e:
            pythoncom.CoUninitialize()
            raise OutlookUnavailable(
                "Couldn't open classic Outlook. Make sure it's installed and set up with your mailbox "
                "(the “new Outlook” can't be read by other apps).") from e

    def close(self) -> None:
        self._ns = None
        self._pythoncom.CoUninitialize()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def accounts(self) -> list[str]:
        try:
            return [a.SmtpAddress for a in self._ns.Accounts if getattr(a, "SmtpAddress", "")]
        except Exception:
            return []

    def _stores(self):
        address = getattr(self, "address", "")
        return [find_account(self._ns, address).DeliveryStore] if address else self._ns.Stores

    def _folders(self, kind: int):
        seen = set()
        for store in self._stores():
            try:
                folder = store.GetDefaultFolder(kind)
            except Exception:
                continue  # e.g. public folders or archives without that folder
            if folder.EntryID not in seen:
                seen.add(folder.EntryID)
                yield folder

    @staticmethod
    def _message_id(item) -> str:
        try:
            return item.PropertyAccessor.GetProperty(PR_INTERNET_MESSAGE_ID) or item.EntryID
        except Exception:
            return item.EntryID

    @staticmethod
    def _sender(item) -> str:
        try:
            if item.SenderEmailType == "EX":
                user = item.Sender.GetExchangeUser()
                if user is not None and user.PrimarySmtpAddress:
                    return user.PrimarySmtpAddress.strip().lower()
        except Exception:
            pass
        address = (item.SenderEmailAddress or "").strip().lower()
        return address if "@" in address else ""

    def meetings_between(self, since: datetime, until: datetime, known_senders: set[str]) -> Iterator[CalendarMeeting]:
        """Meetings in the default calendar(s) with at least one Coldout contact as attendee.

        For other appointments only the attendee list is looked at; their subject is never read.
        Recurring series are skipped (interviews and sales calls are one-off meetings).
        Afterwards, last_calendar_read_ok says whether a calendar could be opened at all: an empty result
        from a calendar that couldn't be read must not count as "all meetings were deleted".
        """
        self.last_calendar_read_ok = False
        for folder in self._folders(OL_FOLDER_CALENDAR):
            items = folder.Items
            items.Sort("[Start]", True)  # newest first, stop at the cutoff (Restrict() depends on the locale)
            self.last_calendar_read_ok = True
            for item in items:
                try:
                    start = _utc(item.StartUTC)
                    if start < since:
                        break
                    if start > until or item.IsRecurring:
                        continue
                    attendees = [a for a in (_smtp(r) for r in item.Recipients) if a in known_senders]
                    if not attendees:
                        continue
                    yield CalendarMeeting(external_id=item.GlobalAppointmentID or item.EntryID, start=start,
                                          end=_utc(item.EndUTC), subject=item.Subject or "", attendees=attendees,
                                          cancelled=item.MeetingStatus in OL_MEETING_CANCELED)
                except Exception:
                    continue

    def outbox_count(self) -> int:
        """Emails you pressed Send on that classic Outlook hasn't actually sent yet."""
        total = 0
        for folder in self._folders(OL_FOLDER_OUTBOX):
            try:
                total += folder.Items.Count
            except Exception:
                continue
        return total

    def received_since(self, since: datetime, known_senders: set[str] | None = None,
                       read_text: bool = False) -> Iterator[ReceivedEmail]:
        """Inbox only (not subfolders), newest first until the cutoff.

        With known_senders (your contacts' addresses), emails from anyone else are not opened: only their
        date and sender address are looked at, to know where to stop. read_text: also read the reply text
        of contacts (quoted earlier emails removed).
        """
        for folder in self._folders(OL_FOLDER_INBOX):
            items = folder.Items
            items.Sort("[ReceivedTime]", True)
            for item in items:
                try:
                    if item.Class != OL_MAIL_ITEM:
                        continue  # meeting requests, delivery reports, ...
                    received_at = _local_to_utc(item.ReceivedTime)
                    if received_at < since:
                        break
                    sender = self._sender(item)
                    if not sender:
                        continue
                    if known_senders is not None and sender not in known_senders:
                        yield ReceivedEmail(external_id="", received_at=received_at, subject="", sender=sender)
                        continue
                    try:
                        headers = item.PropertyAccessor.GetProperty(PR_TRANSPORT_HEADERS)
                    except Exception:
                        headers = ""
                    auto = is_auto_reply(item.Subject, headers, item.MessageClass)
                    body = reply_text(item.Body) if read_text and not auto else None
                    yield ReceivedEmail(external_id=self._message_id(item), received_at=received_at,
                                        subject=item.Subject or "", sender=sender, auto_reply=auto, body=body)
                except Exception:
                    continue

    def sent_since(self, since: datetime) -> Iterator[SentEmail]:
        for folder in self._folders(OL_FOLDER_SENT_MAIL):
            items = folder.Items
            items.Sort("[SentOn]", True)  # newest first
            for item in items:
                try:
                    if item.Class != OL_MAIL_ITEM:
                        continue
                    sent_at = _local_to_utc(item.SentOn)
                    if sent_at < since:
                        break
                    recipients = [_smtp(r) for r in item.Recipients if r.Type in (OL_TO, OL_CC)]
                    yield SentEmail(external_id=self._message_id(item), sent_at=sent_at,
                                    subject=item.Subject or "", recipients=[r for r in recipients if r])
                except Exception:
                    continue  # one unreadable item must not stop the sync


def text_to_html(body: str) -> str:
    """Plain-text draft -> simple HTML paragraphs (escaped), for Outlook's HTML editor."""
    import html
    paragraphs = [p.strip("\n") for p in body.replace("\r\n", "\n").split("\n\n") if p.strip()]
    return "".join(f"<p>{html.escape(p).replace(chr(10), '<br>')}</p>" for p in paragraphs)


def insert_above_signature(existing_html: str, body_html: str) -> str:
    """Put our text right after <body ...>, so the default signature Outlook added stays below it."""
    import re
    match = re.search(r"<body[^>]*>", existing_html or "", re.IGNORECASE)
    if not match:
        return body_html + (existing_html or "")
    return existing_html[:match.end()] + body_html + existing_html[match.end():]


def find_account(namespace, address: str):
    """The account with this address in classic Outlook."""
    for account in namespace.Accounts:
        if (getattr(account, "SmtpAddress", "") or "").strip().lower() == address.lower():
            return account
    raise OutlookUnavailable(f"{address} isn't signed in to classic Outlook on this PC any more. "
                             "Add it there, or choose another address.")


def _send_from(mail, namespace, address: str) -> None:
    """Fill in the From account. A plain "mail.SendUsingAccount = x" is ignored by pywin32, hence Invoke."""
    account = find_account(namespace, address)
    mail._oleobj_.Invoke(64209, 0, 8, 0, account._oleobj_)  # 64209 = SendUsingAccount, 8 = property put by reference


def _outlook_app():
    """Classic Outlook, with its main window (minimized) so it sends from its Outbox and stays open."""
    import win32com.client
    app = win32com.client.Dispatch("Outlook.Application")
    if app.Explorers.Count == 0:
        # Outlook running without its main window (started by Coldout) doesn't send what's in its
        # Outbox and quits when the email window closes. A minimized main window makes it behave
        # like Outlook opened by hand: it sends right away and stays open.
        explorer = app.GetNamespace("MAPI").GetDefaultFolder(OL_FOLDER_INBOX).GetExplorer()
        explorer.Display()
        explorer.WindowState = 1  # olMinimized
    return app


def find_sent(namespace, message_id: str, kind: int = OL_FOLDER_SENT_MAIL):
    """Your sent email (or received, with kind=OL_FOLDER_INBOX) with this Internet Message-ID, or None. DASL equality on a string is locale-independent."""
    query = '@SQL="%s" = \'%s\'' % (PR_INTERNET_MESSAGE_ID, message_id.replace("'", "''"))
    for store in namespace.Stores:
        try:
            folder = store.GetDefaultFolder(kind)
        except Exception:
            continue
        found = folder.Items.Restrict(query)
        if found.Count:
            return found.Item(1)
    return None


def reply_in_outlook(app, original_message_id: str | None, to: str, subject: str, body: str,
                     address: str = "") -> bool:
    """Open a reply to your earlier email (same conversation), addressed only to the contact, with the text
    above the quoted thread. Falls back to a new email if the original can't be found. Returns True if threaded.
    Never sends."""
    original = find_sent(app.GetNamespace("MAPI"), original_message_id) if original_message_id else None
    if original is not None:
        mail = original.Reply()  # replying to your own sent email addresses yourself: replace the recipients
        while mail.Recipients.Count:
            mail.Recipients.Remove(1)
    else:
        mail = app.CreateItem(0)  # 0 = olMailItem
        mail.Subject = subject
    if address:
        _send_from(mail, app.GetNamespace("MAPI"), address)
    mail.To = to
    mail.Display(False)  # shows the window; Outlook adds the signature and, for a reply, the quoted thread
    mail.HTMLBody = insert_above_signature(mail.HTMLBody, text_to_html(body))
    return original is not None


def send_in_outlook(app, to: str, subject: str, body: str, address: str, original_id: str | None = None,
                    answers_them: bool = False) -> None:
    """Send one approved email, with your signature, in the same conversation when there is an earlier email."""
    try:
        namespace = app.GetNamespace("MAPI")
        kind = OL_FOLDER_INBOX if answers_them else OL_FOLDER_SENT_MAIL
        original = find_sent(namespace, original_id, kind) if original_id else None
        if original is None and answers_them:
            raise RefusedEmail("Couldn't find their email in your Inbox to answer it.")
        if original is not None:
            mail = original.Reply()
            while mail.Recipients.Count:
                mail.Recipients.Remove(1)
        else:
            mail = app.CreateItem(0)  # 0 = olMailItem
            mail.Subject = subject
        _send_from(mail, namespace, address)
        mail.To = to
        mail.GetInspector  # noqa: B018 - asking for it makes Outlook add your signature, without showing a window
        mail.HTMLBody = insert_above_signature(mail.HTMLBody, text_to_html(body))
        if not mail.Recipients.ResolveAll():
            raise RefusedEmail(f"Outlook doesn't accept the address {to}.")
    except MailUnavailable:
        raise
    except Exception as e:
        raise OutlookUnavailable("Outlook couldn't prepare the email.") from e
    try:
        mail.Send()
    except Exception as e:
        raise MaybeSent("Outlook reported a problem while sending. Check your Sent and Outbox folders.") from e


def send_email(to: str, subject: str, body: str, address: str, original_id: str | None = None,
               answers_them: bool = False) -> None:
    _with_outlook(lambda app: send_in_outlook(app, to, subject, body, address, original_id, answers_them))


def _with_outlook(action):
    try:
        import pythoncom
        import win32com.client  # noqa: F401
    except ImportError as e:  # pragma: no cover
        raise OutlookUnavailable("The Outlook connector (pywin32) isn't installed.") from e
    pythoncom.CoInitialize()
    try:
        try:
            app = _outlook_app()
        except Exception as e:
            raise OutlookUnavailable("Couldn't open classic Outlook.") from e
        return action(app)
    finally:
        pythoncom.CoUninitialize()


def open_compose_window(to: str, subject: str, body: str, address: str = "") -> None:
    """Open a new, filled-in email in classic Outlook to review and send. Never sends."""
    def compose(app):
        mail = app.CreateItem(0)  # 0 = olMailItem
        if address:
            _send_from(mail, app.GetNamespace("MAPI"), address)
        mail.To = to
        mail.Subject = subject
        mail.Display(False)  # shows the window; Outlook adds the default signature here
        mail.HTMLBody = insert_above_signature(mail.HTMLBody, text_to_html(body))
    _with_outlook(compose)


def open_reply_window(original_message_id: str | None, to: str, subject: str, body: str, address: str = "") -> bool:
    """Open the follow-up as a reply to your earlier email in classic Outlook. Returns True if threaded."""
    return _with_outlook(lambda app: reply_in_outlook(app, original_message_id, to, subject, body, address))
