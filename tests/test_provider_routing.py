"""OpenAI endpoints, model selection and stream slots on the app's own registry."""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock

import httpx
import pytest

from fakes import FakeBackend
from qwen_proxy.client import QwenClient
from qwen_proxy.errors import AuthError
from qwen_proxy.providers import scope
from qwen_proxy.server import app
from qwen_proxy.settings import get_settings
from test_integration_chat import FakeQwen, frames, qwen_sse
from test_provider_api import API, BASE, CHAT, HERE, profile, provider_state, serve  # noqa: F401 (autouse)

TEXT = "/v1/completions"
QWEN = {"model": "qwen4-max", "messages": [{"role": "user", "content": "SECRET-PROMPT"}]}


def test_catalog_without_a_working_qwen():
    backend = FakeBackend()
    backend.fetch_models = AsyncMock(side_effect=AuthError("signed out"))
    with serve(backend) as http:
        assert profile(http.get(API))["models"]
        assert http.app.state.backend is None
        ids = {m["id"] for m in http.get("/v1/models").json()["data"]}
        assert "qwen4-max" in ids and not any(name.startswith("gemini/") for name in ids)
        backend.fetch_models.assert_awaited()


def test_a_custom_catalog_cannot_bring_back_retired_models():
    models = [{"id": name} for name in ("qwen4-max", "series/model", "gemini/auto", "Gemini/pro")]
    qwen = FakeQwen(json_routes={("GET", "/api/v2/models/"): {"success": True, "data": {"data": models}}})
    with serve(QwenClient(qwen)) as http:
        listed = http.get("/v1/models").json()["data"]
        dashboard = http.get("/ui/api/models").json()["models"]
        for names in ([m["id"] for m in listed], [m["id"] for m in dashboard], profile(http.get(API))["models"]):
            assert "series/model" in names and not any(name.lower().startswith("gemini/") for name in names)
        before = len(qwen.calls)
        rejected(http.post(CHAT, json={**QWEN, "model": "gemini/auto"}))
        assert len(qwen.calls) == before


def test_default_and_alias_use_qwen():
    backend = FakeBackend()
    with serve(backend) as http:
        assert http.get("/v1/models/qwen/qwen4-max").json()["id"] == "qwen/qwen4-max"
        for model in (None, "qwen4-max", "qwen/qwen4-max"):
            body = {**QWEN, "model": model} if model else {"messages": QWEN["messages"]}
            reply = http.post(CHAT, json=body)
            assert reply.status_code == 200 and reply.headers["X-Qwen-Model"] == "qwen4-max"
        assert http.post(TEXT, json={"provider": "qwen", "prompt": "text"}).status_code == 200
    assert [r.model for r in backend.requests] == ["qwen4-max"] * 4
    assert backend.closed


@pytest.fixture
def cold():
    backend = FakeBackend(models=["qwen4-max", "series/model", "gemini/auto"])
    backend.fetch_models = AsyncMock(wraps=backend.fetch_models)
    with serve(backend) as http:
        yield http
        backend.fetch_models.assert_not_awaited()
        assert not backend.requests and not backend.transport.calls
        assert http.app.state.backend is None


def rejected(reply):
    assert 400 <= reply.status_code < 500, reply.text
    assert "SECRET" not in reply.text and reply.json()["error"]["code"]


def test_removed_provider_never_looks_up_a_catalog(cold):
    for path in ("/v1/models", "/v1/models/qwen4-max"):
        rejected(cold.get(path, params={"provider": "gemini"}))
        rejected(cold.get(path, headers={"X-Provider": "gemini"}))
        rejected(cold.request("GET", path, json={"provider": "gemini"}))
        rejected(cold.request("GET", path, json={"model": "gemini/auto"}))
        rejected(cold.get(path, params={"model": "gemini/fast"}))
    for model in ("gemini/auto", "Gemini/pro", "qwen/gemini/fast"):
        rejected(cold.get("/v1/models/" + model))


@pytest.mark.parametrize("path", [CHAT, TEXT])
def test_removed_provider_never_reaches_qwen(cold, path):
    body = {"messages": QWEN["messages"]} if path == CHAT else {"prompt": "SECRET-PROMPT"}
    rejected(cold.post(path, json=body, params={"provider": "gemini"}))
    rejected(cold.post(path, json=body, params={"model": "gemini/auto"}))
    rejected(cold.post(path, json=body, headers={"X-Provider": "gemini"}))
    rejected(cold.post(path, json={**body, "provider": "gemini"}))
    for model in ("qwen4-max", "code/qwen", "series/model"):
        rejected(cold.post(path, json={**body, "provider": "gemini", "model": model}))
    for model in ("gemini/auto", "gemini/pro", "gemini/fast", "Gemini/thinking", "gemini/auto@SECRET",
                  "qwen/gemini/auto", "code/gemini/fast"):
        rejected(cold.post(path, json={**body, "model": model, "stream": True}))


