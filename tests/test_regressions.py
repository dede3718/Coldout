"""Regressions found while testing with real use."""
from sqlmodel import select

from app.models import Contact, StageChange
from app.services import campaigns as camp_svc
from app.services import contacts as svc
from app.services.contacts import ContactForm


def add(session, campaign, **values):
    clean = ContactForm.from_mapping(values).validate()
    contact = svc.apply_to_contact(session, Contact(), clean, "overwrite")
    enrollment, _ = svc.enroll(session, campaign.id, contact)
    session.commit()
    return contact, enrollment


def test_campaign_count_ignores_deleted_contacts(client, session, campaign):
    add(session, campaign, first_name="Ana")
    gone, _ = add(session, campaign, first_name="Bo")
    client.post(f"/contacts/{gone.id}/archive")  # "Delete contact"
    assert sum(camp_svc.stage_counts(session, campaign.id).values()) == 1
    assert "1 contact<" in client.get("/campaigns").text.replace(" ", "").replace("1contact", "1 contact")


def test_deleting_a_stage_that_held_removed_or_deleted_contacts(client, session, campaign):
    stage = camp_svc.add_stage(session, campaign.id, "Interview booked")
    removed, e1 = add(session, campaign, first_name="Removed")
    deleted, e2 = add(session, campaign, first_name="Deleted")
    for e in (e1, e2):
        svc.move_stage(session, e, stage.id)
    svc.remove_from_campaign(session, e1)
    client.post(f"/contacts/{deleted.id}/archive")

    r = client.post(f"/stages/{stage.id}/delete")
    assert r.status_code == 200 and "deleted" in r.headers["hx-trigger"]
    assert "Interview booked" not in [s.name for s in camp_svc.get_stages(session, campaign.id)]
    # History is kept, and restoring the deleted contact puts them back on a visible stage
    assert session.exec(select(StageChange).where(StageChange.to_stage_id == stage.id)).all()
    client.post(f"/contacts/{deleted.id}/restore")
    board = client.get(f"/campaigns/{campaign.id}").text
    assert "Deleted" in board
    session.expire_all()
    assert session.get(type(e2), e2.id).stage_id == svc.stage_for_role(session, campaign.id, "new").id


def test_import_summary_states_the_arithmetic(client, session, campaign, tmp_path, monkeypatch):
    import io
    from app.services import importer
    monkeypatch.setattr(importer, "IMPORT_DIR", tmp_path / "imports")
    csv_bytes = b"Name,Email\nAna Lopez,ana@x.ch\nBo Berg,bo@x.ch\nBad Row,broken@\n"
    r = client.post(f"/campaigns/{campaign.id}/import",
                    files={"file": ("c.csv", io.BytesIO(csv_bytes), "text/csv")}, follow_redirects=False)
    page = client.get(r.headers["location"]).text
    assert "3 rows in the file → 2 will be imported, 1 skipped." in page


def test_context_menu_data_on_cards_and_rows(client, session, campaign):
    contact, enrollment = add(session, campaign, first_name="Ana")
    for url in (f"/campaigns/{campaign.id}", f"/campaigns/{campaign.id}/rows"):
        html = client.get(url).text
        assert f'data-ctx-enrollment="{enrollment.id}"' in html and f'data-ctx-contact="{contact.id}"' in html, url
    assert f'data-ctx-contact="{contact.id}"' in client.get("/contacts").text
    assert 'id="context-menu"' in client.get("/contacts").text


def test_close_drawer_event_names_the_contact(client, session, campaign):
    contact, enrollment = add(session, campaign, first_name="Ana")
    r = client.post(f"/enrollments/{enrollment.id}/remove")
    assert f'"closeDrawer": {{"contact": {contact.id}}}' in r.headers["hx-trigger"]


def test_deleted_stage_name_can_be_reused(session, campaign):
    stage = camp_svc.add_stage(session, campaign.id, "Interview booked")
    camp_svc.delete_stage(session, stage)
    camp_svc.add_stage(session, campaign.id, "Interview booked")  # no "already a stage" error


def test_update_banner_appears_when_files_change_after_start(client, monkeypatch):
    """Regression: a running app mixed old code with live-reloaded new templates (500 on /sync)."""
    from app import web
    monkeypatch.setattr(web, "_update_check", {"at": 0.0, "pending": False})
    monkeypatch.setattr(web, "_STARTED_AT", 4102444800.0)  # year 2100: nothing is newer
    assert "Coldout has been updated" not in client.get("/campaigns").text
    monkeypatch.setattr(web, "_update_check", {"at": 0.0, "pending": False})
    monkeypatch.setattr(web, "_STARTED_AT", 0.0)  # every file is newer than the process
    assert "Coldout has been updated" in client.get("/campaigns").text


def test_templates_do_not_reload_while_running():
    from app.web import templates
    assert templates.env.auto_reload is False


def test_healthz_tells_the_launcher_who_is_running(client, monkeypatch):
    import os
    from app import web
    monkeypatch.setattr(web, "_update_check", {"at": 0.0, "pending": False})
    monkeypatch.setattr(web, "_STARTED_AT", 4102444800.0)
    data = client.get("/healthz").json()
    assert data == {"app": "coldout", "pid": os.getpid(), "update_pending": False}
    monkeypatch.setattr(web, "_STARTED_AT", 0.0)
    assert client.get("/healthz").json()["update_pending"] is True  # force=True: no 30 s cache
