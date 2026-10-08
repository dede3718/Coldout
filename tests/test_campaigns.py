import pytest

from app.models import SYSTEM_ROLES, Contact, Enrollment
from app.services import campaigns as svc
from app.services.campaigns import CampaignForm, ValidationError

VALID = {"name": "Coffee chain", "about_me": "Researcher", "the_ask": "30-min call", "why_them": "",
         "tone": "Warm", "language": "English", "follow_up_days": "5", "max_follow_ups": "2",
         "model": "claude-sonnet-5-5"}


# ---- Service rules --------------------------------------------------------------------

def test_new_campaign_gets_default_stages(session, campaign):
    stages = svc.get_stages(session, campaign.id)
    assert [s.name for s in stages] == [n for n, *_ in svc.DEFAULT_STAGES]
    assert [s.position for s in stages] == list(range(len(stages)))
    assert {s.system_role for s in stages} == {r for *_, r in svc.DEFAULT_STAGES}
    assert {s.system_role for s in stages} <= set(SYSTEM_ROLES)


@pytest.mark.parametrize("field,value", [
    ("name", ""), ("name", "   "), ("name", "x" * 121), ("follow_up_days", "0"),
    ("follow_up_days", "abc"), ("max_follow_ups", "9"), ("model", "gpt-5"),
])
def test_form_validation_rejects_bad_values(field, value):
    form = CampaignForm(**{**VALID, field: value})
    with pytest.raises(ValidationError) as exc:
        form.validate()
    assert field in exc.value.errors


def test_form_validation_cleans_values():
    clean = CampaignForm(**{**VALID, "name": "  Coffee  "}).validate()
    assert clean["name"] == "Coffee" and clean["follow_up_days"] == 5


def test_add_open_stage_goes_before_closed_stages(session, campaign):
    svc.add_stage(session, campaign.id, "Interview booked")
    names = [s.name for s in svc.get_stages(session, campaign.id)]
    assert names.index("Interview booked") == names.index("Interview done") - 1


def test_add_closed_stage_goes_last(session, campaign):
    svc.add_stage(session, campaign.id, "Not relevant", "lost")
    assert svc.get_stages(session, campaign.id)[-1].name == "Not relevant"


def test_stage_names_unique_case_insensitive(session, campaign):
    with pytest.raises(ValidationError):
        svc.add_stage(session, campaign.id, "contacted")


def test_system_stage_cannot_be_deleted(session, campaign):
    stage = svc.get_stages(session, campaign.id)[0]
    with pytest.raises(ValidationError):
        svc.delete_stage(session, stage)


def test_stage_with_contacts_cannot_be_deleted(session, campaign):
    stage = svc.add_stage(session, campaign.id, "Custom")
    contact = Contact(first_name="A")
    session.add(contact)
    session.commit()
    session.add(Enrollment(campaign_id=campaign.id, contact_id=contact.id, stage_id=stage.id))
    session.commit()
    with pytest.raises(ValidationError):
        svc.delete_stage(session, stage)


def test_delete_keeps_positions_contiguous(session, campaign):
    stage = svc.add_stage(session, campaign.id, "Temp")
    svc.delete_stage(session, stage)
    stages = svc.get_stages(session, campaign.id)
    assert [s.position for s in stages] == list(range(len(stages)))


def test_reorder_requires_complete_list(session, campaign):
    ids = [s.id for s in svc.get_stages(session, campaign.id)]
    with pytest.raises(ValidationError):
        svc.reorder_stages(session, campaign.id, ids[:-1])
    svc.reorder_stages(session, campaign.id, list(reversed(ids)))
    assert [s.id for s in svc.get_stages(session, campaign.id)] == list(reversed(ids))


# ---- Pages & routes -------------------------------------------------------------------

def test_empty_campaign_list_shows_onboarding(client):
    r = client.get("/campaigns")
    assert r.status_code == 200
    assert "Start your first campaign" in r.text