@pytest.mark.parametrize("field", ["conversation_id", "parent_id"])
def test_removed_ids_fail_before_even_a_cold_slash_lookup(cold, field):
    rejected(cold.post(CHAT, json=QWEN, params={field: "Gemini-SECRET"}))
    for model in ("qwen4-max", "series/model", "qwen/series/model"):
        body = {"model": model, field: "gemini-SECRET"}
        rejected(cold.post(CHAT, json={**QWEN, **body}))
        rejected(cold.post(TEXT, json={**body, "prompt": "hi"}))


def test_malformed_routing_fields_do_not_send(cold):
    for headers, fields in [({"X-Agent-Id": "one"}, {"agent_id": "two"}), ({}, {"project_id": False}),
                            ({"X-Provider": "other"}, {"provider": "qwen"}), ({}, {"model": []}),
                            ({}, {"idempotency_key": "SECRET"})]:
        rejected(cold.post(CHAT, json={**QWEN, **fields}, headers=headers))


def test_media_and_embeddings_reject_obsolete_models(cold):
    for path in ("images/generations", "videos/generations", "audio/speech", "embeddings"):
        reply = cold.post("/v1/" + path, json={"model": "gemini/fast", "prompt": "x", "input": "x"})
        assert reply.status_code == 400


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("path", [CHAT, TEXT])
def test_both_endpoints_return_usage_and_ids(stream, path):
    with serve(QwenClient(FakeQwen(qwen_sse("received")))) as http:
        body = QWEN if path == CHAT else {"model": "qwen/qwen4-max", "prompt": ["SECRET-PROMPT"]}
        reply = http.post(path, json={**body, "stream": stream}, headers={"Authorization": "Bearer sk-SECRET"})
        assert reply.status_code == 200 and "SECRET" not in reply.text
        assert reply.headers["X-Qwen-Model"] == "qwen4-max"
        if stream:
            events = frames(reply.text)
            assert events[-1] == "[DONE]" and events.count("[DONE]") == 1
            result = events[-2]
            [usage] = [frame["usage"] for frame in events[:-1] if "usage" in frame]
            assert result["choices"][0]["finish_reason"] == "stop"
            choices = [frame["choices"][0] for frame in events[:-1] if frame["choices"]]
            assert "".join(c["delta"].get("content", "") if path == CHAT else c["text"] for c in choices) == "received"
        else:
            result = reply.json()
            usage = result["usage"]
            choice = result["choices"][0]
            assert (choice["message"]["content"] if path == CHAT else choice["text"]) == "received"
        assert usage == {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}
        assert (result["conversation_id"], result["parent_id"]) == ("chat-0001", "resp-1")


def test_qwen_claim_and_shared_tool_validation():
    backend = FakeBackend()
    with serve(backend) as http:
        headers = {"Idempotency-Key": "first", "X-Agent-Id": "SECRET"}
        assert http.post(CHAT, json={**QWEN, "tools": [{}]}, headers=headers).status_code == 400
        assert http.post(CHAT, json=QWEN, headers=headers).status_code == 200
        assert http.post(TEXT, json={"prompt": "next"}, headers=headers).status_code == 409
        assert len(backend.requests) == 1


def test_request_timings_usage_and_errors_only(caplog):
    caplog.set_level(logging.INFO, logger="qwen_proxy.server")
    with serve(QwenClient(FakeQwen(qwen_sse("answer")))) as http:
        headers = {"Idempotency-Key": "SECRET-KEY", "X-Agent-Id": "SECRET-AGENT"}
        assert http.post(CHAT, json=QWEN, headers=headers).status_code == 200
        assert http.post(CHAT, json=QWEN, headers=headers).status_code == 409
        row = profile(http.get(API))
        assert row["usage"] == {"kind": "measured", "tokens": 7}
        assert row["timing"]["failed"] == 1 and row["timing"]["requests"] == 2
        assert row["errors"][0]["code"] == "idempotency_conflict"
        requests = http.get("/ui/api/requests")
        logs = http.get("/ui/api/logs")
        assert "SECRET" not in requests.text + logs.text
        assert {r["provider"] for r in requests.json()["requests"] if r["timing"]} == {"qwen"}
        assert any(line.get("provider") == "qwen" for line in logs.json()["lines"])


