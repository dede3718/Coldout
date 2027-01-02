"""CSV import: parse → map columns → analyse (dry run) → commit.

The uploaded file is parsed once and stored as JSON under data/imports/<token>.json between
steps, so the mapping screen can be re-analysed cheaply on every change.
"""
import csv
import io
import json
import re
import secrets
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from sqlmodel import Session, select

from app.config import DATA_DIR
from app.models import Company, Contact, Enrollment
from app.services import contacts as csvc
from app.services.campaigns import ValidationError
from app.services.contacts import (ContactForm, apply_to_contact, enroll, fold, name_key)

IMPORT_DIR = DATA_DIR / "imports"
MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 20_000
TOKEN_RE = re.compile(r"^[a-f0-9]{32}$")

FIELD_CHOICES = [
    ("extra", "Custom field"),
    ("ignore", "Don't import"),
    ("first_name", "First name"),
    ("last_name", "Last name"),
    ("full_name", "Full name (split automatically)"),
    ("email", "Email"),
    ("company", "Company"),
    ("role", "Role / job title"),
    ("sector", "Sector"),
    ("website", "Company website"),
    ("linkedin", "LinkedIn URL"),
    ("notes", "Notes"),
]
SINGLE_FIELDS = {k for k, _ in FIELD_CHOICES} - {"extra", "ignore"}

# Header synonyms (compared after removing accents, spaces and punctuation). EN / FR / DE.
SYNONYMS = {
    "first_name": ["firstname", "first", "prenom", "vorname", "givenname", "forename"],
    "last_name": ["lastname", "last", "surname", "nom", "nomdefamille", "nachname", "familyname",
                  "familienname"],
    "full_name": ["name", "fullname", "nomcomplet", "contact", "contactname", "person", "personne",
                  "vollername"],
    "email": ["email", "emailaddress", "mail", "courriel", "adresseemail", "adressemail",
              "emailadresse", "adresseelectronique"],
    "company": ["company", "companyname", "organisation", "organization", "org", "entreprise",
                "societe", "compagnie", "firma", "unternehmen", "employer", "firme"],
    "role": ["role", "title", "jobtitle", "position", "poste", "fonction", "titre", "job", "funktion"],
    "sector": ["sector", "industry", "secteur", "branche", "industrie", "domaine", "secteurdactivite"],
    "website": ["website", "site", "siteweb", "siteinternet", "url", "web", "homepage",
                "companywebsite", "domain", "webseite"],
    "linkedin": ["linkedin", "linkedinurl", "linkedinprofile", "profillinkedin"],
    "notes": ["notes", "note", "comment", "comments", "remarques", "remarque", "commentaire",
              "commentaires", "bemerkung", "notizen"],
}
_LOOKUP = {syn: f for f, syns in SYNONYMS.items() for syn in syns}

STRATEGIES = {
    "fill": "Fill in missing details only (recommended)",
    "update": "Update existing contacts with the file's values",
    "skip": "Keep existing contacts unchanged",
}


class ImportError_(Exception):
    """A problem with the uploaded file, shown to the user as-is."""


# ---- Parsing -------------------------------------------------------------------------------

