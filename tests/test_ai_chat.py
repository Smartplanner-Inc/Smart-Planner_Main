"""Terra chat: not-configured state, persistence, refusals, timeouts and SSE streaming."""

import json

import httpx2 as httpx
import openai
import pytest

import ai
import fake_openai
from conftest import Client, query
from services import openai_client


def _reply(message="Block 2 hours Thursday for the essay.", task_id=None):
    return ai.TerraReply(
        message=message,
        suggested_actions=["Break the essay into steps"],
        proposed_task=None,
        proposed_schedule=[ai.ScheduleBlock(task_id=task_id, title="Essay", date="2030-01-03",
                                            start_time="16:00", end_time="18:00")],
    )


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    def install(fake):
        monkeypatch.setattr(openai_client, "get_client", lambda: fake)
        return fake
    return install


def parse_sse(body):
    events = []
    for chunk in body.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in chunk.splitlines() if ": " in line)
        events.append((lines["event"], json.loads(lines["data"])))
    return events


def test_not_configured_state(client):
    status = client.get("/api/ai/status").get_json()
    assert status["configured"] is False and "OPENAI_API_KEY" in status["message"]
    r = client.post("/api/ai/chat", json={"query": "Plan my week"})
    assert r.status_code == 503
    assert r.get_json()["code"] == "AI_NOT_CONFIGURED" and r.get_json()["ai_configured"] is False
    assert client.post("/api/ai/chat/stream", json={"query": "Plan my week"}).status_code == 503
    assert client.get("/api/intelligence/status").get_json()["ai_configured"] is False


