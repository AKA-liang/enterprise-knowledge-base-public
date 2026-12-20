import json

import httpx
import pytest
from model_metering import MeteredTransport, run_metered_chat, safe_usage

pytestmark = pytest.mark.acceptance("BOOT02", "EXT01")


def test_meter_keeps_only_reported_numeric_usage_and_never_records_content_or_credentials(tmp_path):
    path = tmp_path / "usage.jsonl"
    response = {
        "choices": [{"message": {"content": "private answer"}}],
        "usage": {
            "total_tokens": 14,
            "prompt_tokens": 10,
            "completion_tokens": 4,
            "question": "private question",
            "api_key": "private secret",
        },
    }
    transport = MeteredTransport(
        path, delegate=httpx.MockTransport(lambda _: httpx.Response(200, json=response))
    )
    try:
        with httpx.Client(transport=transport) as client:
            actual = client.post(
                "https://model.invalid/chat/completions",
                json={"question": "private question"},
                headers={"Authorization": "Bearer private secret"},
            )
            assert actual.json() == response
    finally:
        transport.finish()
    event = json.loads(path.read_text())
    assert event["usage"] == {"total_tokens": 14, "prompt_tokens": 10, "completion_tokens": 4}
    assert event["elapsed_ms"] >= 0
    assert event["estimated_cost"] is None and event["provider_ttft_ms"] is None
    assert "private" not in path.read_text() and "Bearer" not in path.read_text()


@pytest.mark.parametrize(
    "usage", [None, {}, {"total_tokens": -1}, {"total_tokens": "12"}, {"total_tokens": True}]
)
def test_missing_or_invalid_usage_is_unknown_instead_of_zero(usage):
    assert safe_usage(httpx.Response(200, json={"usage": usage})) is None


def test_sse_gateway_usage_is_read_without_retaining_answer_fragments():
    response = httpx.Response(
        200,
        text=(
            'data: {"choices":[{"delta":{"content":"private"}}]}\n\n'
            'data: {"usage":{"total_tokens":17}}\n\ndata: [DONE]\n\n'
        ),
        headers={"content-type": "text/event-stream"},
    )
    assert safe_usage(response) == {"total_tokens": 17}


def test_meter_write_failure_does_not_change_confirmed_model_result(tmp_path, monkeypatch):
    path = tmp_path / "usage.jsonl"
    transport = MeteredTransport(
        path, delegate=httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": True}))
    )
    original_open = type(path).open

    def controlled_open(target, *args, **kwargs):
        if target == path:
            raise OSError("controlled full disk")
        return original_open(target, *args, **kwargs)

    monkeypatch.setattr(type(path), "open", controlled_open)
    try:
        with httpx.Client(transport=transport) as client:
            assert client.get("https://model.invalid/").json() == {"ok": True}
        assert transport.write_failed
    finally:
        transport.finish()


def test_metered_worker_commits_answer_through_existing_adapter_contract(runtime, tmp_path):
    from knowledge_fixtures import ask, upload
    from pydantic import SecretStr

    r = runtime
    owner = {"id": r.admin_id}
    document = upload(r, owner, b"Project code is P027.")
    r.settings.chat_base_url = "https://model.invalid/v1"
    r.settings.chat_model = "fixture-model"
    r.settings.chat_api_key = SecretStr("fixture-only-key")
    created = ask(r, owner, document["document_id"], "What is the project code?", scope="documents")
    assert created.status_code == 202

    def completion(request):
        payload = json.loads(request.content)
        evidence = json.loads(payload["messages"][1]["content"])["evidence"][0]
        answer = {
            "outcome": "completed",
            "segments": [
                {"kind": "excerpt", "text": evidence["text"], "source_refs": [evidence["ref"]]}
            ],
        }
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(answer)}}],
                "usage": {"total_tokens": 18},
            },
        )

    assert run_metered_chat(
        r.factory, r.settings, tmp_path / "usage.jsonl", delegate=httpx.MockTransport(completion)
    )
    value = r.request("GET", f"/api/v1/knowledge/chat-runs/{created.json()['run_id']}").json()
    assert value["status"] == "completed" and "P027" in value["segments"][0]["text"]