def _decode(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1252"):  # cp1252 = Excel "CSV" on Windows
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")


def _delimiter(sample: str) -> str:
    try:
        return csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
    except csv.Error:
        first = sample.splitlines()[0] if sample else ""
        return max(",;\t|", key=first.count)


def parse_csv(raw: bytes) -> dict:
    if not raw.strip():
        raise ImportError_("The file is empty.")
    if len(raw) > MAX_BYTES:
        raise ImportError_("The file is larger than 5 MB. Split it into smaller files.")
    if raw[:4] == b"PK\x03\x04":
        raise ImportError_("This looks like an Excel file (.xlsx). In Excel use "
                           "File → Save as → “CSV UTF-8”, then import that file.")
    text = _decode(raw)
    delimiter = _delimiter(text[:20000])
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    rows, lines = [], []
    for row in reader:
        cells = [cell.strip() for cell in row]
        if any(cells):  # skip blank rows but remember real line numbers for error messages
            rows.append(cells)
            lines.append(reader.line_num)
    if len(rows) < 2:
        raise ImportError_("The file needs a header row and at least one contact row.")
    if len(rows) - 1 > MAX_ROWS:
        raise ImportError_(f"The file has more than {MAX_ROWS:,} rows. Split it into smaller files.")
    width = max(len(r) for r in rows)
    headers, seen = [], {}
    for i, h in enumerate(rows[0] + [""] * (width - len(rows[0]))):
        h = h or f"Column {i + 1}"
        if h in seen:
            seen[h] += 1
            h = f"{h} ({seen[h]})"
        else:
            seen[h] = 1
        headers.append(h)
    body = [r + [""] * (width - len(r)) for r in rows[1:]]
    return {"headers": headers, "rows": body, "lines": lines[1:], "delimiter": delimiter}


def guess_mapping(headers: list[str]) -> list[str]:
    mapping, used = [], set()
    for header in headers:
        key = re.sub(r"[^a-z0-9]", "", fold(header))
        guess = _LOOKUP.get(key, "extra")
        if guess in used:
            guess = "extra"
        if guess in SINGLE_FIELDS:
            used.add(guess)
        mapping.append(guess)
    # "Nom" alone (French) means last name, but with no first-name column it's a full name.
    if "last_name" in used and "first_name" not in used and "full_name" not in used:
        idx = mapping.index("last_name")
        if fold(headers[idx]) in ("nom", "name"):
            mapping[idx] = "full_name"
    return mapping


# ---- Temporary storage between steps -----------------------------------------------------

def save_upload(parsed: dict, filename: str) -> str:
    IMPORT_DIR.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - 24 * 3600
    for old in IMPORT_DIR.glob("*.json"):  # tidy abandoned imports
        if old.stat().st_mtime < cutoff:
            old.unlink(missing_ok=True)
    token = secrets.token_hex(16)
    payload = {**parsed, "filename": filename, "mapping": guess_mapping(parsed["headers"])}
    (IMPORT_DIR / f"{token}.json").write_text(json.dumps(payload), encoding="utf-8")
    return token


def _path(token: str) -> Path:
    if not TOKEN_RE.match(token or ""):
        raise ImportError_("Unknown import.")
    return IMPORT_DIR / f"{token}.json"


def load_upload(token: str) -> dict:
    path = _path(token)
    if not path.exists():
        raise ImportError_("This import has expired or was already completed. Upload the file again.")
    return json.loads(path.read_text(encoding="utf-8"))


def delete_upload(token: str) -> None:
    _path(token).unlink(missing_ok=True)


# ---- Analysis (dry run) -------------------------------------------------------------------

@dataclass
class PlannedRow:
    line: int  # line number in the file (header = 1)
    status: str  # new | existing | duplicate_in_file | invalid
    values: dict = field(default_factory=dict)
    extra: dict = field(default_factory=dict)
    contact_id: int | None = None
    already_enrolled: bool = False
    reason: str = ""
    contacted_in: list[str] = field(default_factory=list)  # other campaigns where you already wrote to them


@dataclass
class Analysis:
    rows: list[PlannedRow]
    errors: list[str]  # mapping problems that block the import
    skip_contacted: bool = False  # leave out people already contacted in another campaign

    def count(self, status: str) -> int:
        return sum(1 for r in self.rows if r.status == status)

    @property
    def already_enrolled(self) -> int:
        return sum(1 for r in self.rows if r.status == "existing" and r.already_enrolled)

    @property
    def importable(self) -> int:
        return sum(1 for r in self.rows if self.will_import(r))

    def will_import(self, row: PlannedRow) -> bool:
        return row.status in ("new", "existing") and not (self.skip_contacted and row.contacted_in)

    @property
    def contacted(self) -> list[PlannedRow]:
        """People this file would add here although you already wrote to them for another campaign."""
        return [r for r in self.rows if r.contacted_in]

    @property
    def contacted_by_campaign(self) -> list[tuple[str, int]]:
        return Counter(name for r in self.contacted for name in r.contacted_in).most_common()

    @property
    def skipped(self) -> int:
        return len(self.rows) - self.importable

    @property
    def problems(self) -> list[PlannedRow]:
        return [r for r in self.rows if r.status in ("invalid", "duplicate_in_file")]


def validate_mapping(headers: list[str], mapping: list[str]) -> list[str]:
    errors = []
    if len(mapping) != len(headers):
        return ["The column mapping doesn't match the file. Upload it again."]
    valid = {k for k, _ in FIELD_CHOICES}
    if any(m not in valid for m in mapping):
        errors.append("Unknown field in the mapping.")
    for f in SINGLE_FIELDS:
        cols = [headers[i] for i, m in enumerate(mapping) if m == f]
        if len(cols) > 1:
            label = dict(FIELD_CHOICES)[f]
            errors.append(f"“{label}” is chosen for several columns ({', '.join(cols)}). Pick one.")
    if not ({"first_name", "last_name", "full_name", "email"} & set(mapping)):
        errors.append("Map at least one column to a name or to Email.")
    if "full_name" in mapping and ({"first_name", "last_name"} & set(mapping)):
        errors.append("Use either “Full name” or separate first/last name columns, not both.")
    return errors


def _split_full_name(full: str) -> tuple[str, str]:
    parts = full.split()
    if len(parts) <= 1:
        return full.strip(), ""
    return " ".join(parts[:-1]), parts[-1]


def row_values(headers: list[str], mapping: list[str], row: list[str]) -> tuple[dict, dict]:
    values: dict[str, str] = {}
    extra: dict[str, str] = {}
    for header, target, cell in zip(headers, mapping, row):
        if not cell or target == "ignore":
            continue
        if target == "extra":
            extra[header] = cell
        elif target == "full_name":
            values["first_name"], values["last_name"] = _split_full_name(cell)
        else:
            values[target] = cell
    return values, extra


def analyse(session: Session, campaign_id: int, upload: dict, mapping: list[str],
            skip_contacted: bool = False) -> Analysis:
    headers = upload["headers"]
    errors = validate_mapping(headers, mapping)
    if errors:
        return Analysis([], errors)

    # Load existing contacts once (incl. archived: emails are unique across all of them).
    by_email, by_name = {}, {}  # by_name: everyone with that name at that company
    for contact, company in session.exec(
        select(Contact, Company).outerjoin(Company, Company.id == Contact.company_id)
    ):
        if contact.email:
            by_email[contact.email] = contact
        key = name_key(contact.first_name, contact.last_name, company.name if company else "")
        if key:
            by_name.setdefault(key, []).append(contact)
    enrolled = set(session.exec(
        select(Enrollment.contact_id).where(Enrollment.campaign_id == campaign_id,
                                            Enrollment.archived_at.is_(None))
    ))

    contacted_elsewhere = csvc.contacted_elsewhere(session, campaign_id)

    planned, seen_email, seen_name = [], {}, {}
    emails = {c.id: c.email or "" for people in by_name.values() for c in people}  # incl. those this file gives them

    def same_person(key, email: str) -> Contact | None:
        """Matched by name and company, unless both have an email and they differ (two people, one name)."""
        return next((c for c in by_name.get(key, []) if not email or emails[c.id] in ("", email)), None)

    lines = upload.get("lines") or [i + 2 for i in range(len(upload["rows"]))]
    for row, line in zip(upload["rows"], lines):
        values, extra = row_values(headers, mapping, row)
        try:
            clean = ContactForm.from_mapping(values).validate()
        except ValidationError as e:
            planned.append(PlannedRow(line, "invalid", values, extra, reason=next(iter(e.errors.values()))))
            continue
        key = name_key(clean["first_name"], clean["last_name"], clean["company"])
        earlier = seen_email.get(clean["email"]) if clean["email"] else seen_name.get(key)
        if earlier:
            planned.append(PlannedRow(line, "duplicate_in_file", clean, extra,
                                      reason=f"Same contact as line {earlier}"))
            continue
        if clean["email"]:
            seen_email[clean["email"]] = line
        if key:
            seen_name[key] = line
        existing = by_email.get(clean["email"]) if clean["email"] else None
        existing = existing or (same_person(key, clean["email"]) if key else None)
        if existing:
            if key:
                emails[existing.id] = emails.get(existing.id) or clean["email"]
            here = existing.id in enrolled
            planned.append(PlannedRow(line, "existing", clean, extra, existing.id, already_enrolled=here,
                                      contacted_in=[] if here else contacted_elsewhere.get(existing.id, [])))
        else:
            planned.append(PlannedRow(line, "new", clean, extra))
    return Analysis(planned, [], skip_contacted)


@dataclass
class ImportResult:
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    enrolled: int = 0
    skipped: int = 0

    def summary(self) -> str:
        parts = [f"{self.enrolled} contact{'s' if self.enrolled != 1 else ''} added to the campaign"]
        if self.created:
            parts.append(f"{self.created} new")
        if self.updated:
            parts.append(f"{self.updated} existing updated")
        if self.skipped:
            parts.append(f"{self.skipped} row{'s' if self.skipped != 1 else ''} skipped")
        return "Import done: " + ", ".join(parts) + "."


def commit(session: Session, campaign_id: int, analysis: Analysis, strategy: str) -> ImportResult:
    if analysis.errors:
        raise ValidationError({"mapping": analysis.errors[0]})
    if strategy not in STRATEGIES:
        raise ValidationError({"strategy": "Pick how to handle existing contacts."})
    mode = {"fill": "fill", "update": "overwrite_nonempty"}.get(strategy)
    result = ImportResult(skipped=analysis.skipped)
    companies = csvc.CompanyIndex(session)
    try:
        for planned in analysis.rows:
            if not analysis.will_import(planned):
                continue
            if planned.status == "new":
                contact = apply_to_contact(session, Contact(), planned.values, "overwrite_nonempty",
                                           planned.extra, companies)
                result.created += 1
            else:
                contact = session.get(Contact, planned.contact_id)
                if mode:
                    apply_to_contact(session, contact, planned.values, mode, planned.extra, companies)
                    result.updated += 1
                else:
                    result.unchanged += 1
                    if contact.archived_at is not None:
                        contact.archived_at = None
                        session.add(contact)
            _, added = enroll(session, campaign_id, contact, source="import")
            result.enrolled += int(added)
        session.commit()
    except Exception:
        session.rollback()  # all or nothing
        raise
    return result