def test_legacy_slash_models_alias_and_project_grammar():
    backend = FakeBackend(models=["series/model"])
    with serve(backend) as http:
        listed = {m["id"] for m in http.get("/v1/models?provider=qwen").json()["data"]}
        assert "series/model" in listed
        for name in ("series/model", "qwen/series/model"):
            assert http.get("/v1/models/" + name).json()["id"] == name
            assert http.post(CHAT, json={**QWEN, "model": name}).status_code == 200
        registry = http.app.state.providers
        assert registry.split("qwen4-max@a/b", None) == ("qwen", "qwen4-max@a/b")
        assert registry.split("qwen/code/qwen4-max", None) == ("qwen", "code/qwen4-max")


async def test_slot_and_qwen_scope_last_through_final_stream_write():
    backend = FakeBackend()
    server = app.create_app(lambda: backend)
    stalled, release = asyncio.Event(), asyncio.Event()
    observed = []

    async def delayed(scope_, receive, send):
        async def blocked(message):
            if message.get("body", b"").startswith(b"data: [DONE]"):
                observed.append(scope.scoped())
                stalled.set()
                await release.wait()
            await send(message)
        await server(scope_, receive, blocked)

    async with server.router.lifespan_context(server):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=delayed, client=HERE), base_url=BASE) as http:
            token = (await http.get("/ui/api/session")).json()["token"]
            headers = {"X-QP-Token": token, "Sec-Fetch-Site": "same-origin"}
            profile(await http.post(API, headers=headers, json={"qwen_concurrency": 1}))
            task = asyncio.create_task(http.post(CHAT, json={**QWEN, "agent_id": "a", "stream": True}))
            try:
                await asyncio.wait_for(stalled.wait(), 60)
                assert observed == [True]
                assert profile(await http.get(API))["concurrency"] == {"active": 1, "limit": 1}
                assert (await http.post(CHAT, json=QWEN)).status_code == 429
                assert (await http.post(TEXT, json={"prompt": "hi"})).status_code == 429
                assert len(backend.requests) == 1
            finally:
                release.set()
                assert (await task).status_code == 200
            assert profile(await http.get(API))["concurrency"]["active"] == 0
            assert (await http.post(TEXT, json={"prompt": "hi"})).status_code == 200
            assert not scope.scoped()


def test_code_cache_hits_are_not_extra_prompt_tokens():
    from qwen_proxy.server.eventlog import RequestSummary

    row = RequestSummary("id", "now", CHAT, tokens={"prompt": 30, "completion": 4, "cached": 10}, provider="qwen")
    assert row.as_dict()["usage"] == {"kind": "measured", "tokens": 34}


@pytest.mark.parametrize("selection", ["query", "header", "body", "model", "query_model"])
def test_no_removed_choice_can_spend_a_qwen_card(cold, monkeypatch, selection):
    get_settings().allow_api_reset = True
    reset = AsyncMock(return_value={})
    monkeypatch.setattr(type(app.DEFAULT_WEB), "login_token", AsyncMock(return_value=None))
    monkeypatch.setattr(type(app.DEFAULT_WEB.usage), "use_reset_card", reset)
    fields = {"body": {"provider": "gemini"}, "model": {"model": "gemini/auto"}}.get(selection, {})
    headers = {"X-Provider": "gemini"} if selection == "header" else {}
    params = {"query": {"provider": "gemini"}, "query_model": {"model": "gemini/fast"}}.get(selection, {})
    reply = cold.post("/v1/usage/reset", json={**fields, "confirm": True, "grant_id": "SECRET"},
                      headers=headers, params=params)
    reset.assert_not_awaited()
    assert reply.status_code == 400 and "SECRET" not in reply.text
    for path in ("usage", "audio/voices"):
        reply = cold.request("GET", "/v1/" + path, json=fields, headers=headers, params=params)
        assert reply.status_code == 400 and reply.json()["error"]["code"] == "invalid_request"


@pytest.mark.parametrize("model,provider", [("series/model", None), ("series/model", "qwen"), ("qwen/series/model", None)])
def test_cold_slash_model_requires_catalog_match(model, provider):
    backend = FakeBackend(models=["series/model"])
    backend.fetch_models = AsyncMock(wraps=backend.fetch_models)
    with serve(backend) as http:
        headers = {"X-Provider": provider} if provider else {}
        reply = http.post(CHAT, json={**QWEN, "model": model}, headers=headers)
        assert reply.status_code == 200 and reply.json()["model"] == "series/model"
        backend.fetch_models.assert_awaited_once()
        for unknown in ("other/model", "qwen/not-a-model"):
            assert http.post(CHAT, json={**QWEN, "model": unknown}).status_code == 404
        assert [r.model for r in backend.requests] == ["series/model"]