def test_chat_persists_history_across_devices(client, flask_app, configured):
    task_id = client.post("/planner/add", json={"title": "Essay", "estimated_minutes": 120}).get_json()["task"]["id"]
    fake = configured(fake_openai.FakeClient(parse_result=fake_openai.completion(parsed=_reply(task_id=task_id))))

    r = client.post("/api/ai/chat", json={"query": "When should I write my essay?"})
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["proposed_schedule"][0]["task_id"] == task_id
    thread_id = body["thread_id"]

    call = fake.calls[0]
    assert call["response_format"] is ai.TerraReply
    assert "CURRENT DATE ANCHOR" in call["messages"][0]["content"]
    assert "USER_CONTEXT" in call["messages"][1]["content"] and "Essay" in call["messages"][1]["content"]

    # Second turn includes prior history.
    client.post("/api/ai/chat", json={"query": "And the reading?", "thread_id": thread_id})
    roles = [m["role"] for m in fake.calls[1]["messages"]]
    assert roles == ["system", "system", "user", "assistant", "user"]

    # A "different device" (fresh session, same user) sees the same conversation.
    other = Client(flask_app, client.user_id)
    threads = other.get("/api/ai/threads").get_json()["threads"]
    assert threads[0]["id"] == thread_id and threads[0]["message_count"] == 4
    msgs = other.get(f"/api/ai/threads/{thread_id}/messages").get_json()["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "user", "assistant"]
    assert msgs[1]["payload"]["proposed_schedule"][0]["title"] == "Essay"

    usage = query(flask_app, "SELECT endpoint, status, total_tokens, latency_ms FROM ai_request_metrics WHERE user_id = ?",
                  (client.user_id,))
    assert usage[0]["endpoint"] == "chat" and usage[0]["status"] == "ok" and usage[0]["total_tokens"] == 200


def test_threads_are_private(client_factory, configured):
    configured(fake_openai.FakeClient(parse_result=fake_openai.completion(parsed=_reply())))
    alice, bob = client_factory(), client_factory()
    thread_id = alice.post("/api/ai/chat", json={"query": "Plan my day"}).get_json()["thread_id"]
    assert bob.get(f"/api/ai/threads/{thread_id}/messages").status_code == 404
    assert bob.post("/api/ai/chat", json={"query": "hi", "thread_id": thread_id}).status_code == 404
    assert bob.post(f"/api/ai/threads/{thread_id}/delete").status_code == 404


def test_foreign_task_ids_are_stripped_from_schedule(client_factory, configured):
    alice, bob = client_factory(), client_factory()
    alice_task = alice.post("/planner/add", json={"title": "Secret"}).get_json()["task"]["id"]
    configured(fake_openai.FakeClient(parse_result=fake_openai.completion(parsed=_reply(task_id=alice_task))))
    body = bob.post("/api/ai/chat", json={"query": "Schedule it"}).get_json()
    assert body["proposed_schedule"] == []


def test_refusal_is_returned_and_persisted(client, configured):
    configured(fake_openai.FakeClient(parse_result=fake_openai.completion(refusal="I can't help with that.")))
    body = client.post("/api/ai/chat", json={"query": "Plan a heist"}).get_json()
    assert body["refused"] is True and body["message"] == "I can't help with that."
    msgs = client.get(f"/api/ai/threads/{body['thread_id']}/messages").get_json()["messages"]
    assert msgs[-1]["status"] == "refused"


def test_timeout_maps_to_friendly_error(client, configured):
    timeout = openai.APITimeoutError(request=httpx.Request("POST", "https://api.openai.com/v1/chat/completions"))
    configured(fake_openai.FakeClient(parse_error=timeout))
    r = client.post("/api/ai/chat", json={"query": "Plan my week"})
    assert r.status_code == 504
    assert r.get_json()["code"] == "AI_TIMEOUT" and r.get_json()["retryable"] is True
    msgs = client.get(f"/api/ai/threads/{r.get_json()['thread_id']}/messages").get_json()["messages"]
    assert msgs[-1]["status"] == "error"


def test_sse_stream_skips_empty_deltas_and_persists(client, configured):
    final = fake_openai.completion(parsed=_reply("Study Thursday 4-6pm."))
    events = [
        fake_openai.delta("", None),                                     # empty keep-alive
        fake_openai.delta('{"message":"Stu', {"message": "Stu"}),
        fake_openai.delta("", {"message": "Stu"}),                       # empty again
        fake_openai.delta("dy Thu", {"message": "Study Thu"}),
        fake_openai.delta('rsday 4-6pm."', {"message": "Study Thursday 4-6pm."}),
        fake_openai.delta(',"suggested_actions":[]', {"message": "Study Thursday 4-6pm.", "suggested_actions": []}),
    ]
    configured(fake_openai.FakeClient(stream_events=events, stream_final=final))
    r = client.post("/api/ai/chat/stream", json={"query": "When do I study?"})
    assert r.status_code == 200 and r.mimetype == "text/event-stream"
    sse = parse_sse(r.get_data(as_text=True))
    kinds = [k for k, _ in sse]
    assert kinds[0] == "meta" and kinds[-1] == "final"
    deltas = [d["text"] for k, d in sse if k == "delta"]
    assert all(deltas) and "".join(deltas) == "Study Thursday 4-6pm."
    final_payload = sse[-1][1]
    assert final_payload["proposed_schedule"][0]["start_time"] == "16:00"
    msgs = client.get(f"/api/ai/threads/{final_payload['thread_id']}/messages").get_json()["messages"]
    assert msgs[-1]["content"] == "Study Thursday 4-6pm." and msgs[-1]["status"] == "complete"


def test_sse_stream_refusal_and_midstream_error(client, configured):
    configured(fake_openai.FakeClient(
        stream_events=[fake_openai.refusal_delta("I can't "), fake_openai.refusal_delta("help.")],
        stream_final=fake_openai.completion(refusal="I can't help."),
    ))
    sse = parse_sse(client.post("/api/ai/chat/stream", json={"query": "x y z"}).get_data(as_text=True))
    assert [k for k, _ in sse] == ["meta", "refusal", "refusal", "final"]
    assert sse[-1][1]["refused"] is True

    boom = openai.APIConnectionError(request=httpx.Request("POST", "https://api.openai.com"))
    configured(fake_openai.FakeClient(
        stream_events=[fake_openai.delta('{"message":"Half', {"message": "Half"}), boom],
        stream_final=None,
    ))
    sse = parse_sse(client.post("/api/ai/chat/stream", json={"query": "plan"}).get_data(as_text=True))
    assert sse[-1][0] == "error" and sse[-1][1]["code"] == "AI_UNREACHABLE"
    assert sse[-1][1]["partial_text"] == "Half"
    msgs = client.get(f"/api/ai/threads/{sse[0][1]['thread_id']}/messages").get_json()["messages"]
    assert msgs[-1]["status"] == "partial" and msgs[-1]["content"] == "Half"


def test_import_local_history(client):
    r = client.post("/api/ai/threads/import", json={"messages": [
        {"sender": "user", "text": "Old question"},
        {"sender": "terra", "data": {"message": "Old answer", "suggested_actions": []}},
        {"sender": "bogus"},
    ]})
    assert r.status_code == 200 and r.get_json()["imported"] == 2


def test_terra_reply_schema_is_strict():
    from openai.lib._parsing._completions import type_to_response_format_param
    schema = type_to_response_format_param(ai.TerraReply)["json_schema"]
    assert schema["strict"] is True
    assert schema["schema"]["additionalProperties"] is False
    assert set(schema["schema"]["required"]) == set(schema["schema"]["properties"])
