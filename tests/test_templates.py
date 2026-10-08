"""Pipeline templates (Interview / Sales / Custom / saved) and adding missing automated stages."""
import json

import pytest

from app.models import SYSTEM_ROLES
from app.services import campaigns as svc
from app.services import pipeline
from app.services.campaigns import ValidationError

VALID = {"name": "Coffee chain", "about_me": "Researcher", "the_ask": "30-min call", "why_them": "",
         "tone": "Warm", "language": "English", "follow_up_days": "5", "max_follow_ups": "2",
         "model": "claude-sonnet-5-5"}


def names(session, campaign):
    return [s.name for s in svc.get_stages(session, campaign.id)]


@pytest.mark.parametrize("key", ["interview", "sales", "custom"])
def test_each_template_creates_its_stages_with_valid_roles(session, key):
    campaign = svc.create_campaign(session, {"name": key}, key)
    stages = svc.get_stages(session, campaign.id)
    assert [s.name for s in stages] == [n for n, *_ in svc.TEMPLATES[key][2]]
    roles = [s.system_role for s in stages if s.system_role]
    assert len(roles) == len(set(roles)) and set(roles) <= set(SYSTEM_ROLES)
    # Every template keeps the core jobs the existing automation needs.
    assert {"new", "contacted", "follow_up", "replied", "won", "lost"} <= set(roles)


def test_interview_has_no_separate_meeting_done_but_sales_does(session):
    interview = svc.create_campaign(session, {"name": "I"}, "interview")
    sales = svc.create_campaign(session, {"name": "S"}, "sales")
    assert pipeline.role_stage(session, interview.id, "meeting_done") is None
    assert pipeline.role_stage(session, sales.id, "meeting_done").name == "Call done"
    assert pipeline.role_stage(session, interview.id, "won").name == "Interview done"
    proposal = [s for s in svc.get_stages(session, sales.id) if s.name == "Proposal sent"][0]
    assert proposal.system_role is None  # your own stage: moved by hand, deletable


def test_unknown_template_is_rejected(session):
    with pytest.raises(ValidationError):
        svc.create_campaign(session, {"name": "X"}, "saved:999")


def test_older_campaign_can_add_interview_stages_in_their_natural_place(session):
    campaign = svc.create_campaign(session, {"name": "C"}, "custom")
    offers = {o["key"]: o["stages"] for o in svc.stages_to_add(session, campaign.id)}
    assert offers["interview"] == ["Get back to them", "Waiting on them", "Scheduling", "Interview scheduled"]
    assert offers["sales"][-1] == "Call done"
    svc.add_template_stages(session, campaign.id, "interview")
    assert names(session, campaign) == ["To contact", "Contacted", "Follow-up due", "Replied", "Get back to them",
                                        "Waiting on them", "Scheduling", "Interview scheduled", "Won", "Lost"]
    positions = [s.position for s in svc.get_stages(session, campaign.id)]
    assert positions == sorted(positions)
    # Interview is complete now; Sales would only add "Call done".
    assert [(o["key"], o["stages"]) for o in svc.stages_to_add(session, campaign.id)] == [("sales", ["Call done"])]
    with pytest.raises(ValidationError):
        svc.add_template_stages(session, campaign.id, "interview")
    with pytest.raises(ValidationError):
        svc.add_template_stages(session, campaign.id, "custom")


def test_added_role_stage_gets_unique_name(session):
    campaign = svc.create_campaign(session, {"name": "C"}, "custom")
    svc.add_stage(session, campaign.id, "Scheduling")  # your own stage with the same name
    stage = svc.add_role_stage(session, campaign.id, "agreed")
    assert stage.name == "Scheduling (auto)" and stage.system_role == "agreed"


def test_save_template_and_create_from_it(session):
    source = svc.create_campaign(session, {"name": "Source"}, "custom")
    svc.add_stage(session, source.id, "Partner call")
    svc.update_stage(session, svc.get_stages(session, source.id)[0], name="Prospects")
    template = svc.save_template(session, source.id, "Partnerships")
    copy = svc.create_campaign(session, {"name": "Copy"}, f"saved:{template.id}")
    assert names(session, copy) == names(session, source)
    assert [s.system_role for s in svc.get_stages(session, copy.id)] == \
        [s.system_role for s in svc.get_stages(session, source.id)]
    for bad in ("", "x" * 61, "partnerships", "Interview"):
        with pytest.raises(ValidationError):
            svc.save_template(session, source.id, bad)
    svc.delete_template(session, template.id)
    assert names(session, copy)[0] == "Prospects"  # campaigns made from it keep their stages
    assert svc.list_templates(session) == []


# ---- Screens ---------------------------------------------------------------------------------

def test_new_campaign_page_offers_templates_and_creates_sales_pipeline(client, session):
    html = client.get("/campaigns/new").text
    for name in ("Interview", "Sales", "Custom"):
        assert f"<strong>{name}</strong>" in html
    assert 'value="interview" form="campaign-form"\n                   checked' in html
    r = client.post("/campaigns", data={**VALID, "template": "sales"}, follow_redirects=False)
    assert r.status_code == 303
    campaign = svc.list_campaigns(session)[0]
    assert "Call scheduled" in names(session, campaign)


def test_creating_with_a_deleted_template_shows_an_error(client, session):
    r = client.post("/campaigns", data={**VALID, "template": "saved:42"})
    assert r.status_code == 422 and "Pick one of the pipeline templates." in r.text
    assert svc.list_campaigns(session) == []


def test_stage_editor_adds_template_stages_and_saves_template(client, session):
    campaign = svc.create_campaign(session, {"name": "C"}, "custom")
    html = client.get(f"/campaigns/{campaign.id}/settings").text
    assert "Add automatic stages" in html and "Interview stages" in html and "Sales stages" in html
    r = client.post(f"/campaigns/{campaign.id}/stages/from-template", data={"template": "interview"})
    assert "Get back to them" in r.text and "Interview stages" not in r.text and "Sales stages" in r.text
    assert json.loads(r.headers["HX-Trigger"])["toast"]["message"].startswith("Added “Get back to them”")
    r = client.post(f"/campaigns/{campaign.id}/templates", data={"name": "My flow"})
    assert "Saved as template" in r.headers["HX-Trigger"]
    assert "<strong>My flow</strong>" in client.get("/campaigns/new").text
    template = svc.list_templates(session)[0]
    client.post(f"/templates/{template.id}/delete")
    assert "<strong>My flow</strong>" not in client.get("/campaigns/new").text


def test_complete_sales_campaign_hides_add_automatic_stages(client, session):
    campaign = svc.create_campaign(session, {"name": "S"}, "sales")
    assert "Add automatic stages" not in client.get(f"/campaigns/{campaign.id}/settings").text


def test_drafting_is_replaced_by_outlook_note_in_all_conversation_stages(client, session, campaign, monkeypatch):
    from tests.test_drafting import add
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-000000000000000000000")
    _, enrollment = add(session, campaign)
    for role in ("your_turn", "their_turn", "agreed", "meeting"):
        pipeline.move_enrollments(session, [enrollment], pipeline.role_stage(session, campaign.id, role).id)
        session.commit()
        html = client.get(f"/enrollments/{enrollment.id}/panel").text
        assert "Answer from their email in Outlook" in html and "Draft email" not in html, role
