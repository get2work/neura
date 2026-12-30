"""Opt-in local inference through create_app, with a loopback OpenAI server and no Qwen login."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from aiohttp import web

from fakes import FakeBackend
from qwen_proxy.errors import KeyRevoked
from qwen_proxy.local import adapter, hardware, telemetry
from qwen_proxy.local.config import Config
from qwen_proxy.local.transport import LOCAL_HEADER
from qwen_proxy.server import app, eventlog
from qwen_proxy.settings import config_dir, get_settings
from test_integration_chat import frames, project_routes
from test_local_transport import server  # noqa: F401 (loopback fixture)
from test_provider_api import API, BASE, CHAT, HERE, profile, provider_state  # noqa: F401 (autouse)

LOCAL = "/ui/api/local"
MODELS = "/v1/models"
TEXT = "/v1/completions"
MODEL = "local/tiny"
NATIVE = "acme/Tiny:Q4"
MESSAGE = {"role": "user", "content": "SECRET prompt"}
TURN = {"model": MODEL, "messages": [MESSAGE]}
USAGE = {"prompt_tokens": 31, "completion_tokens": 2, "total_tokens": 33}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(hardware, "detect", lambda: {})
    monkeypatch.setattr(telemetry, "sample", lambda: {})


def upstream(stream):
    answer = {"role": "assistant", "content": "yes"}
    if not stream:
        choice = {"index": 0, "message": answer, "finish_reason": "stop"}
        return web.json_response({"model": NATIVE, "choices": [choice], "usage": USAGE})
    events = [{"choices": [{"index": 0, "delta": answer, "finish_reason": None}]},
              {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
              {"choices": [], "usage": USAGE}]
    text = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"
    return web.Response(text=text, content_type="text/event-stream")


@asynccontextmanager
async def proxy(backend=None, *, wrap=None):
    factory = Mock(return_value=backend, side_effect=AssertionError("unexpected Qwen lookup") if backend is None else None)
    application = app.create_app(factory)
    transport = httpx.ASGITransport(app=wrap(application) if wrap else application, client=HERE)
    async with application.router.lifespan_context(application):
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as http:
            token = (await http.get("/ui/api/session")).json()["token"]
            headers = {"X-QP-Token": token, "Sec-Fetch-Site": "same-origin"}
            yield http, headers, application.state.providers.local
    if backend is None:
        factory.assert_not_called()
        assert application.state.backend is None


def external(url):
    return {"settings": {"mode": "external", "url": url + "/v1", "preset": "custom", "alias": "tiny",
                         "model": NATIVE, "context": 4096, "max_tokens": 256, "concurrency": 1}}


async def enable(http, headers, url):
    saved = await http.post(LOCAL, headers=headers, json=external(url))
    assert saved.status_code == 200, saved.text
    assert saved.json()["model_id"] == MODEL


def rejected(response):
    assert 400 <= response.status_code < 500, response.text
    assert response.json()["error"]["code"] and "SECRET" not in response.text


async def test_only_trusted_dashboard_changes_discover_and_enable(server):
    url, sent, replies = server
    async with proxy() as (http, headers, local):
        assert (await http.get(LOCAL)).json()["settings"]["mode"] == "off"
        assert (await http.get(MODELS + "?provider=local")).json()["data"] == []
        forwarded = {"X-Forwarded-For": "127.0.0.1"}
        assert (await http.get(LOCAL, headers=forwarded)).status_code == 403
        for path, body in [(LOCAL, external(url)), (LOCAL + "/check", {"url": url})]:
            for bad in ({}, {**headers, **forwarded}, {**headers, "X-QP-Token": "invalid"}):
                assert (await http.post(path, json=body, headers=bad)).status_code == 403
        assert local.config.mode == "off" and not sent
        replies.append(web.json_response({"data": [{"id": NATIVE}]}))
        found = await http.post(LOCAL + "/check", headers=headers, json={"url": url})
        assert found.json()["models"] == [NATIVE] and local.config.mode == "off"
        assert [(method, path) for method, path, _, _ in sent] == [("GET", MODELS)]
        await enable(http, headers, url)
        assert Config.load() == local.config
        profile(await http.get(API))
        [card] = (await http.get(MODELS + "?provider=local")).json()["data"]
        assert card["id"] == MODEL and card["owned_by"] == "local"
        assert (await http.get(MODELS + "/" + MODEL)).json()["id"] == MODEL
        rows = (await http.get("/ui/api/models")).json()["models"]
        [row] = [row for row in rows if row.get("provider") == "local"]
        assert row == {"id": MODEL, "provider": "local", "source": "local", "project": None, "context": 4096,
                       "max_output": 256, "capabilities": sorted(k for k, v in card["capabilities"].items() if v)}
        for path in (MODELS + "?provider=local", MODELS + "/" + MODEL):
            assert (await http.get(path, headers=forwarded)).status_code == 403
        assert (await http.post(CHAT, json=TURN, headers=forwarded)).status_code == 403
        assert len(sent) == 1
    async with proxy() as (http, headers, local):
        assert local.config.mode == "external"
        assert (await http.post(LOCAL, headers=headers, json={"settings": {"mode": "off"}})).status_code == 200
        assert (await http.get(MODELS, headers={"X-Provider": "local"})).json()["data"] == []
        rejected(await http.get(MODELS + "/" + MODEL))
        assert (await http.post(CHAT, json=TURN)).status_code == 503
        assert len(sent) == 1


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("path", [CHAT, TEXT])
async def test_turns_use_only_the_configured_server(server, path, stream):
    url, sent, replies = server
    async with proxy() as (http, headers, local):
        await enable(http, headers, url)
        replies.append(upstream(stream))
        body = TURN if path == CHAT else {"provider": "local", "prompt": MESSAGE["content"]}
        private = {"Authorization": "Bearer sk-SECRET", "X-Agent-Id": "SECRET agent", "Idempotency-Key": "SECRET-key"}
        result = await http.post(path, headers=private, json={**body, "stream": stream, "project_id": "SECRET project"})
        assert result.status_code == 200, result.text
        assert "SECRET" not in result.text and NATIVE not in result.text and "x-qwen-model" not in result.headers
        if stream:
            chunks = frames(result.text)
            assert chunks[-1] == "[DONE]" and chunks.count("[DONE]") == 1
            choices = [c for part in chunks[:-1] for c in part["choices"]]
            assert choices[-1]["finish_reason"] == "stop"
            assert "".join(c["delta"].get("content", "") if path == CHAT else c["text"] for c in choices) == "yes"
        else:
            assert result.json()["model"] == MODEL and result.json()["usage"] == USAGE
            [choice] = result.json()["choices"]
            assert (choice["message"]["content"] if path == CHAT else choice["text"]) == "yes"
        [(method, endpoint, outbound, raw)] = sent
        assert (method, endpoint, outbound[LOCAL_HEADER]) == ("POST", CHAT, "1")
        assert "SECRET" not in str(outbound) and "Authorization" not in outbound
        data = json.loads(raw)
        assert data["model"] == NATIVE and data["messages"] == [MESSAGE] and data["stream"] == stream
        assert not data.keys() & {"agent_id", "provider", "project_id", "token", "idempotency_key"}
        assert local.active == 0
        requests = await http.get("/ui/api/requests")
        assert "SECRET" not in requests.text and requests.json()["requests"][0]["provider"] == "local"


async def test_failures_and_reuse_of_a_key_never_go_to_a_backup(server):
    url, sent, replies = server
    get_settings().fallback_models = "qwen4-max"
    async with proxy() as (http, headers, local):
        await enable(http, headers, url)
        replies.append(web.Response(status=503, text="SECRET"))
        key = {"Idempotency-Key": "only-once"}
        first = await http.post(CHAT + "?provider=local", headers=key, json={"messages": [MESSAGE]})
        assert first.status_code == 503 and "SECRET" not in first.text
        assert (await http.post(TEXT, headers=key, json={"model": MODEL, "prompt": "hi"})).status_code == 409
        assert len(sent) == 1 and not local.active


async def test_reserved_namespace_and_mixed_selectors_never_even_look_up_qwen(server):
    url, sent, _ = server
    async with proxy() as (http, headers, _):
        await enable(http, headers, url)
        for name in ("local", "LOCAL/tiny", "local/", "local/other", "local/tiny@SECRET", "local/tiny-thinking",
                     "local//tiny", "qwen/local/tiny", "qwen/code/LOCAL/tiny", "code/ local/tiny", "org/local/tiny",
                     "local\\tiny", "local%2Ftiny", "local:tiny", "gemini/auto", "local/tiny@dev:local",
                     "qwen/local/tiny@dev:local", "code/%6cocal%2Ftiny@dev:local", "qwen/gemini/auto@dev:local",
                     "qwen4-max@dev/local/tiny", "qwen4-max@dev%2Flocal%2Ftiny", "qwen4-max%40dev:local"):
            rejected(await http.post(CHAT, json={**TURN, "model": name}))
            if "%" not in name and "\\" not in name:
                rejected(await http.get(MODELS + "/" + name))
        for fields in ({"provider": "qwen", "model": MODEL}, {"provider": "local", "model": "qwen4-max"},
                       {"provider": "local", "model": None}, {"provider": "local", "model": ""},
                       {"model": []}, {"Provider": "local"}, {"model": MODEL, "token": "SECRET"},
                       {"conversation_id": "local-SECRET"}, {"parent_id": "local/SECRET"},
                       {"model": MODEL, "conversation_id": "SECRET"}, {"model": MODEL, "parent_id": "SECRET"}):
            rejected(await http.post(CHAT, json={"messages": [MESSAGE], **fields}))
        for extra in ({"X-Qwen-Account": "default"}, {"X-Qwen-Group": "one"}, {"X-Qwen-Project": "one"},
                      {"Authorization": "Bearer eyJ.test.SECRET"}, {"X-API-Key": "eyJ.test.SECRET"},
                      {"X-Provider": "qwen"}, [("X-Provider", "local"), ("X-Provider", "qwen")]):
            rejected(await http.post(CHAT, headers=extra, json=TURN))
        for query in ("model=local/tiny", "provider=qwen&provider=local", "Provider=local"):
            rejected(await http.post(TEXT + "?" + query, json={"prompt": "SECRET"}))
            rejected(await http.get(MODELS + "?" + query))
        rejected(await http.post(TEXT, content='{"model":"local/tiny","model":"qwen4-max","prompt":"SECRET"}',
                                 headers={"Content-Type": "application/json"}))
        rejected(await http.get(MODELS + "/qwen4-max?provider=local"))
        rejected(await http.get(MODELS + "/" + MODEL + "?provider=qwen"))
        assert not sent


async def test_recursion_guard_and_qwen_only_endpoints(server):
    url, sent, _ = server
    async with proxy() as (http, headers, _):
        await enable(http, headers, url)
        marker = {LOCAL_HEADER: "1"}
        for path in (MODELS, MODELS + "/qwen4-max", MODELS + "?provider=local", "/v1/usage", "/v1/audio/voices"):
            rejected(await http.get(path, headers=marker))
        for path in (CHAT, TEXT):
            for name in (MODEL, "qwen4-max"):
                rejected(await http.post(path, headers=marker, json={**TURN, "model": name, "prompt": "hi"}))
        for path in ("images/generations", "images/edits", "videos/generations", "audio/speech", "embeddings", "usage/reset"):
            endpoint = "/v1/" + path
            for fields in ({"model": MODEL}, {"model": "code/local/tiny"}, {"provider": "local"}):
                rejected(await http.post(endpoint, json={**fields, "input": "SECRET", "prompt": "hi", "image": {}}))
        for path in ("usage", "audio/voices"):
            rejected(await http.get("/v1/" + path, params={"model": MODEL}))
        for model in ((None, MODEL), ("selector.txt", MODEL)):
            rejected(await http.post("/v1/images/edits", data={"prompt": "hi"}, files={"image": ("a.png", b"a"), "model": model}))
        assert not sent


@pytest.mark.parametrize("base,variant,alias", [("qwen4-max", "", ""), ("series/model", "-fast", "qwen/")])
async def test_local_in_an_advertised_project_name_stays_with_qwen(server, base, variant, alias):
    url, sent, _ = server
    settings = get_settings()
    settings.project_header = settings.list_project_models = True
    settings.projects_allowed = ("dev:local",)
    backend = FakeBackend(models=[base])
    backend.fake_transport.json_routes.update(project_routes([{"name": "dev:local", "id": "p-main"}]))
    Config(**external(url)["settings"]).save()
    async with proxy(backend) as (http, _, _):
        name = base + variant + "@dev:local"
        listed = (await http.get(MODELS)).json()["data"]
        assert {MODEL, name} <= {card["id"] for card in listed}
        card = await http.get(MODELS + "/" + name)
        assert card.status_code == 200, card.text
        assert card.json()["id"] == name
        result = await http.post(CHAT, json={**TURN, "model": alias + name})
        assert result.status_code == 200, result.text
        [request] = backend.requests
        assert (request.model, request.project_id) == (base, "p-main")
        assert not sent


async def test_mixed_catalog_keeps_qwen_auth_errors_and_local_is_never_a_qwen_alias(server):
    url, sent, replies = server
    backend = FakeBackend(models=["qwen4-max", MODEL, "qwen/local/other"])
    async with proxy(backend) as (http, headers, _):
        await enable(http, headers, url)
        explicit = (await http.get(MODELS + "?provider=qwen")).json()["data"]
        assert all("local/" not in card["id"] for card in explicit)
        mixed = (await http.get(MODELS)).json()["data"]
        assert [card["id"] for card in mixed if "local/" in card["id"]] == [MODEL]
        backend.fetch_models = AsyncMock(side_effect=ConnectionError("offline"))
        assert MODEL in {card["id"] for card in (await http.get(MODELS)).json()["data"]}
        backend.fetch_models.side_effect = RuntimeError("cannot start")
        assert MODEL in {card["id"] for card in (await http.get(MODELS)).json()["data"]}
        backend.fetch_models.side_effect = KeyRevoked("revoked")
        assert (await http.get(MODELS)).status_code == 401
        assert (await http.get(MODELS + "?provider=local")).status_code == 200
        key = {"Idempotency-Key": "shared"}
        replies.append(upstream(False))
        assert (await http.post(CHAT, json=TURN, headers=key)).status_code == 200
        assert (await http.post(CHAT, json={"messages": [MESSAGE]}, headers=key)).status_code == 200
        assert len(backend.requests) == len(sent) == 1


async def test_dotted_preset_and_stopped_managed_model(server):
    url, sent, replies = server
    preset = "local/muse-glimmer-1.5-30b"
    async with proxy() as (http, headers, local):
        saved = await http.post(LOCAL, headers=headers, json={"settings": {"mode": "external", "url": url, "model": NATIVE}})
        assert saved.json()["model_id"] == preset
        assert (await http.get(MODELS + "/" + preset)).json()["id"] == preset
        replies.append(upstream(False))
        assert (await http.post(CHAT, json={**TURN, "model": preset})).json()["model"] == preset
        managed = {"settings": {"mode": "managed", "model": ""}, "confirm": True}
        assert (await http.post(LOCAL, headers=headers, json=managed)).status_code == 200
        assert (await http.get(MODELS + "?provider=local")).json()["data"] == []
        assert (await http.post(CHAT, json={**TURN, "model": preset})).status_code == 503
        assert len(sent) == 1 and local.state == "stopped"


async def test_legacy_provider_file_cannot_enable_or_select_local(server):
    url, sent, _ = server
    path = config_dir() / "providers.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"default_provider": "local", "local_enabled": True, "gemini_enabled": True,
                                "qwen_concurrency": 3, **external(url)}), encoding="utf-8")
    backend = FakeBackend()
    async with proxy(backend) as (http, headers, local):
        assert local.config.mode == "off"
        assert profile(await http.get(API))["concurrency"]["limit"] == 3
        rejected(await http.post(API, headers=headers, json={"default_provider": "local"}))
        assert (await http.post(CHAT, json={"messages": [MESSAGE]})).status_code == 200
        assert len(backend.requests) == 1 and not sent


async def test_local_slot_lasts_through_final_stream_write(server):
    url, sent, replies = server
    stalled, release = asyncio.Event(), asyncio.Event()

    def delayed(application):
        async def wrap(scope, receive, send):
            async def blocked(message):
                if b"data: [DONE]" in message.get("body", b""):
                    stalled.set()
                    await release.wait()
                await send(message)
            await application(scope, receive, blocked)
        return wrap

    async with proxy(wrap=delayed) as (http, headers, local):
        await enable(http, headers, url)
        replies.append(upstream(True))
        running = asyncio.create_task(http.post(CHAT, json={**TURN, "stream": True}))
        try:
            await asyncio.wait_for(stalled.wait(), 60)
            assert (await http.get(LOCAL)).json()["active"] == 1
            assert (await http.post(CHAT, json=TURN)).status_code == 429
            assert (await http.post(LOCAL, headers=headers, json={"settings": {"mode": "off"}})).status_code == 409
            assert len(sent) == 1
        finally:
            release.set()
            assert (await running).status_code == 200
        assert not local.active


async def test_shutdown_cancels_opted_in_start_that_is_not_yet_ready(monkeypatch):
    Config(mode="managed", autostart=True).save()
    application = app.create_app(FakeBackend)
    service = application.state.providers.local
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def pending(update, approved):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(service, "_start", pending)
    async with application.router.lifespan_context(application):
        await asyncio.wait_for(started.wait(), 60)
        assert service.state == "starting" and service.cards() == []
    assert cancelled.is_set() and service.state == "stopped"

@pytest.fixture
def held(monkeypatch):
    calls = []
    started, release = asyncio.Event(), asyncio.Event()

    async def complete(url, body, **kwargs):
        calls.append(body["messages"][0]["content"])
        started.set()
        await release.wait()
        yield {"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(adapter, "complete", complete)
    return calls, started, release


async def wait_queue(local, count):
    async def ready():
        while local.queued != count:
            await asyncio.sleep(0.001)
    await asyncio.wait_for(ready(), 60)


def queued_config(seconds=3600):
    return Config(**external("http://127.0.0.1:1234")["settings"]).updated({"queue_timeout": seconds})


async def test_queue_fifo_bounded_and_cancellable(held):
    calls, started, release = held
    async with proxy() as (http, headers, local):
        local.config = queued_config()
        jobs = []
        try:
            for index in range(33):
                message = dict(MESSAGE, content=str(index))
                jobs.append(asyncio.create_task(http.post(CHAT, json=dict(TURN, messages=[message]))))
                if index == 0:
                    await asyncio.wait_for(started.wait(), 60)
                else:
                    await wait_queue(local, index)
            assert local.active == 1 and calls == ["0"]
            assert (await http.post(CHAT, json=TURN)).status_code == 429
            assert (await http.get(LOCAL)).json()["queued"] == 32
            for job in (jobs[1], jobs[15]):
                job.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await job
            assert local.queued == 30
        finally:
            release.set()
            responses = await asyncio.gather(*jobs, return_exceptions=True)
        assert all(isinstance(r, asyncio.CancelledError) or r.status_code == 200 for r in responses)
        assert calls == [str(i) for i in range(33) if i not in (1, 15)]
        assert (local.active, local.queued) == (0, 0)


@pytest.mark.parametrize("reason", ["timeout", "shutdown", "closed", "settings", "disconnect"])
async def test_waiting_turn_does_not_escape(held, monkeypatch, reason):
    calls, started, release = held
    leave = asyncio.Event()

    def wrap(application):
        async def disconnect(scope, receive, send):
            if (b"x-leave", b"1") not in scope.get("headers", ()):
                return await application(scope, receive, send)
            done = False

            async def receive_until_leave():
                nonlocal done
                if done:
                    await leave.wait()
                    return {"type": "http.disconnect"}
                item = await receive()
                done = not item.get("more_body")
                return item

            await application(scope, receive_until_leave, send)
        return disconnect

    async with proxy(wrap=wrap) as (http, headers, local):
        local.config = queued_config(1 if reason == "timeout" else 3600)
        first = asyncio.create_task(http.post(CHAT, json=TURN))
        try:
            await asyncio.wait_for(started.wait(), 60)
            pending = asyncio.create_task(http.post(CHAT, json=TURN, headers={"X-Leave": "1"}))
            await wait_queue(local, 1)
            if reason == "shutdown":
                monkeypatch.setattr(eventlog, "stopping", lambda: True)
            elif reason == "closed":
                await local.close()
            elif reason == "settings":
                local.config = local.config.updated({"model": "acme/Other"})
                release.set()
            elif reason == "disconnect":
                leave.set()
            result = await asyncio.wait_for(pending, 60)
            assert result.status_code == {"timeout": 429, "disconnect": 499}.get(reason, 409), result.text
            assert not local.queued
        finally:
            release.set()
            assert (await first).status_code == 200
        assert calls == [MESSAGE["content"]] and not local.active


async def test_queue_timeout_dashboard_validation():
    async with proxy() as (http, headers, local):
        assert local.config.queue_timeout == 0
        for value in (True, -1, 0.5, 3601):
            rejected(await http.post(LOCAL, headers=headers, json={"settings": {"queue_timeout": value}}))
        assert local.config.queue_timeout == 0
        saved = await http.post(LOCAL, headers=headers, json={"settings": {"queue_timeout": 3600}})
        assert saved.status_code == 200 and Config.load().queue_timeout == 3600
