"""Contacts, companies and enrollments (a contact's membership in a campaign)."""
import re
import unicodedata
from dataclasses import dataclass, field

from sqlmodel import Session, func, select

from app.models import Campaign, Company, Contact, Enrollment, Stage, StageChange, utcnow
from app.services import pipeline
from app.services.campaigns import ValidationError, get_stages

EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]{2,}$")
CONTACT_FIELDS = ("first_name", "last_name", "email", "company", "role", "sector", "website",
                  "linkedin", "notes")


def fold(text: str | None) -> str:
    """Lowercase and strip accents, so 'Zürich' matches 'zurich' and 'Élise' matches 'elise'."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold().strip()


def normalize_url(url: str) -> str:
    url = (url or "").strip()
    if url and not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    return url


def display_name(contact: Contact) -> str:
    name = f"{contact.first_name} {contact.last_name}".strip()
    return name or contact.email or "Unnamed contact"


def name_key(first: str, last: str, company: str) -> tuple[str, str] | None:
    """Identity used to spot duplicates when there's no email: full name + company."""
    name = fold(f"{first} {last}")
    comp = fold(company)
    return (name, comp) if name and comp else None


@dataclass
class ContactForm:
    first_name: str = ""
    last_name: str = ""
    email: str = ""
    company: str = ""
    role: str = ""
    sector: str = ""
    website: str = ""
    linkedin: str = ""
    notes: str = ""
    errors: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, data) -> "ContactForm":
        return cls(**{f: str(data.get(f) or "") for f in CONTACT_FIELDS})

    @classmethod
    def from_contact(cls, contact: Contact, company: Company | None) -> "ContactForm":
        return cls(
            first_name=contact.first_name, last_name=contact.last_name, email=contact.email or "",
            company=company.name if company else "", role=contact.role or "",
            sector=(company.sector or "") if company else "",
            website=(company.website or "") if company else "",
            linkedin=contact.linkedin or "", notes=contact.notes or "",
        )

    def validate(self) -> dict:
        errors: dict[str, str] = {}
        clean = {f: " ".join((getattr(self, f) or "").split()) for f in CONTACT_FIELDS if f != "notes"}
        clean["notes"] = (self.notes or "").strip()
        clean["email"] = clean["email"].lower()
        if clean["email"] and not EMAIL_RE.match(clean["email"]):
            errors["email"] = "This doesn't look like an email address."
        if not (clean["first_name"] or clean["last_name"] or clean["email"]):
            errors["first_name"] = "Give at least a name or an email."
        if (clean["website"] or clean["sector"]) and not clean["company"]:
            errors["company"] = "Website and sector belong to a company. Add the company name."
        clean["website"] = normalize_url(clean["website"])
        clean["linkedin"] = normalize_url(clean["linkedin"])
        for f, limit in (("first_name", 100), ("last_name", 100), ("company", 200), ("role", 200)):
            if len(clean[f]) > limit:
                errors[f] = f"Keep this under {limit} characters."
        if errors:
            self.errors = errors
            raise ValidationError(errors)
        return clean


# ---- Companies & contacts ---------------------------------------------------------------

def find_company(session: Session, name: str) -> Company | None:
    key = fold(name)
    if not key:
        return None
    for company in session.exec(select(Company).where(func.lower(Company.name) == name.strip().lower())):
        return company
    # Fallback for accent/case differences that SQL lower() doesn't handle
    for company in session.exec(select(Company)):
        if fold(company.name) == key:
            return company
    return None


class CompanyIndex:
    """Finds companies like find_company, from memory: for imports, which look up one for every row."""

    def __init__(self, session: Session):
        self._exact: dict[str, Company] = {}
        self._folded: dict[str, Company] = {}
        for company in session.exec(select(Company).order_by(Company.id)):
            self.add(company)

    def add(self, company: Company) -> None:
        self._exact.setdefault(company.name.strip().lower(), company)
        self._folded.setdefault(fold(company.name), company)

    def find(self, name: str) -> Company | None:
        return self._exact.get(name.strip().lower()) or self._folded.get(fold(name))


