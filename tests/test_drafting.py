"""M5a: drafting with Claude (faked), editing, Open in Outlook (faked), and the link with Outlook sync."""
import json
from datetime import timedelta

import pytest
from sqlmodel import select

from app.models import AiCall, Campaign, Contact, Enrollment, Message, utcnow
from app.services import drafting, mail_sync, pipeline
from app.services import contacts as csvc
from app.services.contacts import ContactForm
from app.services.drafting import DraftError
from app.services.outlook import OutlookUnavailable, SentEmail, insert_above_signature, text_to_html
from tests.conftest import FakeWriter


def add(session, campaign, first="Ana", email="ana@roastery.example", **fields):
    clean = ContactForm.from_mapping({"first_name": first, "email": email, **fields}).validate()
    contact = csvc.apply_to_contact(session, Contact(), clean, "overwrite")
    enrollment, _ = csvc.enroll(session, campaign.id, contact)
    session.commit()
    return contact, enrollment


def events(response) -> dict:
    return json.loads(response.headers.get("HX-Trigger", "{}"))


def send(session, email, subject, at=None, key="m1"):
    session.expire_all()  # the routes changed rows through their own session
    mail_sync.sync_emails(session, [SentEmail(external_id=key, sent_at=at or utcnow(), subject=subject,
                                              recipients=[email])])


# ---- Prompt -----------------------------------------------------------------------------------

def test_cache_tokens_are_logged_and_priced(session, campaign):
    from app.models import AiCall
    from app.services.drafting import DraftResult

    class CachingWriter:
        def fill(self, model, system, user):
            return DraftResult("", "", model, input_tokens=300, output_tokens=300,
                               cache_write_tokens=0, cache_read_tokens=800, parts={1: "Yes."})
    campaign.example_emails, campaign.example_fidelity = "Subject: S\n\n[one sentence on their work]", 1
    session.add(campaign)
    _, enrollment = add(session, campaign)
    drafting.generate_draft(session, enrollment, CachingWriter())
    call = session.exec(select(AiCall)).one()
    assert (call.cache_read_tokens, call.cache_write_tokens) == (800, 0)
    assert call.cost_usd == pytest.approx((300 * 2 + 800 * 0.1 * 2 + 300 * 10) / 1_000_000)


def test_sent_email_but_already_replied_is_not_a_follow_up(session, campaign):
    _, enrollment = add(session, campaign)
    session.add(Message(enrollment_id=enrollment.id, direction="out", status="sent", subject="Hi",
                        sent_at=utcnow(), external_id="y"))
    pipeline.move_enrollments(session, [enrollment], pipeline.role_stage(session, campaign.id, "replied").id)
    session.commit()
    assert not drafting.is_follow_up(session, enrollment)


def test_invalid_stored_model_falls_back_to_default(session, campaign):
    campaign.model = "claude-old-model"
    assert drafting.campaign_model(campaign) == drafting.DEFAULT_MODEL


# ---- Generating and cost ----------------------------------------------------------------------

def test_generate_then_regenerate_keeps_one_draft_and_logs_each_call(session, campaign):
    _, enrollment = add(session, campaign)
    writer = FakeWriter()
    first = drafting.generate_draft(session, enrollment, writer)
    second = drafting.generate_draft(session, enrollment, writer, "shorter")
    assert first.id == second.id and second.subject == "Interview request 2" and second.status == "draft"
    calls = session.exec(select(AiCall)).all()
    # The campaign's email, the first draft (made from it, free) and the rewrite you asked for.
    assert [(c.purpose, c.cost_usd > 0) for c in sorted(calls, key=lambda c: c.id)] == [
        ("template", True), ("draft", False), ("draft", True)]
    one = (1000 * 2 + 500 * 10) / 1_000_000  # Sonnet 5.5 prices
    assert drafting.draft_cost(session, second.id) == pytest.approx(2 * one)
    assert drafting.campaign_cost(session, campaign.id) == (pytest.approx(2 * one), 2)
    assert writer.calls[0]["model"] == "claude-sonnet-5-5"


def test_failed_call_creates_nothing(session, campaign):
    _, enrollment = add(session, campaign)
    writer = FakeWriter()
    writer.error = DraftError("Claude is busy (rate limit). Wait a minute and try again.")
    with pytest.raises(DraftError):
        drafting.generate_draft(session, enrollment, writer)
    assert session.exec(select(Message)).all() == [] and session.exec(select(AiCall)).all() == []


# ---- Panel & routes --------------------------------------------------------------------------

def test_panel_without_key_points_to_settings(client, session, campaign):
    _, enrollment = add(session, campaign)
    html = client.get(f"/enrollments/{enrollment.id}/panel").text
    assert 'id="email-section"' in html and 'href="/settings"' in html and "Draft email" not in html


