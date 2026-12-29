"""Talk to my colleague X": X becomes a contact in the same campaign.

- Jev is sure (a confident English reply, and sure who is meant): X is added to "To contact" by itself.
- Otherwise X is suggested in the campaign and in the referrer's panel, added with one click.
Nobody is emailed: X waits in "To contact" like everyone else. Someone named without an email address is added
too, without one, so you know whom to look up.
"""
import re
from dataclasses import dataclass

from sqlmodel import Session, select

from app.models import Campaign, Company, Contact, Enrollment, Referral, Stage, utcnow
from app.services import contacts as csvc
from app.services.contacts import ContactForm, display_name, fold

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
GENERIC_LOCAL_PARTS = {"info", "contact", "office", "hello", "sales", "admin", "support", "team", "mail", "kontakt",
                       "bureau", "accueil", "service", "secretariat", "sekretariat", "enquiries", "inquiries"}
MIN_PROBABILITY = 0.6   # how sure Jev must be about who is meant to suggest them
AUTO_PROBABILITY = 0.8  # ... and to add them without asking
MAX_CANDIDATES = 10


def candidate_emails(text: str, exclude: set[str]) -> list[str]:
    """Email addresses written in a reply (in order, no duplicates), minus the sender's and your own."""
    seen = []
    for match in EMAIL_RE.findall(text or ""):
        address = match.strip(".").lower()
        if address not in exclude and address not in seen:
            seen.append(address)
    return seen[:MAX_CANDIDATES]


_NAME_WORD = re.compile(r"[^\W\d_]+(?:['’-][^\W\d_]+)*")
_NAME_LINKS = {"de", "da", "di", "del", "della", "van", "von", "der", "den", "la", "le", "du", "dos", "el", "al", "bin"}
_TITLES = {"mr", "mrs", "ms", "dr", "prof", "sir", "madam", "herr", "herrn", "frau", "monsieur", "madame", "mme", "m"}
_NOT_NAMES = _TITLES | {fold(w) for w in (
    "I January February March April May June July August September October November December "
    "Monday Tuesday Wednesday Thursday Friday Saturday Sunday "
    "Best Kind Regards Thanks Thank Dear Hi Hello Sincerely Cheers").split()}


def candidate_names(text: str, exclude: list[str]) -> list[str]:
    """Words written like a person's name in a reply ("Maria Gomez", "Ms Keller" -> "Keller"), in order, without the
    names in `exclude` (the sender's and yours). Only a rough net: Jev decides whether one is a referral."""
    skip = [set(fold(name).split()) for name in exclude if name and name.strip()]
    found: list[str] = []

    def add(words: list[str]) -> None:
        while words and words[-1] in _NAME_LINKS:
            words = words[:-1]
        name = " ".join(words)
        folded = set(fold(name).split())
        if words and len(words) <= 4 and name not in found and not any(folded <= s for s in skip):
            found.append(name)

    text = EMAIL_RE.sub(" . ", text or "")
    run: list[str] = []
    sentence_start = run_at_start = True
    after_title, end = False, 0
    for match in _NAME_WORD.finditer(text):
        word, between = match.group(), text[end:match.start()]
        if between.strip() or "\n" in between:  # punctuation or a new line ends a name...
            if not (between == ". " and run and len(run[-1]) == 1):  # ... except after an initial ("J. Keller")
                _add_run(add, run, run_at_start)
                run = []
            sentence_start = bool(re.search(r"[.!?:\n]", between)) and not after_title  # not "Ms. Keller"
        end = match.end()
        if word[0].isupper() and fold(word) not in _NOT_NAMES:
            if not run:
                run_at_start = sentence_start
            run.append(word)
        elif run and word in _NAME_LINKS:
            run.append(word)
        else:
            _add_run(add, run, run_at_start)
            run = []
        sentence_start, after_title = False, fold(word) in _TITLES
    _add_run(add, run, run_at_start)
    return found[:MAX_CANDIDATES]


def _add_run(add, run: list[str], at_sentence_start: bool) -> None:
    """The first word of a sentence is capitalised anyway: "Contact Maria Gomez" may mean "Maria Gomez"."""
    if at_sentence_start and len(run) > 1:
        add(run[1:])
    if run and not (at_sentence_start and len(run) == 1):
        add(run)


def guess_name(email: str) -> tuple[str, str]:
    """maria.gomez@... -> ("Maria", "Gomez"); info@... -> ("", "")."""
    local = email.split("@", 1)[0].lower()
    if local in GENERIC_LOCAL_PARTS:
        return "", ""
    parts = [p for p in re.split(r"[._\-]+", local) if p.isalpha()]
    if not parts:
        return "", ""
    first = parts[0].capitalize()
    last = " ".join(p.capitalize() for p in parts[1:])
    return first, last


def suggest(session: Session, enrollment: Enrollment, message_id: int | None, email: str,
            name: str = "") -> Referral | None:
    """Store a pending suggestion, once per referrer and person. The name is what the reply says, if anything;
    otherwise it's guessed from the address."""
    if name:
        first, _, last = name.partition(" ")
    else:
        first, last = guess_name(email)
    same = [Referral.email == email]
    if not email:
        same += [Referral.first_name == first, Referral.last_name == last]
    if session.exec(select(Referral).where(Referral.enrollment_id == enrollment.id, *same)).first() is not None:
        return None
    referral = Referral(enrollment_id=enrollment.id, message_id=message_id, email=email,
                        first_name=first[:100], last_name=last[:100])
    session.add(referral)
    session.flush()
    return referral