def test_home_redirects_to_campaigns(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/campaigns"


def test_create_campaign_flow(client, engine):
    r = client.post("/campaigns", data=VALID, follow_redirects=False)
    assert r.status_code == 303
    location = r.headers["location"]
    page = client.get(location)
    assert page.status_code == 200
    assert "Coffee chain" in page.text and "To contact" in page.text
    assert "created" in page.text  # flash toast carried over the redirect
    # Flash shows once only
    assert "created" not in client.get(location).text


def test_create_campaign_with_errors_keeps_input(client):
    r = client.post("/campaigns", data={**VALID, "name": "", "about_me": "Keep me"})
    assert r.status_code == 422
    assert "Give the campaign a name." in r.text and "Keep me" in r.text


def test_edit_campaign(client, campaign):
    r = client.post(f"/campaigns/{campaign.id}/settings", data={**VALID, "name": "New name"})
    assert r.status_code == 200 and "Settings saved." in r.text and "New name" in r.text


def test_archive_and_restore(client, campaign):
    client.post(f"/campaigns/{campaign.id}/archive")
    assert campaign.name not in client.get("/campaigns").text
    assert campaign.name in client.get("/campaigns?archived=1").text
    client.post(f"/campaigns/{campaign.id}/restore")
    assert campaign.name in client.get("/campaigns").text


def test_missing_campaign_is_404(client):
    r = client.get("/campaigns/999")
    assert r.status_code == 404 and "Campaign not found" in r.text


def test_stage_editor_routes(client, session, campaign):
    r = client.post(f"/campaigns/{campaign.id}/stages", data={"name": "Interview booked", "kind": "open"})
    assert r.status_code == 200 and "Interview booked" in r.text
    assert "toast" in r.headers["hx-trigger"]

    dup = client.post(f"/campaigns/{campaign.id}/stages", data={"name": "Interview booked"})
    assert "already a stage" in dup.headers["hx-trigger"]

    stage = next(s for s in svc.get_stages(session, campaign.id) if s.name == "Interview booked")
    client.post(f"/stages/{stage.id}/update", data={"name": "Call booked", "color": "teal"})
    session.expire_all()
    stage = next(s for s in svc.get_stages(session, campaign.id) if s.id == stage.id)
    assert (stage.name, stage.color) == ("Call booked", "teal")

    ids = [s.id for s in svc.get_stages(session, campaign.id)]
    r = client.post(f"/campaigns/{campaign.id}/stages/reorder", data={"order": list(reversed(ids))})
    assert "Stage order saved." in r.headers["hx-trigger"]

    stage_id = stage.id
    r = client.post(f"/stages/{stage_id}/delete")
    assert "deleted" in r.headers["hx-trigger"]
    session.expire_all()
    assert stage_id not in [s.id for s in svc.get_stages(session, campaign.id)]


def test_empty_rename_is_rejected_and_name_kept(client, session, campaign):
    stage = svc.get_stages(session, campaign.id)[1]
    r = client.post(f"/stages/{stage.id}/update", data={"name": "  "})
    assert "needs a name" in r.headers["hx-trigger"]
    session.expire_all()
    assert svc.get_stages(session, campaign.id)[1].name == "Contacted"


def test_cross_site_post_is_blocked(client):
    r = client.post("/campaigns", data=VALID, headers={"origin": "https://evil.example"})
    assert r.status_code == 403


def test_same_origin_post_is_allowed(client):
    r = client.post("/campaigns", data=VALID, headers={"origin": "http://testserver"},
                    follow_redirects=False)
    assert r.status_code == 303


def test_campaign_list_shows_counts(client, session, campaign):
    stage = svc.get_stages(session, campaign.id)[0]
    for i in range(3):
        contact = Contact(first_name=f"C{i}")
        session.add(contact)
        session.commit()
        session.add(Enrollment(campaign_id=campaign.id, contact_id=contact.id, stage_id=stage.id))
    session.commit()
    assert "3 contacts" in client.get("/campaigns").text