def test_panel_with_key_offers_draft_button(client, session, campaign, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-000000000000000000000")
    _, enrollment = add(session, campaign)
    html = client.get(f"/enrollments/{enrollment.id}/panel").text
    assert "Draft email" in html and f'hx-post="/enrollments/{enrollment.id}/draft"' in html


def test_panel_for_contact_without_email(client, session, campaign, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-000000000000000000000")
    _, enrollment = add(session, campaign, email="")
    html = client.get(f"/enrollments/{enrollment.id}/panel").text
    assert "Add an email address" in html and "Draft email" not in html


def test_draft_route_shows_the_editor(client, session, campaign, writer):
    _, enrollment = add(session, campaign)
    r = client.post(f"/enrollments/{enrollment.id}/draft", data={"instruction": "mention Ghana"})
    assert r.status_code == 200
    assert 'value="Interview request 2"' in r.text and "Draft number 2." in r.text and "Open in Outlook" in r.text
    assert events(r)["toast"]["message"] == "Draft ready. Read it below."
    assert "mention Ghana" not in writer.calls[0]["user"]  # not in the campaign's email, which everyone gets
    assert "mention Ghana" in writer.calls[1]["user"]


def test_draft_route_error_is_a_toast(client, session, campaign, writer, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-000000000000000000000")
    _, enrollment = add(session, campaign)
    writer.error = DraftError("Your Anthropic account is out of credit. Add credit at console.anthropic.com.")
    r = client.post(f"/enrollments/{enrollment.id}/draft", data={"instruction": "mention <Ghana>"})
    assert r.status_code == 200 and events(r)["toast"]["kind"] == "error"
    assert 'value="mention &lt;Ghana&gt;"' in r.text  # kept (and escaped) for a retry
    assert "out of credit" in events(r)["toast"]["message"] and "Open in Outlook" not in r.text


def test_autosave_and_open_in_outlook(client, session, campaign, compose):
    _, enrollment = add(session, campaign)
    client.post(f"/enrollments/{enrollment.id}/draft")
    draft = session.exec(select(Message)).one()
    assert client.post(f"/messages/{draft.id}/save", data={"subject": " Edited ", "body": "My text"}).text.startswith("Saved")
    r = client.post(f"/messages/{draft.id}/outlook", data={"subject": "Final subject", "body": "Final\n\ntext"})
    assert compose.opened == [("ana@roastery.example", "Final subject", "Final\n\ntext")]
    session.refresh(draft)
    assert draft.status == "approved" and draft.subject == "Final subject"
    assert "Opened, waiting for it to be sent" in r.text and events(r)["toast"]["kind"] == "success"


def test_outlook_unavailable_keeps_edits_and_suggests_copy(client, session, campaign, compose):
    _, enrollment = add(session, campaign)
    client.post(f"/enrollments/{enrollment.id}/draft")
    draft = session.exec(select(Message)).one()
    compose.error = OutlookUnavailable("Couldn't open classic Outlook.")
    r = client.post(f"/messages/{draft.id}/outlook", data={"subject": "S2", "body": "B2"})
    session.refresh(draft)
    assert draft.status == "draft" and (draft.subject, draft.body) == ("S2", "B2")
    assert "Copy" in events(r)["toast"]["message"]


def test_copy_marks_used_and_discard_removes(client, session, campaign):
    _, enrollment = add(session, campaign)
    client.post(f"/enrollments/{enrollment.id}/draft")
    draft = session.exec(select(Message)).one()
    client.post(f"/messages/{draft.id}/copied", data={"subject": "S", "body": "B"})
    session.refresh(draft)
    assert draft.status == "approved" and draft.body == "B"
    r = client.post(f"/messages/{draft.id}/discard")
    session.refresh(draft)
    assert draft.archived_at is not None and "Open in Outlook" not in r.text
    assert client.post(f"/messages/{draft.id}/save", data={"body": "x"}).status_code == 404


def test_draft_for_removed_contact_is_404(client, session, campaign):
    _, enrollment = add(session, campaign)
    client.post(f"/enrollments/{enrollment.id}/remove")
    assert client.post(f"/enrollments/{enrollment.id}/draft").status_code == 404


# ---- Link with Outlook sync ---------------------------------------------------------------------

def test_sent_draft_becomes_the_sent_message_and_feeds_the_follow_up(client, session, campaign, writer):
    _, enrollment = add(session, campaign)
    client.post(f"/enrollments/{enrollment.id}/draft")
    draft = session.exec(select(Message)).one()
    client.post(f"/messages/{draft.id}/outlook", data={"subject": "Coffee interview", "body": "Dear Ana, my text."})
    send(session, "ana@roastery.example", "Coffee interview")
    messages = session.exec(select(Message)).all()
    assert len(messages) == 1 and messages[0].status == "sent" and messages[0].body == "Dear Ana, my text."
    session.refresh(enrollment)
    assert pipeline.role_stage(session, campaign.id, "contacted").id == enrollment.stage_id
    # After the follow-up rule fires, the panel offers a follow-up that quotes the first email.
    assert pipeline.apply_follow_up_rule(session, campaign, now=utcnow() + timedelta(days=8)) == 1
    html = client.get(f"/enrollments/{enrollment.id}/panel").text
    assert "Email history" in html and "Coffee interview" in html
    r = client.post(f"/enrollments/{enrollment.id}/draft")
    assert "follow-up number 1" in writer.calls[-1]["user"]
    assert 'value="Re: Coffee interview"' in r.text
    assert session.exec(select(AiCall).order_by(AiCall.id.desc())).first().purpose == "follow_up"
    assert "Follow-up draft" in r.text


def test_unrelated_sent_email_leaves_an_unused_draft_alone(client, session, campaign):
    _, enrollment = add(session, campaign)
    client.post(f"/enrollments/{enrollment.id}/draft")
    send(session, "ana@roastery.example", "Something else entirely")
    statuses = sorted(m.status for m in session.exec(select(Message)))
    assert statuses == ["draft", "sent"]


def test_unused_draft_with_same_subject_counts_as_sent(client, session, campaign):
    _, enrollment = add(session, campaign)
    client.post(f"/enrollments/{enrollment.id}/draft")  # subject "Interview request 1", never opened/copied
    send(session, "ana@roastery.example", "interview request 1 ")
    assert [m.status for m in session.exec(select(Message))] == ["sent"]


def test_resyncing_the_same_email_does_not_duplicate(client, session, campaign):
    _, enrollment = add(session, campaign)
    client.post(f"/enrollments/{enrollment.id}/draft")
    draft = session.exec(select(Message)).one()
    client.post(f"/messages/{draft.id}/copied")
    send(session, "ana@roastery.example", "Interview request 1", key="same")
    send(session, "ana@roastery.example", "Interview request 1", key="same")
    assert len(session.exec(select(Message)).all()) == 1


# ---- Settings ---------------------------------------------------------------------------------

def test_api_key_is_validated_saved_to_env_and_masked(client, tmp_path):
    env = tmp_path / ".env"
    env.write_text("OTHER=1\nANTHROPIC_API_KEY=sk-ant-old-000000000000000000000\n", encoding="utf-8")
    r = client.post("/settings/api-key", data={"api_key": "not a key"}, follow_redirects=False)
    assert r.status_code == 303 and "OTHER=1\nANTHROPIC_API_KEY=sk-ant-old" in env.read_text(encoding="utf-8")
    key = "sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ-1234"
    client.post("/settings/api-key", data={"api_key": f"  {key}  "})
    assert env.read_text(encoding="utf-8") == f"OTHER=1\nANTHROPIC_API_KEY={key}\n"
    html = client.get("/settings").text
    assert "sk-ant-…1234" in html and key not in html


def test_profile_on_settings_page_and_costs_kept_out_of_sight(client, session, campaign):
    client.post("/settings/profile", data={"sender_name": "Alex Martin"})
    _, enrollment = add(session, campaign)
    client.post(f"/enrollments/{enrollment.id}/draft")
    html = client.get("/settings").text
    assert 'value="Alex Martin"' in html and "$" not in html.split("<main")[1]
    assert drafting.total_cost(session)[0] > 0  # still recorded
    assert drafting.load_profile()["sender_name"] == "Alex Martin"


def test_campaign_settings_show_no_costs(client, session, campaign):
    _, enrollment = add(session, campaign)
    client.post(f"/enrollments/{enrollment.id}/draft")
    assert "$" not in client.get(f"/campaigns/{campaign.id}/settings").text.split("<main")[1]


def test_sidebar_links_to_settings(client):
    assert 'href="/settings"' in client.get("/campaigns").text


# ---- Outlook compose helpers -----------------------------------------------------------------------

def test_text_to_html_escapes_and_keeps_paragraphs():
    assert text_to_html("Dear Ana,\n\nLine one\nline two <b>\n\n\nBest") == \
        "<p>Dear Ana,</p><p>Line one<br>line two &lt;b&gt;</p><p>Best</p>"


def test_body_goes_above_the_signature():
    existing = '<html><body lang="FR-FR"><div class="sig">Sam<br>University</div></body></html>'
    out = insert_above_signature(existing, "<p>Hi</p>")
    assert out.index("<p>Hi</p>") < out.index('class="sig"') and out.startswith('<html><body lang="FR-FR"><p>Hi</p>')
    assert insert_above_signature("", "<p>Hi</p>") == "<p>Hi</p>"


def test_open_in_new_outlook_via_mail_link(client, session, campaign, compose, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-000000000000000000000")
    _, enrollment = add(session, campaign)
    r = client.post(f"/enrollments/{enrollment.id}/draft")
    draft = session.exec(select(Message)).one()
    # Main button opens the default mail app (new Outlook) from the browser; classic Outlook is the fallback link.
    assert 'data-mail-app data-to="ana@roastery.example"' in r.text
    assert f'data-used-url="/messages/{draft.id}/opened"' in r.text
    assert f'hx-post="/messages/{draft.id}/outlook"' in r.text and "Use classic Outlook instead" in r.text
    r = client.post(f"/messages/{draft.id}/opened", data={"subject": "Final", "body": "Final text"})
    session.refresh(draft)
    assert draft.status == "approved" and (draft.subject, draft.body) == ("Final", "Final text")
    assert compose.opened == []  # classic Outlook not involved
    assert "Opened, waiting for it to be sent" in r.text and events(r)["toast"]["kind"] == "success"


@pytest.mark.parametrize("role", ["replied", "won", "lost"])
def test_after_a_reply_coldout_points_to_outlook_instead_of_drafting(client, session, campaign, writer, monkeypatch, role):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-000000000000000000000")
    _, enrollment = add(session, campaign)
    pipeline.move_enrollments(session, [enrollment], pipeline.role_stage(session, campaign.id, role).id)
    session.commit()
    html = client.get(f"/enrollments/{enrollment.id}/panel").text
    assert "Answer from their email in Outlook" in html and 'href="mailto:ana@roastery.example"' in html
    assert "Draft email" not in html and "Draft follow-up" not in html
    r = client.post(f"/enrollments/{enrollment.id}/draft")  # e.g. from a panel left open since before
    assert events(r)["toast"]["kind"] == "error" and writer.calls == []
    assert session.exec(select(Message)).all() == []


def test_existing_draft_stays_usable_after_a_reply_but_cannot_be_rewritten(client, session, campaign, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-000000000000000000000")
    _, enrollment = add(session, campaign)
    client.post(f"/enrollments/{enrollment.id}/draft")
    pipeline.move_enrollments(session, [enrollment], pipeline.role_stage(session, campaign.id, "replied").id)
    session.commit()
    html = client.get(f"/enrollments/{enrollment.id}/panel").text
    assert "Open in Outlook" in html and "Discard" in html and "Rewrite with Claude" not in html


def test_a_new_campaign_never_answers_a_conversation_from_another_one(client, session, campaign, writer):
    """The same contact replied in an older campaign. In the new one they get the new first email."""
    from app.services import campaigns as camp_svc
    contact, old = add(session, campaign)
    csvc.move_stage(session, old, csvc.stage_for_role(session, campaign.id, "replied").id)
    session.add(Message(enrollment_id=old.id, direction="in", status="sent", subject="Re: Coffee",
                        body="OLD CONVERSATION", sent_at=utcnow()))
    session.commit()
    new_campaign = camp_svc.create_campaign(session, {"name": "New one", "the_ask": "An interview"})
    new, _ = csvc.enroll(session, new_campaign.id, contact)
    session.commit()

    assert drafting.draft_mode(session, new) == "first"
    client.post(f"/enrollments/{new.id}/draft")
    assert "OLD CONVERSATION" not in str(writer.calls)
    assert "OLD CONVERSATION" not in client.get(f"/enrollments/{new.id}/panel").text


def test_discard_can_be_undone_one_or_all(client, session, campaign, writer):
    from app.services import draft_jobs
    drafts = []
    for name in ("Ana", "Bo"):
        _, e = add(session, campaign, name, f"{name.lower()}@coop.example")
        drafts.append(drafting.generate_draft(session, e, writer))

    def waiting():
        session.expire_all()
        return len(draft_jobs.drafts_to_review(session, campaign.id))

    undo = events(client.post(f"/messages/{drafts[0].id}/discard"))["toast"]["action"]["url"]
    assert waiting() == 1
    client.post(undo)
    assert waiting() == 2
    all_gone = events(client.post(f"/campaigns/{campaign.id}/discard-drafts"))["toast"]
    assert all_gone["message"] == "2 drafts discarded." and waiting() == 0
    drafting.generate_draft(session, session.get(Enrollment, drafts[0].enrollment_id), writer)  # a newer one wins
    assert events(client.post(all_gone["action"]["url"]))["toast"]["message"] == "1 draft restored." and waiting() == 2
    assert "Too late" in events(client.post(all_gone["action"]["url"]))["toast"]["message"]
