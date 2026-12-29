import io
import json
import re

import pytest
from sqlmodel import select

from app.models import Company, Contact, Enrollment, StageChange
from app.services import campaigns as camp_svc
from app.services import contacts as svc
from app.services import importer
from app.services.campaigns import ValidationError
from app.services.contacts import ContactForm


@pytest.fixture(autouse=True)
def import_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(importer, "IMPORT_DIR", tmp_path / "imports")


def add(session, campaign, **values):
    clean = ContactForm.from_mapping(values).validate()
    contact = svc.apply_to_contact(session, Contact(), clean, "overwrite")
    enrollment, _ = svc.enroll(session, campaign.id, contact)
    session.commit()
    return contact, enrollment


# ---- Validation & service rules --------------------------------------------------------------

@pytest.mark.parametrize("values,field", [
    ({}, "first_name"), ({"email": "nope"}, "email"), ({"first_name": "A", "website": "x.ch"}, "company"),
    ({"first_name": "x" * 101}, "first_name"),
])
def test_contact_form_rejects(values, field):
    with pytest.raises(ValidationError) as exc:
        ContactForm.from_mapping(values).validate()
    assert field in exc.value.errors


def test_contact_form_cleans():
    clean = ContactForm.from_mapping({"first_name": "  Ana  ", "email": " ANA@X.CH ", "company": "C",
                                      "website": "c.ch", "linkedin": "linkedin.com/in/ana"}).validate()
    assert clean["first_name"] == "Ana" and clean["email"] == "ana@x.ch"
    assert clean["website"] == "https://c.ch" and clean["linkedin"] == "https://linkedin.com/in/ana"


def test_edit_overwrite_can_clear_company_and_fields(session, campaign):
    contact, _ = add(session, campaign, first_name="Ana", company="Roaster", role="Buyer")
    svc.apply_to_contact(session, contact, ContactForm.from_mapping({"first_name": "Ana"}).validate(), "overwrite")
    session.commit()
    assert contact.company_id is None and contact.role is None


def test_fill_mode_keeps_existing_values(session, campaign):
    contact, _ = add(session, campaign, first_name="Ana", role="Buyer")
    svc.apply_to_contact(session, contact, {"first_name": "X", "role": "CEO", "notes": "new"}, "fill")
    assert (contact.first_name, contact.role, contact.notes) == ("Ana", "Buyer", "new")


def test_companies_matched_case_and_accent_insensitive(session, campaign):
    add(session, campaign, first_name="A", company="Café Zürich")
    add(session, campaign, first_name="B", company="cafe zurich")
    assert len(session.exec(select(Company)).all()) == 1


def test_enroll_is_idempotent_and_logs_history(session, campaign):
    contact, enrollment = add(session, campaign, first_name="Ana")
    again, added = svc.enroll(session, campaign.id, contact)
    assert again.id == enrollment.id and added is False
    assert len(session.exec(select(StageChange)).all()) == 1


def test_reenroll_after_removal_restarts_pipeline(session, campaign):
    contact, enrollment = add(session, campaign, first_name="Ana")
    replied = svc.stage_for_role(session, campaign.id, "replied")
    svc.move_stage(session, enrollment, replied.id)
    svc.remove_from_campaign(session, enrollment)
    back, added = svc.enroll(session, campaign.id, contact)
    session.commit()
    assert added and back.id == enrollment.id and back.archived_at is None
    assert back.stage_id == svc.stage_for_role(session, campaign.id, "new").id


def test_move_stage_validates_campaign(session, campaign):
    _, enrollment = add(session, campaign, first_name="Ana")
    other = camp_svc.create_campaign(session, {"name": "Other"})
    with pytest.raises(ValidationError):
        svc.move_stage(session, enrollment, camp_svc.get_stages(session, other.id)[1].id)
    contacted = svc.stage_for_role(session, campaign.id, "contacted")
    assert svc.move_stage(session, enrollment, contacted.id) is True
    assert svc.move_stage(session, enrollment, contacted.id) is False  # no-op