def upsert_company(session: Session, name: str, website: str = "", sector: str = "",
                   overwrite: bool = False, companies: CompanyIndex | None = None) -> Company | None:
    name = (name or "").strip()
    if not name:
        return None
    company = companies.find(name) if companies else find_company(session, name)
    if company is None:
        company = Company(name=name, website=website or None, sector=sector or None)
        if companies:
            companies.add(company)
    else:
        if website and (overwrite or not company.website):
            company.website = website
        if sector and (overwrite or not company.sector):
            company.sector = sector
        company.archived_at = None
    session.add(company)
    session.flush()
    return company


def find_existing_contact(session: Session, email: str, first: str, last: str,
                          company: str) -> Contact | None:
    """Same email = same person. If one of them has no email: same full name at the same company."""
    if email:
        found = session.exec(select(Contact).where(Contact.email == email.lower())).first()
        if found:
            return found
    key = name_key(first, last, company)
    if key:
        for contact, comp in session.exec(
            select(Contact, Company).join(Company, Company.id == Contact.company_id)
        ):
            if (not (email and contact.email)  # two different emails = two people
                    and name_key(contact.first_name, contact.last_name, comp.name) == key):
                return contact
    return None


def email_taken(session: Session, email: str, exclude_id: int | None = None) -> Contact | None:
    """The active contact using this email. A deleted contact doesn't count: see _free_email."""
    if not email:
        return None
    found = session.exec(select(Contact).where(Contact.email == email, Contact.archived_at.is_(None))).first()
    return found if found and found.id != exclude_id else None


def _free_email(session: Session, email: str, for_contact: Contact) -> None:
    """Emails are unique in the database, deleted contacts included: a deleted contact gives theirs up to
    whoever needs it now. It stays visible under their extra info in case they are restored."""
    holder = session.exec(select(Contact).where(Contact.email == email, Contact.archived_at.is_not(None))).first()
    if holder is None or holder.id == for_contact.id:
        return
    holder.extra = {**(holder.extra or {}), "Email before deletion": email}
    holder.email = None
    session.add(holder)
    session.flush()  # must reach the database before the other contact takes the address


def apply_to_contact(session: Session, contact: Contact, clean: dict, mode: str = "overwrite",
                     extra: dict | None = None, companies: CompanyIndex | None = None) -> Contact:
    """Write validated values onto a contact.

    mode: "overwrite" replaces with every given (non-empty) value, "fill" only fills empty fields.
    In "overwrite" mode from the edit form, empty values also clear fields.
    """
    def take(current, new):
        if mode == "fill":
            return current if current else (new or current)
        if mode == "overwrite_nonempty":
            return new if new else current
        return new

    company = upsert_company(session, clean.get("company", ""), clean.get("website", ""),
                             clean.get("sector", ""), overwrite=mode != "fill", companies=companies)
    if mode == "overwrite":
        contact.company_id = company.id if company else None
        if company:  # the edit form is the source of truth, so empty fields clear values
            company.website = clean.get("website") or None
            company.sector = clean.get("sector") or None
            session.add(company)
    elif company and (mode == "overwrite_nonempty" or not contact.company_id):
        contact.company_id = company.id
    contact.first_name = take(contact.first_name, clean.get("first_name", "")) or ""
    contact.last_name = take(contact.last_name, clean.get("last_name", "")) or ""
    email = take(contact.email, clean.get("email", "")) or None
    if email and email != contact.email:
        _free_email(session, email, contact)
    contact.email = email
    contact.role = take(contact.role, clean.get("role", "")) or None
    contact.linkedin = take(contact.linkedin, clean.get("linkedin", "")) or None
    contact.notes = take(contact.notes, clean.get("notes", "")) or ""
    if extra:
        merged = dict(contact.extra or {})
        for key, value in extra.items():
            if mode == "fill" and merged.get(key):
                continue
            merged[key] = value
        contact.extra = merged  # reassign so SQLAlchemy notices the JSON change
    contact.archived_at = None
    session.add(contact)
    session.flush()
    return contact


# ---- Enrollments --------------------------------------------------------------------------

