"""The real Anthropic SDK against a fake network: checks the exact request we send and that we parse
the answer correctly — without an API key or any cost."""
import json

import anthropic
import httpx
import pytest

from app.services import drafting
from app.services.drafting import ClaudeWriter, DraftError


def fake_client(reply: dict, status: int = 200, captured: list | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if captured is not None:
            captured.append(request)
        return httpx.Response(status, json=reply)
    return anthropic.Anthropic(api_key="sk-ant-test-0000000000000000000000",
                               http_client=httpx.Client(transport=httpx.MockTransport(handler)), max_retries=0)


def claude_reply(text: str, stop_reason: str = "end_turn", model: str = "claude-sonnet-5-5") -> dict:
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": model,
            "content": [{"type": "text", "text": text}], "stop_reason": stop_reason, "stop_sequence": None,
            "usage": {"input_tokens": 1200, "output_tokens": 900}}


GOOD = json.dumps({"subject": "Interview about green coffee sourcing",
                   "body": "Dear Ana,\n\nI am a researcher...\n\nBest regards,\nSam"})


def test_request_shape_for_sonnet():
    captured = []
    writer = ClaudeWriter(fake_client(claude_reply(GOOD), captured=captured))
    result = writer.write("claude-sonnet-5-5", "SYSTEM", "USER")
    request = captured[0]
    body = json.loads(request.content)
    assert request.url.path == "/v1/messages"
    assert body["model"] == "claude-sonnet-5-5" and body["max_tokens"] == drafting.MAX_TOKENS
    assert body["system"] == "SYSTEM" and body["messages"] == [{"role": "user", "content": "USER"}]
    assert body["output_config"]["effort"] == "medium"
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert set(body["output_config"]["format"]["schema"]["required"]) == {"subject", "body"}
    assert body["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in request.headers["anthropic-beta"]
    assert "thinking" not in body and "temperature" not in body  # Sonnet 5.5 rejects non-default sampling
    assert result.subject == "Interview about green coffee sourcing" and result.body.startswith("Dear Ana")
    assert (result.input_tokens, result.output_tokens) == (1200, 900)
    assert result.cost_usd == pytest.approx((1200 * 2 + 900 * 10) / 1_000_000)


def test_haiku_gets_no_fallback_parameter():
    captured = []
    ClaudeWriter(fake_client(claude_reply(GOOD, model="claude-haiku-5-5"), captured=captured)).write(
        "claude-haiku-5-5", "S", "U")
    body = json.loads(captured[0].content)
    assert "fallbacks" not in body and "server-side-fallback" not in captured[0].headers.get("anthropic-beta", "")


def test_refusal_is_reported_clearly():
    writer = ClaudeWriter(fake_client(claude_reply("", stop_reason="refusal")))
    with pytest.raises(DraftError, match="declined"):
        writer.write("claude-sonnet-5-5", "S", "U")


def test_cut_off_answer_is_reported():
    writer = ClaudeWriter(fake_client(claude_reply('{"subject": "Hi', stop_reason="max_tokens")))
    with pytest.raises(DraftError, match="cut off"):
        writer.write("claude-sonnet-5-5", "S", "U")


@pytest.mark.parametrize("status,error_type,message,expected", [
    (401, "authentication_error", "invalid x-api-key", "rejected"),
    (429, "rate_limit_error", "slow down", "busy"),
    (400, "invalid_request_error", "Your credit balance is too low", "out of credit"),
    (529, "overloaded_error", "Overloaded", "had a problem"),
])
def test_api_errors_become_friendly_messages(status, error_type, message, expected):
    reply = {"type": "error", "error": {"type": error_type, "message": message}}
    with pytest.raises(DraftError, match=expected):
        ClaudeWriter(fake_client(reply, status=status)).write("claude-sonnet-5-5", "S", "U")


def test_missing_api_key_message(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(DraftError, match="API key in Settings"):
        ClaudeWriter().write("claude-sonnet-5-5", "S", "U")


def test_malformed_json_is_reported():
    with pytest.raises(DraftError, match="expected format"):
        ClaudeWriter(fake_client(claude_reply("Sure! Here is your email: Dear Ana..."))).write("claude-sonnet-5-5", "S", "U")


def test_schema_sent_is_strict():
    captured = []
    ClaudeWriter(fake_client(claude_reply(GOOD), captured=captured)).write("claude-sonnet-5-5", "S", "U")
    schema = json.loads(captured[0].content)["output_config"]["format"]["schema"]
    assert schema["additionalProperties"] is False and set(schema["properties"]) == {"subject", "body"}


def test_campaign_brief_is_sent_as_a_cached_system_block(session, campaign):
    from tests.test_drafting import add
    captured = []
    _, enrollment = add(session, campaign)
    system, user = drafting.campaign_system(campaign), "Write"
    ClaudeWriter(fake_client(claude_reply(GOOD), captured=captured)).write("claude-sonnet-5-5", system, user)
    sent = json.loads(captured[0].content)["system"]
    assert [b["type"] for b in sent] == ["text", "text"]
    assert "cache_control" not in sent[0] and sent[1]["cache_control"] == {"type": "ephemeral"}
    assert sent[1]["text"].startswith("Campaign brief:")


def test_cache_usage_is_read_from_the_response():
    reply = claude_reply(GOOD)
    reply["usage"].update({"input_tokens": 200, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 900})
    result = ClaudeWriter(fake_client(reply)).write("claude-sonnet-5-5", "S", "U")
    assert (result.input_tokens, result.cache_read_tokens, result.cache_write_tokens) == (200, 900, 0)
    assert result.cost_usd == pytest.approx((200 * 2 + 900 * 0.1 * 2 + 900 * 10) / 1_000_000)


def test_fill_asks_only_for_the_marked_parts():
    captured = []
    answer = json.dumps({"parts": [{"number": 1, "text": " Your work fits. "}]})
    result = ClaudeWriter(fake_client(claude_reply(answer), captured=captured)).fill("claude-sonnet-5-5", "S", "U")
    config = json.loads(captured[0].content)["output_config"]
    assert config["effort"] == "low" and set(config["format"]["schema"]["properties"]) == {"parts"}
    assert result.parts == {1: "Your work fits."} and (result.input_tokens, result.output_tokens) == (1200, 900)
    with pytest.raises(DraftError, match="expected format"):
        ClaudeWriter(fake_client(claude_reply('{"parts": [{}]}'))).fill("claude-sonnet-5-5", "S", "U")