def test_search_is_accent_insensitive_and_covers_extra(session, campaign):
    c, _ = add(session, campaign, first_name="Élise", last_name="Müller", company="Café SA")
    c.extra = {"Origin": "Huila, Colombia"}
    session.add(c)
    add(session, campaign, first_name="Bo", company="Other")
    session.commit()
    names = lambda q: [r.name for r in svc.campaign_rows(session, campaign.id, q=q)]
    assert names("elise muller") == ["Élise Müller"]
    assert names("CAFE") == ["Élise Müller"]
    assert names("colombia") == ["Élise Müller"]
    assert names("nobody") == []


def test_stage_filter_and_sorts(session, campaign):
    _, e1 = add(session, campaign, first_name="Zoe", company="Alpha")
    add(session, campaign, first_name="Adam", company="Beta")
    svc.move_stage(session, e1, svc.stage_for_role(session, campaign.id, "contacted").id)
    by = lambda **kw: [r.name for r in svc.campaign_rows(session, campaign.id, **kw)]
    assert by(sort="name") == ["Adam", "Zoe"]
    assert by(sort="company") == ["Zoe", "Adam"]
    assert by(sort="added") == ["Adam", "Zoe"]
    assert by(stage_id=e1.stage_id) == ["Zoe"]


def test_deleted_contacts_are_hidden_from_the_campaign(session, campaign):
    add(session, campaign, first_name="Ana")
    gone, _ = add(session, campaign, first_name="Gone")
    gone.archived_at = gone.created_at
    session.add(gone)
    session.commit()
    assert [r.name for r in svc.campaign_rows(session, campaign.id)] == ["Ana"]


# ---- Pages & routes -----------------------------------------------------------------------

def hx(response) -> str:
    return response.headers.get("hx-trigger", "")


def test_campaign_page_empty_state_then_list(client, session, campaign):
    assert "Add the people you want to reach" in client.get(f"/campaigns/{campaign.id}").text
    add(session, campaign, first_name="Ana", company="Roaster", role="Buyer")
    page = client.get(f"/campaigns/{campaign.id}").text
    assert "Ana" in page and "Roaster" in page and "Buyer" in page and "No email" in page
    assert 'id="stage-tabs"' in page


def test_panel_openers_never_inherit_outer_swap(client, session, campaign):
    """Regression: elements inside an outerHTML-swapping container destroyed #drawer-body."""
    add(session, campaign, first_name="Ana")
    pages = [f"/campaigns/{campaign.id}", f"/campaigns/{campaign.id}/rows"]
    for url in pages:
        tags = re.findall(r"<[^>]*hx-target=\"#drawer-body\"[^>]*>", client.get(url).text)
        assert tags, url
        for tag in tags:
            assert 'hx-swap="innerHTML"' in tag, (url, tag)


def test_create_contact_from_panel(client, session, campaign):
    r = client.post(f"/campaigns/{campaign.id}/contacts",
                    data={"first_name": "Ana", "email": "ana@x.ch", "company": "Roaster"})
    assert r.status_code == 200 and "contactsChanged" in hx(r) and "added to the campaign" in hx(r)
    assert "Stage" in r.text and "Save changes" in r.text  # panel for the new contact
    assert session.exec(select(Enrollment)).one()


def test_create_contact_validation_error(client, session, campaign):
    r = client.post(f"/campaigns/{campaign.id}/contacts", data={"email": "bad"})
    assert "fix the highlighted" in hx(r) and "look like an email" in r.text
    assert session.exec(select(Contact)).all() == []


