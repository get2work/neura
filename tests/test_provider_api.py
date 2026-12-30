"""Provider controls through the real app, without connecting to Qwen."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from fakes import FakeBackend
from qwen_proxy.account import ACCOUNT
from qwen_proxy.model_info import LIVE
from qwen_proxy.models import FALLBACK_MODELS
from qwen_proxy.providers.config import Choices
from qwen_proxy.server import app, eventlog
from qwen_proxy.settings import Settings, config_dir, set_settings
from test_dashboard_api import token_of

BASE = "http://127.0.0.1:8090"
HERE = ("127.0.0.1", 9831)
API = "/ui/api/providers"
CHAT = "/v1/chat/completions"


@pytest.fixture(autouse=True)
def provider_state():
    set_settings(Settings())
    eventlog.REQUESTS.clear()
    eventlog.LOGS.clear()


def serve(backend=None):
    backend = backend or FakeBackend()
    return TestClient(app.create_app(lambda: backend), base_url=BASE, client=HERE)


def profile(response):
    assert response.status_code == 200, response.text
    assert "SECRET" not in response.text
    body = response.json()
    assert [p["id"] for p in body["providers"]] == ["qwen"]
    row = body["providers"][0]
    assert row["enabled"] and body["settings"] == {"qwen_concurrency": row["concurrency"]["limit"]}
    return row


def test_no_side_effects_and_guarded_like_other_dashboard_writes():
    with serve() as http:
        first = profile(http.get(API))
        assert first["auth"] == "unknown" and first["concurrency"] == {"active": 0, "limit": 0}
        ACCOUNT.logged_in = True
        assert profile(http.get(API))["auth"] == "ready"
        ACCOUNT.logged_in = False
        assert profile(http.get(API))["auth"] == "signed_out"
        headers = token_of(http)
        for additions in ({"X-QP-Token": "invalid"}, {"Sec-Fetch-Site": "none"}, {"Origin": "http://localhost:9999"},
                          {"X-Forwarded-For": "127.0.0.1"}):
            assert http.post(API, json={"qwen_concurrency": 1}, headers={**headers, **additions}).status_code == 403
        assert http.get(API, headers={"X-Forwarded-For": "127.0.0.1"}).status_code == 403
        assert not (config_dir() / "providers.json").exists()
        assert http.app.state.backend is None


def test_qwen_profile_excludes_reserved_models_from_cached_catalog():
    reserved = ["local/chat", "qwen/LOCAL%2Fchat", "gemini/auto", "code/gemini/fast"]
    with serve() as http:
        LIVE.remember([{"id": name} for name in ["qwen4-max", *reserved, "qwen3.7-plus"]])
        assert profile(http.get(API))["models"] == ["qwen4-max", "qwen3.7-plus"]
        LIVE.remember([{"id": name} for name in reserved])
        assert profile(http.get(API))["models"] == list(FALLBACK_MODELS)


def test_removed_actions_are_not_routes():
    with serve() as http:
        headers = token_of(http)
        for action in ("open", "refresh", "close"):
            assert http.post(f"{API}/gemini/{action}", json={}, headers=headers).status_code == 404
        assert http.app.state.backend is None


def test_validation_persistence_and_broken_file():
    path = config_dir() / "providers.json"
    with serve() as http:
        headers = token_of(http)
        for bad in ({"qwen_concurrency": False}, {"qwen_concurrency": -1}, {"qwen_concurrency": 65},
                    {"qwen_concurrency": 1.5}, {"qwen_concurrency": "2"}, {"SECRET": 1}, []):
            refusal = http.post(API, json=bad, headers=headers)
            assert refusal.status_code == 400 and "SECRET" not in refusal.text
        assert http.post(API, headers=headers, content="{}").status_code == 415
        assert not path.exists()
        for value in (64, 0, 3):
            row = profile(http.post(API, headers=headers, json={"qwen_concurrency": value}))
            assert row["concurrency"]["limit"] == value
        assert profile(http.post(API, headers=headers, json={}))["concurrency"]["limit"] == 3
    assert json.loads(path.read_text(encoding="utf8")) == {"qwen_concurrency": 3}
    with serve() as http:
        assert profile(http.get(API))["concurrency"]["limit"] == 3
    path.write_text('{"SECRET":', encoding="utf8")
    with serve() as http:
        assert profile(http.get(API))["concurrency"]["limit"] == 0


@pytest.mark.parametrize("setting", [{"gemini_enabled": True}, {"default_provider": "qwen"},
                                     {"default_provider": "gemini"}, {"gemini_concurrency": 2}, {"gemini_context": 8192}])
def test_new_writes_reject_retired_settings_without_partial_changes(setting):
    with serve() as http:
        reply = http.post(API, headers=token_of(http), json={"qwen_concurrency": 3, **setting})
        assert reply.status_code == 400
        assert profile(http.get(API))["concurrency"]["limit"] == 0
        assert not (config_dir() / "providers.json").exists()


@pytest.mark.parametrize("context", [8192, "invalid"])
def test_old_default_is_ignored_and_next_save_keeps_only_qwen_settings(context):
    path = config_dir() / "providers.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    legacy = {"qwen_concurrency": 5, "default_provider": "gemini", "gemini_enabled": True,
              "gemini_concurrency": 2, "gemini_context": context}
    path.write_text(json.dumps(legacy), encoding="utf8")
    backend = FakeBackend()
    with serve(backend) as http:
        assert profile(http.get(API))["concurrency"]["limit"] == 5
        reply = http.post(CHAT, json={"messages": [{"role": "user", "content": "hi"}]})
        assert reply.status_code == 200 and len(backend.requests) == 1
        assert reply.headers["X-Qwen-Model"] == backend.requests[0].model
        profile(http.post(API, headers=token_of(http), json={"qwen_concurrency": 4}))
    assert json.loads(path.read_text(encoding="utf8")) == {"qwen_concurrency": 4}


def test_tunnel_change_needs_exact_origin_and_token():
    set_settings(Settings(port=8090, wireguard="10.77.0.5/24"))
    root = "http://10.77.0.5:8090"
    with TestClient(app.create_app(FakeBackend), base_url=root, client=("10.77.0.9", 45000)) as http:
        headers = token_of(http)
        update = {"qwen_concurrency": 2}
        assert http.post(API, json=update, headers=headers).status_code == 403
        assert http.post(API, json=update, headers={"Origin": root}).status_code == 403
        reply = http.post(API, json=update, headers={"Origin": root, "X-QP-Token": headers["X-QP-Token"]})
        assert profile(reply)["concurrency"]["limit"] == 2


def test_failed_save_leaves_file_and_runtime_unchanged(monkeypatch):
    from qwen_proxy.providers import config

    def refused(*args):
        raise PermissionError("SECRET-PATH")

    with serve() as http:
        headers = token_of(http)
        profile(http.post(API, headers=headers, json={"qwen_concurrency": 2}))
        before = Choices.load()
        monkeypatch.setattr(config, "_write_atomic", refused)
        response = http.post(API, json={"qwen_concurrency": 1}, headers=headers)
        assert response.status_code == 503 and "SECRET" not in response.text
        assert profile(http.get(API))["concurrency"]["limit"] == 2 and Choices.load() == before