def stage_for_role(session: Session, campaign_id: int, role: str) -> Stage:
    stage = session.exec(
        select(Stage).where(Stage.campaign_id == campaign_id, Stage.system_role == role)
    ).first()
    return stage or get_stages(session, campaign_id)[0]


def enroll(session: Session, campaign_id: int, contact: Contact,
           source: str = "manual") -> tuple[Enrollment, bool]:
    """Add a contact to a campaign. Returns (enrollment, newly_added)."""
    existing = session.exec(
        select(Enrollment).where(Enrollment.campaign_id == campaign_id,
                                 Enrollment.contact_id == contact.id)
    ).first()
    if existing and existing.archived_at is None:
        return existing, False
    stage = stage_for_role(session, campaign_id, "new")
    if existing:  # was removed earlier: bring back at the start of the pipeline, counters reset
        enrollment = existing
        from_stage = existing.stage_id
        enrollment.archived_at = None
        enrollment.stage_id = stage.id
        enrollment.stage_entered_at = utcnow()
        enrollment.last_contacted_at = None
        enrollment.follow_up_count = 0
    else:
        enrollment = Enrollment(campaign_id=campaign_id, contact_id=contact.id, stage_id=stage.id)
        from_stage = None
    session.add(enrollment)
    session.flush()
    session.add(StageChange(enrollment_id=enrollment.id, from_stage_id=from_stage,
                            to_stage_id=stage.id, source=source))
    return enrollment, True


def move_stage(session: Session, enrollment: Enrollment, stage_id: int,
               source: str = "manual") -> bool:
    """Move one contact (see pipeline.move_enrollments for the rules). Returns True if it moved."""
    moved, _ = pipeline.move_enrollments(session, [enrollment], stage_id, source)
    return bool(moved)


def remove_from_campaign(session: Session, enrollment: Enrollment) -> None:
    enrollment.archived_at = utcnow()
    session.add(enrollment)
    session.commit()


# ---- Listing & search ---------------------------------------------------------------------

@dataclass
class Row:
    enrollment: Enrollment | None
    contact: Contact
    company: Company | None
    stage: Stage | None = None

    @property
    def name(self) -> str:
        return display_name(self.contact)

    @property
    def search_text(self) -> str:
        c = self.contact
        parts = [c.first_name, c.last_name, c.email, c.role, c.notes,
                 self.company.name if self.company else "", self.company.sector if self.company else ""]
        parts += [str(v) for v in (c.extra or {}).values()]
        return fold(" ".join(p for p in parts if p))


def _matches(row: Row, query: str) -> bool:
    return all(term in row.search_text for term in fold(query).split())


SORTS = {
    "added": ("Newest first", lambda r: -(r.enrollment.created_at.timestamp() if r.enrollment else 0)),
    "name": ("Name", lambda r: fold(r.name)),
    "company": ("Company", lambda r: (fold(r.company.name) if r.company else "￿", fold(r.name))),
    "stage": ("Stage", lambda r: (r.stage.position if r.stage else 0, fold(r.name))),
    "waiting": ("Waiting longest", lambda r: (
        r.enrollment.last_contacted_at is None,
        r.enrollment.last_contacted_at.timestamp() if r.enrollment.last_contacted_at else 0,
        fold(r.name))),
}


def campaign_rows(session: Session, campaign_id: int, q: str = "", stage_id: int | None = None,
                  sort: str = "added") -> list[Row]:
    stages = {s.id: s for s in get_stages(session, campaign_id)}
    query = (
        select(Enrollment, Contact, Company)
        .join(Contact, Contact.id == Enrollment.contact_id)
        .outerjoin(Company, Company.id == Contact.company_id)
        .where(Enrollment.campaign_id == campaign_id, Enrollment.archived_at.is_(None),
               Contact.archived_at.is_(None))
    )
    if stage_id:
        query = query.where(Enrollment.stage_id == stage_id)
    rows = [Row(e, c, comp, stages.get(e.stage_id)) for e, c, comp in session.exec(query)]
    if q.strip():
        rows = [r for r in rows if _matches(r, q)]
    rows.sort(key=SORTS.get(sort, SORTS["added"])[1])
    return rows