def test_duplicate_detection_offers_existing_contact(client, session, campaign):
    other = camp_svc.create_campaign(session, {"name": "Other"})
    existing, _ = add(session, other, first_name="Ana", email="ana@x.ch")
    r = client.post(f"/campaigns/{campaign.id}/contacts", data={"first_name": "Ana", "email": "ANA@x.ch", "role": "Buyer"})
    assert "already in your contacts" in r.text and "Use existing contact" in r.text and "Other" in r.text
    assert session.exec(select(Enrollment).where(Enrollment.campaign_id == campaign.id)).all() == []

    r = client.post(f"/campaigns/{campaign.id}/contacts",
                    data={"first_name": "Ana", "email": "ana@x.ch", "role": "Buyer", "use_existing": str(existing.id)})
    assert "added to the campaign" in hx(r)
    assert len(session.exec(select(Contact)).all()) == 1
    session.refresh(existing)
    assert existing.role == "Buyer"  # empty field filled


def test_duplicate_already_in_this_campaign_offers_to_open_it(client, session, campaign):
    _, enrollment = add(session, campaign, first_name="Ana", email="ana@x.ch")
    r = client.post(f"/campaigns/{campaign.id}/contacts", data={"first_name": "Ana", "email": "ana@x.ch"})
    assert "already in this campaign" in r.text and f"/enrollments/{enrollment.id}/panel" in r.text
    assert "Use existing contact" not in r.text


def test_panel_edit_and_email_conflict(client, session, campaign):
    add(session, campaign, first_name="Bo", email="bo@x.ch")
    _, enrollment = add(session, campaign, first_name="Ana", email="ana@x.ch")
    r = client.post(f"/enrollments/{enrollment.id}/contact", data={"first_name": "Ana", "email": "bo@x.ch"})
    assert "Another contact already uses this email." in r.text
    r = client.post(f"/enrollments/{enrollment.id}/contact",
                    data={"first_name": "Ana", "last_name": "Lopez", "email": "ana@x.ch", "notes": "Met in Bern"})
    assert "Contact saved." in hx(r) and "Ana Lopez" in r.text


def test_panel_stage_change(client, session, campaign):
    _, enrollment = add(session, campaign, first_name="Ana")
    contacted = svc.stage_for_role(session, campaign.id, "contacted")
    r = client.post(f"/enrollments/{enrollment.id}/stage", data={"stage_id": contacted.id})
    events = json.loads(hx(r))
    assert events["toast"]["message"] == "Moved Ana to “Contacted”." and events["contactsChanged"]
    assert events["toast"]["action"]["label"] == "Undo"
    session.refresh(enrollment)
    assert enrollment.stage_id == contacted.id


def test_remove_from_campaign_keeps_contact(client, session, campaign):
    contact, enrollment = add(session, campaign, first_name="Ana")
    r = client.post(f"/enrollments/{enrollment.id}/remove")
    assert "closeDrawer" in hx(r)
    assert client.get(f"/enrollments/{enrollment.id}/panel").status_code == 404
    session.refresh(contact)
    assert contact.archived_at is None


def test_delete_contact_from_campaign_panel_and_undo(client, session, campaign):
    other = camp_svc.create_campaign(session, {"name": "Other"})
    contact, enrollment = add(session, campaign, first_name="Ana", email="ana@x.ch")
    svc.enroll(session, other.id, contact)
    session.commit()

    panel = client.get(f"/enrollments/{enrollment.id}/panel").text
    assert f"/contacts/{contact.id}/archive" in panel and "Delete contact" in panel
    assert "also be removed from 1 other campaign" in panel

    r = client.post(f"/contacts/{contact.id}/archive")
    events = r.headers["hx-trigger"]
    assert "closeDrawer" in events and "deleted from every campaign" in events
    assert f'"url": "/contacts/{contact.id}/restore"' in events and '"label": "Undo"' in events
    for url in (f"/campaigns/{campaign.id}", f"/campaigns/{other.id}"):
        assert "Ana" not in client.get(url).text, url

    r = client.post(f"/contacts/{contact.id}/restore")
    assert "restored" in r.headers["hx-trigger"] and "contactsChanged" in r.headers["hx-trigger"]
    for url in (f"/campaigns/{campaign.id}", f"/campaigns/{other.id}"):
        assert "Ana" in client.get(url).text, url  # back everywhere, same stage