def pending(session: Session) -> list[Referral]:
    return list(session.exec(
        select(Referral).join(Enrollment, Enrollment.id == Referral.enrollment_id)
        .join(Campaign, Campaign.id == Enrollment.campaign_id)
        .where(Referral.status == "pending", Enrollment.archived_at.is_(None), Campaign.archived_at.is_(None))
        .order_by(Referral.id)
    ))


def label(referral: Referral) -> str:
    return f"{referral.first_name} {referral.last_name}".strip() or referral.email


@dataclass
class PanelView:
    """Referrals as shown in a contact's side panel."""
    pending: list[Referral]                                # suggested, waiting for your OK
    added: list[tuple[Referral, Enrollment, Stage]]        # people this contact referred you to
    referred_by: list[tuple[str, Enrollment]]              # who referred you to this contact


def panel_view(session: Session, enrollment: Enrollment) -> PanelView:
    made = session.exec(select(Referral).where(Referral.enrollment_id == enrollment.id).order_by(Referral.id)).all()
    ids = [r.contact_id for r in made if r.status == "added"]
    people = {e.contact_id: (e, stage) for e, stage in session.exec(
        select(Enrollment, Stage).join(Stage, Stage.id == Enrollment.stage_id)
        .join(Contact, Contact.id == Enrollment.contact_id)
        .where(Enrollment.campaign_id == enrollment.campaign_id, Enrollment.contact_id.in_(ids),
               Enrollment.archived_at.is_(None), Contact.archived_at.is_(None)))} if ids else {}
    return PanelView(
        [r for r in made if r.status == "pending"],
        [(r, *people[r.contact_id]) for r in made if r.status == "added" and r.contact_id in people],
        _referrers(session, enrollment.campaign_id).get(enrollment.contact_id, []))


def _referrers(session: Session, campaign_id: int) -> dict[int, list[tuple[str, Enrollment]]]:
    """contact id -> who referred you to them in this campaign."""
    found: dict[int, list[tuple[str, Enrollment]]] = {}
    for contact_id, enrollment, contact in session.exec(
        select(Referral.contact_id, Enrollment, Contact)
        .join(Enrollment, Enrollment.id == Referral.enrollment_id)
        .join(Contact, Contact.id == Enrollment.contact_id)
        .where(Enrollment.campaign_id == campaign_id, Referral.status == "added", Enrollment.archived_at.is_(None),
               Contact.archived_at.is_(None)).order_by(Referral.id)
    ):
        found.setdefault(contact_id, []).append((display_name(contact), enrollment))
    return found


def referred_by(session: Session, campaign_id: int) -> dict[int, str]:
    """contact id -> "Ana" or "Ana, Bo", for the campaign's list."""
    return {contact_id: ", ".join(name for name, _ in people)
            for contact_id, people in _referrers(session, campaign_id).items()}


def _known_person(session: Session, referral: Referral, campaign_id: int) -> Contact | None:
    """The referred person if you already have them: same email, or without one the same full name in this campaign."""
    if referral.email:
        return session.exec(select(Contact).where(Contact.email == referral.email)).first()
    name = fold(label(referral))
    if " " not in name:
        return None  # "Maria" alone could be anyone
    return next((c for c in session.exec(
        select(Contact).join(Enrollment, Enrollment.contact_id == Contact.id)
        .where(Enrollment.campaign_id == campaign_id)) if fold(display_name(c)) == name), None)


def add_automatically(session: Session, referral: Referral) -> bool:
    """Add the person without asking, unless you deleted them or took them out of this campaign before:
    then it stays a suggestion."""
    campaign_id = session.get(Enrollment, referral.enrollment_id).campaign_id
    known = _known_person(session, referral, campaign_id)
    if known is not None:
        removed = session.exec(select(Enrollment.id).where(
            Enrollment.campaign_id == campaign_id, Enrollment.contact_id == known.id,
            Enrollment.archived_at.is_not(None))).first()
        if known.archived_at is not None or removed is not None:
            return False
    add_contact(session, referral, source="ai", commit=False)
    return True


def add_contact(session: Session, referral: Referral, source: str = "manual",
                commit: bool = True) -> tuple[Contact, bool]:
    """Create the referred person (or reuse them if already a contact, even a deleted one) and put them in the
    referrer's campaign.
    Returns (contact, newly enrolled)."""
    referrer_enrollment = session.get(Enrollment, referral.enrollment_id)
    referrer = session.get(Contact, referrer_enrollment.contact_id)
    contact = _known_person(session, referral, referrer_enrollment.campaign_id)
    if contact is not None:
        contact.archived_at = None
        session.add(contact)
    else:
        company = session.get(Company, referrer.company_id) if referrer.company_id else None
        same_domain = bool(referral.email) and (referrer.email or "").split("@")[-1] == referral.email.split("@")[-1]
        at_company = f" at {company.name}" if company and not referral.email else ""
        form = ContactForm.from_mapping({
            "first_name": referral.first_name, "last_name": referral.last_name, "email": referral.email,
            "company": company.name if company and same_domain else "",
            "notes": f"Referred by {display_name(referrer)}{at_company} ({utcnow().astimezone():%d %b %Y}).",
        })
        contact = csvc.apply_to_contact(session, Contact(), form.validate(), "overwrite")
    _enrollment, added = csvc.enroll(session, referrer_enrollment.campaign_id, contact, source)
    referral.status, referral.contact_id = "added", contact.id
    session.add(referral)
    session.flush()
    if commit:
        session.commit()
    return contact, added
