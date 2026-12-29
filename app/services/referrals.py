""""Talk to my colleague X": suggest X as a new contact, added with one click (never automatically)."""
import re

from sqlmodel import Session, select

from app.models import Campaign, Company, Contact, Enrollment, Referral, utcnow
from app.services import contacts as csvc
from app.services.contacts import ContactForm, display_name

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
GENERIC_LOCAL_PARTS = {"info", "contact", "office", "hello", "sales", "admin", "support", "team", "mail", "kontakt",
                       "bureau", "accueil", "service", "secretariat", "sekretariat", "enquiries", "inquiries"}
MIN_PROBABILITY = 0.6  # how sure Jev must be that the address is the person suggested
MAX_CANDIDATES = 10


def candidate_emails(text: str, exclude: set[str]) -> list[str]:
    """Email addresses written in a reply (in order, no duplicates), minus the sender's and your own."""
    seen = []
    for match in EMAIL_RE.findall(text or ""):
        address = match.strip(".").lower()
        if address not in exclude and address not in seen:
            seen.append(address)
    return seen[:MAX_CANDIDATES]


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


def suggest(session: Session, enrollment: Enrollment, message_id: int | None, email: str) -> Referral | None:
    """Store a pending suggestion (once per referrer and address)."""
    existing = session.exec(select(Referral).where(Referral.enrollment_id == enrollment.id,
                                                   Referral.email == email)).first()
    if existing is not None:
        return None
    first, last = guess_name(email)
    referral = Referral(enrollment_id=enrollment.id, message_id=message_id, email=email,
                        first_name=first, last_name=last)
    session.add(referral)
    return referral


def pending(session: Session) -> list[Referral]:
    return list(session.exec(
        select(Referral).join(Enrollment, Enrollment.id == Referral.enrollment_id)
        .join(Campaign, Campaign.id == Enrollment.campaign_id)
        .where(Referral.status == "pending", Enrollment.archived_at.is_(None), Campaign.archived_at.is_(None))
        .order_by(Referral.id)
    ))


def for_enrollment(session: Session, enrollment_id: int) -> list[Referral]:
    return list(session.exec(select(Referral).where(Referral.enrollment_id == enrollment_id).order_by(Referral.id)))


def add_contact(session: Session, referral: Referral) -> tuple[Contact, bool]:
    """Create the referred person (or reuse them if already a contact, even a deleted one) and put them in the
    referrer's campaign.
    Returns (contact, newly enrolled)."""
    referrer_enrollment = session.get(Enrollment, referral.enrollment_id)
    referrer = session.get(Contact, referrer_enrollment.contact_id)
    contact = session.exec(select(Contact).where(Contact.email == referral.email)).first()
    if contact is not None:
        contact.archived_at = None
        session.add(contact)
    else:
        company = session.get(Company, referrer.company_id) if referrer.company_id else None
        same_domain = (referrer.email or "").split("@")[-1] == referral.email.split("@")[-1]
        form = ContactForm.from_mapping({
            "first_name": referral.first_name, "last_name": referral.last_name, "email": referral.email,
            "company": company.name if company and same_domain else "",
            "notes": f"Referred by {display_name(referrer)} ({utcnow().astimezone():%d %b %Y}).",
        })
        contact = csvc.apply_to_contact(session, Contact(), form.validate(), "overwrite")
    _enrollment, added = csvc.enroll(session, referrer_enrollment.campaign_id, contact)
    referral.status, referral.contact_id = "added", contact.id
    session.add(referral)
    session.commit()
    return contact, added