def contacted_elsewhere(session: Session, campaign_id: int) -> dict[int, list[str]]:
    """Who was already contacted in another campaign: contact id -> campaign names. Counts archived campaigns
    and people since removed from one: they got an email from you all the same."""
    found: dict[int, list[str]] = {}
    rows = session.exec(
        select(Enrollment, Campaign.name, Stage.system_role)
        .join(Campaign, Campaign.id == Enrollment.campaign_id)
        .join(Stage, Stage.id == Enrollment.stage_id)
        .where(Enrollment.campaign_id != campaign_id).order_by(Campaign.name, Campaign.id)
    )
    for enrollment, name, role in rows:
        if enrollment.last_contacted_at is not None or role not in (None, "new"):
            names = found.setdefault(enrollment.contact_id, [])
            if name not in names:
                names.append(name)
    return found


# ---- Adding people from another campaign ----------------------------------------------------

NO_CAMPAIGN = "none"  # people who were removed from every campaign


@dataclass
class Source:
    key: str  # a campaign id, or NO_CAMPAIGN
    name: str
    rows: list[Row]


def has_reusable_people(session: Session, campaign_id: int) -> bool:
    """Is there anyone who isn't in this campaign yet?"""
    here = select(Enrollment.contact_id).where(Enrollment.campaign_id == campaign_id, Enrollment.archived_at.is_(None))
    return session.exec(select(Contact.id).where(Contact.archived_at.is_(None), Contact.id.not_in(here))
                        ).first() is not None


def reusable_people(session: Session, campaign_id: int) -> list[Source]:
    """People you already have who aren't in this campaign, grouped by the campaign they're in (archived
    campaigns included)."""
    here = set(session.exec(select(Enrollment.contact_id).where(
        Enrollment.campaign_id == campaign_id, Enrollment.archived_at.is_(None))))
    people = {c.id: (c, comp) for c, comp in session.exec(
        select(Contact, Company).outerjoin(Company, Company.id == Contact.company_id)
        .where(Contact.archived_at.is_(None))) if c.id not in here}
    grouped: dict[int, Source] = {}
    in_a_campaign = set()
    for enrollment, campaign, stage in session.exec(
        select(Enrollment, Campaign, Stage).join(Campaign, Campaign.id == Enrollment.campaign_id)
        .join(Stage, Stage.id == Enrollment.stage_id)
        .where(Enrollment.archived_at.is_(None))
        .order_by(Campaign.archived_at.is_not(None), Campaign.updated_at.desc(), Campaign.id)
    ):
        if enrollment.contact_id not in people:
            continue
        in_a_campaign.add(enrollment.contact_id)
        name = campaign.name + (" (archived)" if campaign.archived_at else "")
        source = grouped.setdefault(campaign.id, Source(str(campaign.id), name, []))
        source.rows.append(Row(enrollment, *people[enrollment.contact_id], stage))
    sources = list(grouped.values())
    alone = [Row(None, c, comp) for cid, (c, comp) in people.items() if cid not in in_a_campaign]
    if alone:
        sources.append(Source(NO_CAMPAIGN, "Not in any campaign", alone))
    for source in sources:
        source.rows.sort(key=SORTS["name"][1])
    return sources


def company_names(session: Session) -> list[str]:
    return sorted({c.name for c in session.exec(select(Company).where(Company.archived_at.is_(None)))},
                  key=fold)


def contact_campaigns(session: Session, contact_id: int) -> list[tuple[Campaign, Stage, Enrollment]]:
    return list(session.exec(
        select(Campaign, Stage, Enrollment)
        .join(Enrollment, Enrollment.campaign_id == Campaign.id)
        .join(Stage, Stage.id == Enrollment.stage_id)
        .where(Enrollment.contact_id == contact_id, Enrollment.archived_at.is_(None))
    ))


def company_contact_count(session: Session, company_id: int | None) -> int:
    if not company_id:
        return 0
    return session.exec(
        select(func.count(Contact.id)).where(Contact.company_id == company_id,
                                             Contact.archived_at.is_(None))
    ).one()