# ---- Add from another campaign ------------------------------------------------------------

def test_add_people_from_another_campaign(client, session, campaign):
    old = camp_svc.create_campaign(session, {"name": "Old one"})
    ana, e_ana = add(session, old, first_name="Ana", email="ana@x.ch")
    bo, _ = add(session, old, first_name="Bo")
    here, _ = add(session, old, first_name="Cy")
    svc.enroll(session, campaign.id, here)
    svc.move_stage(session, e_ana, svc.stage_for_role(session, old.id, "contacted").id)
    camp_svc.set_archived(session, old, True)

    assert "Add from another campaign" in client.get(f"/campaigns/{campaign.id}").text
    html = client.get(f"/campaigns/{campaign.id}/contacts/reuse").text
    assert "Old one (archived) (2)" in html  # archived campaigns count; Cy is already here
    assert f'value="{ana.id}"' in html and f'value="{bo.id}"' in html and f'value="{here.id}"' not in html
    assert html.count("already contacted") == 1  # Ana

    r = client.post(f"/campaigns/{campaign.id}/contacts/reuse", data={"ids": [str(ana.id), str(bo.id)]})
    events = json.loads(hx(r))
    assert events["toast"]["message"] == f"2 people added to “{campaign.name}” (To contact)."
    assert events["closeDrawer"] is True and events["contactsChanged"]
    names = lambda c: {row.name for row in svc.campaign_rows(session, c.id)}  # noqa: E731
    assert names(campaign) == {"Ana", "Bo", "Cy"} and names(old) == {"Ana", "Bo", "Cy"}
    assert "Add from another campaign" not in client.get(f"/campaigns/{campaign.id}").text  # nobody left to add

    client.post(events["toast"]["action"]["url"])  # Undo
    session.expire_all()
    assert names(campaign) == {"Cy"} and names(old) == {"Ana", "Bo", "Cy"}


def test_people_removed_from_every_campaign_can_still_be_added_back(client, session, campaign):
    contact, enrollment = add(session, campaign, first_name="Ana")
    client.post(f"/enrollments/{enrollment.id}/remove")
    html = client.get(f"/campaigns/{campaign.id}/contacts/reuse").text
    assert "Not in any campaign (1)" in html and "Ana" in html
    r = client.post(f"/campaigns/{campaign.id}/contacts/reuse", data={"ids": str(contact.id)})
    assert "Ana added to" in json.loads(hx(r))["toast"]["message"]
    assert "Ana" in client.get(f"/campaigns/{campaign.id}/rows").text


def test_reuse_needs_a_selection_and_ignores_deleted_people(client, session, campaign):
    other = camp_svc.create_campaign(session, {"name": "Other"})
    gone, _ = add(session, other, first_name="Gone")
    client.post(f"/contacts/{gone.id}/archive")
    assert "Everyone you have is already in this campaign" in client.get(f"/campaigns/{campaign.id}/contacts/reuse").text
    for data in ({}, {"ids": "abc"}, {"ids": str(gone.id)}):
        assert "Select at least one person." in hx(client.post(f"/campaigns/{campaign.id}/contacts/reuse", data=data))


