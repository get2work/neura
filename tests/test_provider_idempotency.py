"""Qwen's per-app admission check, before the registry sends a turn."""

import logging
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.providers.idempotency import Idempotency


def claim(ledger, key="turn", *, agent="agent", project="project"):
    return ledger.claim(key, body={}, agent=agent, project=project)


def test_same_or_changed_payload_never_resends_or_retains_secrets(caplog):
    caplog.set_level(logging.DEBUG)
    ledger = Idempotency()
    key = "private-key"
    body = {"messages": [{"content": "private-prompt"}], "token": "private-credential"}
    scope = dict(agent="private-agent", project="private-project")
    assert ledger.claim(key, body=body, **scope) is None
    for retry in (body, {"model": "different", "stream": True}):
        with pytest.raises(ProviderError) as caught:
            ledger.claim(key, body=retry, **scope)
        assert caught.value.http_status == 409
        assert "private-" not in str(caught.value) + repr(vars(caught.value))
    assert "private-" not in repr(vars(ledger)) + caplog.text


def test_independent_apps_and_scopes_but_not_spelling_variants():
    ledger = Idempotency()
    claim(ledger)
    claim(Idempotency())
    claim(ledger, agent="other")
    claim(ledger, project="other")
    claim(ledger, "TURN")
    with pytest.raises(ProviderError) as caught:
        claim(ledger, agent=" AGENT", project="Project ")
    assert caught.value.http_status == 409


@pytest.mark.parametrize("key", ["", " ", " padded", "line\nbreak", "\x7f", "é", "k" * 256])
def test_bad_keys_do_not_consume_space(key):
    ledger = Idempotency(capacity=1)
    with pytest.raises(ProviderError) as caught:
        claim(ledger, key)
    assert caught.value.http_status == 400
    claim(ledger, "k" * 255)


@pytest.mark.parametrize("options", [
    {"capacity": 0}, {"capacity": 1.5}, {"ttl": 0}, {"ttl": -1}, {"ttl": float("nan")}, {"ttl": float("inf")},
])
def test_invalid_bounds(options):
    with pytest.raises(ValueError):
        Idempotency(**options)


def test_full_refuses_new_keys_without_forgetting_or_extending_live_claims():
    now = 0
    ledger = Idempotency(capacity=2, ttl=10, clock=lambda: now)
    claim(ledger, "a")
    now = 4
    claim(ledger, "b")
    now = 9
    with pytest.raises(ProviderError) as full:
        claim(ledger, "c", agent="other")
    assert full.value.http_status == 503
    with pytest.raises(ProviderError) as duplicate:
        claim(ledger, "a")
    assert duplicate.value.http_status == 409
    now = 10
    claim(ledger, "a")
    with pytest.raises(ProviderError) as live:
        claim(ledger, "b")
    assert live.value.http_status == 409
    now = 14
    claim(ledger, "c", agent="other")


@pytest.mark.parametrize("keys, refused", [(["turn", "turn"], 409), (["one", "two"], 503)])
def test_only_one_concurrent_caller_reaches_dispatch(keys, refused):
    ledger = Idempotency(capacity=1)
    start = threading.Barrier(2, timeout=60)
    finish = threading.Barrier(2, timeout=60)

    def send(key):
        start.wait()
        try:
            claim(ledger, key)
        except ProviderError as exc:
            return exc.http_status
        else:
            return 200
        finally:
            finish.wait()  # Keep any admitted turn in flight until both claims have run.

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(send, keys)) == [200, refused]
