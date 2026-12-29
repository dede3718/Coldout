import pytest
from sqlmodel import select

from app.models import Company, Contact, Enrollment, StageChange
from app.services import contacts as csvc
from app.services import importer
from app.services.campaigns import ValidationError
from app.services.importer import ImportError_


@pytest.fixture(autouse=True)
def import_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(importer, "IMPORT_DIR", tmp_path / "imports")


def parse(text: str, encoding="utf-8") -> dict:
    return importer.parse_csv(text.encode(encoding))


def run_import(session, campaign, text, strategy="fill", mapping=None, encoding="utf-8"):
    upload = parse(text, encoding)
    mapping = mapping or importer.guess_mapping(upload["headers"])
    analysis = importer.analyse(session, campaign.id, upload, mapping)
    return analysis, importer.commit(session, campaign.id, analysis, strategy)


# ---- Parsing --------------------------------------------------------------------------------

def test_parse_utf8_with_bom_and_commas():
    up = importer.parse_csv("﻿First name,Email\nAna,ana@x.ch\n".encode("utf-8"))
    assert up["headers"] == ["First name", "Email"] and up["rows"] == [["Ana", "ana@x.ch"]]


def test_parse_excel_frch_semicolon_cp1252_with_accents():
    up = parse("Prénom;Nom;Société\nÉlise;Müller;Café Zürich SA\n", "cp1252")
    assert up["delimiter"] == ";"
    assert up["headers"] == ["Prénom", "Nom", "Société"]
    assert up["rows"][0] == ["Élise", "Müller", "Café Zürich SA"]


def test_parse_tabs_quotes_blank_lines_and_ragged_rows():
    up = parse('Name\tNotes\tEmail\n"Ana Lopez"\t"likes ""coffee""; tea"\n\n\nBo\t\tbo@x.ch\textra\n')
    assert up["headers"] == ["Name", "Notes", "Email", "Column 4"]
    assert up["rows"][0] == ["Ana Lopez", 'likes "coffee"; tea', "", ""]
    assert len(up["rows"]) == 2


def test_line_numbers_match_the_file_despite_blank_rows(session, campaign):
    upload = parse("Email\n\na@x.ch\n\n\nbroken@\n")
    assert upload["lines"] == [3, 6]
    analysis = importer.analyse(session, campaign.id, upload, ["email"])
    assert analysis.problems[0].line == 6


def test_parse_duplicate_headers_get_suffix():
    assert parse("Email,Email\na@x.ch,b@x.ch\n")["headers"] == ["Email", "Email (2)"]


@pytest.mark.parametrize("raw,message", [
    (b"", "empty"), (b"   \n", "empty"), (b"First name\n", "header row and at least one"),
    (b"PK\x03\x04rest-of-zip", "Excel"),
])
def test_parse_rejects_bad_files(raw, message):
    with pytest.raises(ImportError_, match=message):
        importer.parse_csv(raw)


def test_parse_rejects_huge_file():
    with pytest.raises(ImportError_, match="5 MB"):
        importer.parse_csv(b"a\n" + b"x" * (importer.MAX_BYTES + 1))


# ---- Column guessing -----------------------------------------------------------------------

@pytest.mark.parametrize("headers,expected", [
    (["First Name", "Last Name", "E-mail", "Company", "Job Title"],
     ["first_name", "last_name", "email", "company", "role"]),
    (["Prénom", "Nom", "Courriel", "Société", "Poste", "Secteur", "Site web"],
     ["first_name", "last_name", "email", "company", "role", "sector", "website"]),
    (["Vorname", "Nachname", "E-Mail-Adresse", "Firma", "Funktion"],
     ["first_name", "last_name", "email", "company", "role"]),
    (["Name", "Email", "Favourite coffee"], ["full_name", "email", "extra"]),
    (["Nom", "Email"], ["full_name", "email"]),
    (["Email", "Mail"], ["email", "extra"]),
])
def test_guess_mapping(headers, expected):
    assert importer.guess_mapping(headers) == expected


def test_validate_mapping_errors():
    h = ["A", "B"]
    assert "several columns" in importer.validate_mapping(h, ["email", "email"])[0]
    assert "at least one column" in importer.validate_mapping(h, ["company", "extra"])[0]
    assert "not both" in importer.validate_mapping(h, ["full_name", "first_name"])[0]
    assert importer.validate_mapping(h, ["full_name", "email"]) == []


def test_full_name_is_split():
    values, _ = importer.row_values(["Name"], ["full_name"], ["Maria del Carmen Ruiz"])
    assert values == {"first_name": "Maria del Carmen", "last_name": "Ruiz"}


# ---- Analysis & commit ---------------------------------------------------------------------

CSV = """First name,Last name,Email,Company,Role,Favourite coffee
Ana,Lopez,ANA@Roaster.ch,Roaster SA,Buyer,Espresso
Bo,Berg,bo@roaster.ch,Roaster SA,CEO,
Cy,Chen,,Farm Coop,Manager,Filter
Dup,Person,ana@roaster.ch,Other,X,
,,,Nobody Inc,,
Eve,Bad,not-an-email,X,,
"""


def test_analysis_counts(session, campaign):
    upload = parse(CSV)
    a = importer.analyse(session, campaign.id, upload, importer.guess_mapping(upload["headers"]))
    statuses = [r.status for r in a.rows]
    assert statuses == ["new", "new", "new", "duplicate_in_file", "invalid", "invalid"]
    assert a.importable == 3 and len(a.problems) == 3
    assert "line 2" in a.rows[3].reason
    assert "name or an email" in a.rows[4].reason
    assert "email address" in a.rows[5].reason