def test_the_old_all_contacts_address_leads_to_campaigns(client):
    r = client.get("/contacts", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/campaigns"
    assert "All contacts" not in client.get("/campaigns").text


def test_table_page_search_and_rows_endpoint(client, session, campaign):
    add(session, campaign, first_name="Élise", company="Café SA")
    add(session, campaign, first_name="Bo", company="Other")
    page = client.get(f"/campaigns/{campaign.id}")
    assert page.status_code == 200 and re.search(r'>Everyone</span>\s*<span class="go-count[^"]*">2<', page.text)
    rows = client.get(f"/campaigns/{campaign.id}/rows", params={"q": "cafe"}).text
    assert "Élise" in rows and "Bo" not in rows 
    assert "No one here matches “zzz”" in client.get(f"/campaigns/{campaign.id}/rows", params={"q": "zzz"}).text


# ---- Import flow over HTTP ----------------------------------------------------------------

def upload(client, campaign, content: bytes, name="contacts.csv"):
    return client.post(f"/campaigns/{campaign.id}/import",
                       files={"file": (name, io.BytesIO(content), "text/csv")}, follow_redirects=False)


def test_import_flow_end_to_end(client, session, campaign):
    csv_bytes = "Prénom;Nom;Courriel;Société;Origine\nÉlise;Müller;elise@cafe.ch;Café SA;Huila\nBo;Berg;;Other;\n".encode("cp1252")
    r = upload(client, campaign, csv_bytes)
    assert r.status_code == 303
    map_url = r.headers["location"]
    token = map_url.rsplit("/", 1)[1]
    page = client.get(map_url).text
    assert "Check the columns" in page and "Prénom" in page and "<strong>2</strong> new people" in page
    assert "Import 2 people" in page and "skipped" not in page

    # Changing the mapping re-analyses: mapping email column to "ignore" still leaves names.
    form = {"col_0": "first_name", "col_1": "last_name", "col_2": "email", "col_3": "company",
            "col_4": "extra", "strategy": "fill"}
    analysis = client.post(f"{map_url}/analyse", data={**form, "col_2": "email", "col_1": "email"}).text
    assert "several columns" in analysis

    r = client.post(map_url, data=form, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/campaigns/{campaign.id}"
    table = client.get(r.headers["location"]).text
    assert "Import done: 2 contacts added" in table and "Élise Müller" in table
    assert not (importer.IMPORT_DIR / f"{token}.json").exists()
    elise = session.exec(select(Contact).where(Contact.email == "elise@cafe.ch")).one()
    assert elise.extra == {"Origine": "Huila"}


def test_import_upload_errors(client, campaign):
    r = upload(client, campaign, b"PK\x03\x04zip")
    assert r.status_code == 422 and "CSV UTF-8" in r.text
    r = client.post(f"/campaigns/{campaign.id}/import", data={}, follow_redirects=False)
    assert r.status_code == 422 and "Choose a CSV file" in r.text


def test_import_expired_token_redirects(client, campaign):
    r = client.get(f"/campaigns/{campaign.id}/import/{'a' * 32}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("/import")


def test_import_commit_with_invalid_mapping_shows_error(client, campaign):
    r = upload(client, campaign, b"A,B\nx,y\n")
    map_url = r.headers["location"]
    r = client.post(map_url, data={"col_0": "company", "col_1": "extra", "strategy": "fill"})
    assert r.status_code == 422 and "at least one column" in r.text


def test_import_warns_about_people_contacted_in_another_campaign(client, session, campaign):
    coffee = camp_svc.create_campaign(session, {"name": "Coffee"})
    _, e = add(session, coffee, first_name="Ana", email="ana@x.ch")
    add(session, coffee, first_name="Bo", email="bo@x.ch")  # in Coffee, never contacted
    svc.move_stage(session, e, svc.stage_for_role(session, coffee.id, "contacted").id)

    map_url = upload(client, campaign, b"Name,Email\nAna,ana@x.ch\nBo,bo@x.ch\nCy,cy@x.ch\n").headers["location"]
    page = client.get(map_url).text
    assert "You already contacted 1 of these people in “Coffee”." in page and "Import 3 people" in page
    form = {"col_0": "full_name", "col_1": "email", "strategy": "fill", "skip_contacted": "1"}
    analysis = client.post(f"{map_url}/analyse", data=form).text
    assert "Import 2 people" in analysis and "<strong>1</strong> row skipped" in analysis and "checked> Leave" in analysis

    r = client.post(map_url, data=form)
    assert "Import done: 2 contacts added to the campaign, 1 new, 1 existing updated, 1 row skipped." in r.text
    assert {row.name for row in svc.campaign_rows(session, campaign.id)} == {"Bo", "Cy"}