def test_commit_creates_contacts_companies_extra_and_enrollments(session, campaign):
    _, result = run_import(session, campaign, CSV)
    assert (result.created, result.enrolled, result.skipped) == (3, 3, 3)
    contacts = session.exec(select(Contact)).all()
    assert len(contacts) == 3
    ana = next(c for c in contacts if c.first_name == "Ana")
    assert ana.email == "ana@roaster.ch"  # normalised to lowercase
    assert ana.extra == {"Favourite coffee": "Espresso"}
    assert len(session.exec(select(Company)).all()) == 2  # Roaster SA shared, not duplicated
    new_stage = csvc.stage_for_role(session, campaign.id, "new")
    enrollments = session.exec(select(Enrollment)).all()
    assert {e.stage_id for e in enrollments} == {new_stage.id}
    assert {s.source for s in session.exec(select(StageChange))} == {"import"}


def test_reimport_same_file_adds_nothing(session, campaign):
    run_import(session, campaign, CSV)
    analysis, result = run_import(session, campaign, CSV)
    assert analysis.count("existing") == 3 and analysis.already_enrolled == 3
    assert result.created == 0 and result.enrolled == 0
    assert len(session.exec(select(Contact)).all()) == 3


def test_existing_matched_by_name_and_company_case_and_accents(session, campaign):
    run_import(session, campaign, "First name,Last name,Company\nÉlise,Müller,Café SA\n")
    analysis, result = run_import(session, campaign,
                                  "First name,Last name,Company,Email\nelise,MULLER,cafe sa,elise@cafe.ch\n")
    assert analysis.count("existing") == 1 and result.created == 0
    assert session.exec(select(Contact)).one().email == "elise@cafe.ch"  # filled in


@pytest.mark.parametrize("strategy,expected_role", [("fill", "Buyer"), ("update", "Head buyer"),
                                                    ("skip", "Buyer")])
def test_strategies_for_existing_contacts(session, campaign, strategy, expected_role):
    run_import(session, campaign, "Name,Email,Role,Notes\nAna Lopez,ana@x.ch,Buyer,\n")
    run_import(session, campaign, "Name,Email,Role,Notes\nAna Lopez,ana@x.ch,Head buyer,Met at fair\n",
               strategy=strategy)
    ana = session.exec(select(Contact)).one()
    assert ana.role == expected_role
    assert ana.notes == ("" if strategy == "skip" else "Met at fair")


def test_import_into_second_campaign_reuses_contacts(session, campaign):
    other = __import__("app.services.campaigns", fromlist=["x"]).create_campaign(session, {"name": "B"})
    run_import(session, campaign, CSV)
    _, result = run_import(session, other, CSV)
    assert result.created == 0 and result.enrolled == 3
    assert len(session.exec(select(Contact)).all()) == 3


def test_people_contacted_elsewhere_are_flagged_and_can_be_left_out(session, campaign):
    from app.services import campaigns as camp_svc
    other = camp_svc.create_campaign(session, {"name": "B"})
    run_import(session, campaign, CSV)
    ana = session.exec(select(Contact).where(Contact.first_name == "Ana")).one()
    enrollment = session.exec(select(Enrollment).where(Enrollment.contact_id == ana.id)).one()
    csvc.move_stage(session, enrollment, csvc.stage_for_role(session, campaign.id, "contacted").id)
    csvc.remove_from_campaign(session, enrollment)  # removed since, but the email was sent
    upload = parse(CSV)
    mapping = importer.guess_mapping(upload["headers"])
    analysis = importer.analyse(session, other.id, upload, mapping)
    assert analysis.contacted_by_campaign == [(campaign.name, 1)] and analysis.importable == 3
    analysis = importer.analyse(session, other.id, upload, mapping, skip_contacted=True)
    assert analysis.importable == 2
    result = importer.commit(session, other.id, analysis, "fill")
    assert (result.enrolled, result.skipped) == (2, 4)
    # Someone already in the campaign you import into isn't a warning: they just aren't added twice.
    assert importer.analyse(session, campaign.id, upload, mapping).contacted == []


def test_archived_contact_is_matched_and_restored(session, campaign):
    run_import(session, campaign, "Name,Email\nAna Lopez,ana@x.ch\n")
    ana = session.exec(select(Contact)).one()
    ana.archived_at = ana.created_at
    session.add(ana)
    session.commit()
    _, result = run_import(session, campaign, "Name,Email\nAna Lopez,ana@x.ch\n")
    session.refresh(ana)
    assert result.created == 0 and ana.archived_at is None


def test_commit_is_all_or_nothing(session, campaign, monkeypatch):
    calls = {"n": 0}
    real_enroll = importer.enroll

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("disk full")
        return real_enroll(*args, **kwargs)

    monkeypatch.setattr(importer, "enroll", flaky)
    with pytest.raises(RuntimeError):
        run_import(session, campaign, CSV)
    assert session.exec(select(Contact)).all() == []


def test_commit_refuses_invalid_mapping(session, campaign):
    upload = parse("A,B\nx,y\n")
    analysis = importer.analyse(session, campaign.id, upload, ["company", "extra"])
    with pytest.raises(ValidationError):
        importer.commit(session, campaign.id, analysis, "fill")


def test_upload_storage_roundtrip_and_token_validation():
    token = importer.save_upload(parse("Email\na@x.ch\n"), "list.csv")
    assert importer.load_upload(token)["filename"] == "list.csv"
    importer.delete_upload(token)
    with pytest.raises(ImportError_, match="expired"):
        importer.load_upload(token)
    with pytest.raises(ImportError_):
        importer.load_upload("../../secrets")
