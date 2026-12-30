"""Run the fixed answer checks through the JSON transport, with no socket or model."""

import asyncio
import json
import traceback
from pathlib import Path
from types import SimpleNamespace

import pytest

from qwen_proxy.local import quality, transport
from qwen_proxy.local.config import Config
from qwen_proxy.providers.errors import ProviderError

TRIAL = Config(mode="managed", engine="llama", accelerator="cpu", timeout=20)
CHECKS = ("Instruction following", "JSON structure", "Arithmetic", "Lookup and logic")
PROMPTS = (
    "Reverse the order of the labels R2 K7 M4. Reply only with the labels joined by a single hyphen between labels.",
    "Return only a JSON object with exactly these keys: id (integer 7), ok (boolean true), tags (array of strings B then A).",
    "17 + 6 * (8 - 3) = ? Reply only with the integer.",
    "A -> K, B -> L, C -> M. K = 42, M = 17, L = 63. Follow B to its number. Reply only with that number.",
)
ANSWERS = ("M4-K7-R2\n", ' {"tags": ["B", "A"], "ok": true, "id": 7} ', "47", "63")


class Response:
    status = 200
    content_type = "application/json"
    headers = {}

    def __init__(self, answer):
        self.message = {"role": "assistant", "content": answer}
        self.choice = {"index": 0, "message": self.message, "finish_reason": "stop"}
        self.body = {"model": "private-model", "choices": [self.choice]}
        self.content = self
        self.closed = False
        self.block = False
        self.reading = asyncio.Event()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.closed = True

    async def iter_chunked(self, size):
        self.reading.set()
        if self.block:
            await asyncio.Event().wait()
        data = self.body if isinstance(self.body, bytes) else json.dumps(self.body).encode()
        yield data[:10]
        yield data[10:]


@pytest.fixture
def worker(monkeypatch):
    fake = SimpleNamespace(url="http://127.0.0.1:45980/v1", api_key="private-key", model="private-model",
                           verified=True, running=True, accelerator="cpu", revision="a" * 40,
                           requests=[], replies=[Response(text) for text in ANSWERS])

    async def request(session, method, url, *, headers, data, allow_redirects, server_hostname):
        index = len(fake.requests)
        fake.requests.append((method, url, headers, json.loads(data), session.timeout.total, allow_redirects))
        return fake.replies[index]

    monkeypatch.setattr(transport.aiohttp.ClientSession, "request", request)
    return fake


@pytest.mark.parametrize("budget", [32, 1024])
async def test_version_one_real_transport_fixed_prompts_and_bounded_requests(worker, budget, caplog):
    trial = TRIAL.updated({"max_tokens": budget, "temperature": 1.5, "tools": True, "structured": True})
    worker.replies[0].body["usage"] = {"prompt_tokens": 35, "completion_tokens": 8, "total_tokens": 43}
    progress = []
    result = await quality.evaluate(worker, trial, progress=progress.append)
    assert result == {"quality_passed": 4, "quality_total": 4, "quality_checks": dict.fromkeys(CHECKS, True),
                      "quality_version": 1}
    assert type(result["quality_passed"]) is int and all(v is True for v in result["quality_checks"].values())
    assert len(worker.requests) == len(progress) == 4 and all(r.closed for r in worker.replies)
    for prompt, (method, url, headers, body, timeout, redirects) in zip(PROMPTS, worker.requests):
        assert method == "POST" and url == worker.url + "/chat/completions" and not redirects
        assert timeout == trial.timeout and headers[transport.LOCAL_HEADER] == "1"
        assert headers["Authorization"] == "Bearer " + worker.api_key
        assert body == {"model": worker.model, "messages": [{"role": "user", "content": prompt}],
                        "max_tokens": min(budget, 64), "temperature": 0, "stream": False,
                        "chat_template_kwargs": {"enable_thinking": False}}
    public = json.dumps([result, progress]) + caplog.text
    assert not any(value in public for value in (*PROMPTS, *ANSWERS, worker.model, worker.api_key))


@pytest.mark.parametrize("wrong", [
    '{"tags":["B","A"],"id":7,"ok":1}', '{"tags":["B","A"],"id":7.0,"ok":true}',
    '{"id":3,"id":7,"ok":true,"tags":["B","A"]}', '{"id":7,"ok":true,"tags":["A","B"]}',
    '{"id":7,"ok":true,"tags":["B","A"],"x":0}', '{"id":7,"ok":true}',
    '```json\n' + ANSWERS[1] + '\n```', ANSWERS[1] + '{}', 'not json',
])
async def test_json_must_match_exact_structure_and_types(worker, wrong):
    worker.replies[1].message["content"] = wrong
    result = await quality.evaluate(worker, TRIAL)
    assert result["quality_passed"] == 3 and result["quality_checks"]["JSON structure"] is False


async def test_wrong_answers_are_not_transport_failures_or_executed(worker, caplog):
    for reply, wrong in zip(worker.replies, ("m4-k7-r2", 'open("mark", "w")', "Answer: 47", "63.")):
        reply.message.update(content=wrong, reasoning_content="private reasoning: " + reply.message["content"])
    progress = []
    result = await quality.evaluate(worker, TRIAL, progress=progress.append)
    assert result["quality_passed"] == 0 and all(v is False for v in result["quality_checks"].values())
    assert "private" not in repr((progress, result)) + caplog.text
    assert not Path("mark").exists()


@pytest.mark.parametrize("part, fields", [
    ("body", {"model": "private-other"}), ("body", {"partial": True}), ("body", {"choices": []}),
    ("body", {"error": "private-error"}), ("body", {"timings": {"truncated": True}}),
    ("body", {"object": "chat.completion.chunk"}), ("body", {"timings": {"partial": True}}),
    ("body", {"usage": {"prompt_tokens": 90, "completion_tokens": 65}}),
    ("body", {"usage": {"prompt_tokens": 8192, "completion_tokens": 1}}),
    ("body", {"usage": {"prompt_tokens": 20, "completion_tokens": True}}),
    ("body", {"usage": {"prompt_tokens": 20, "completion_tokens": 3, "total_tokens": 21}}),
    ("choice", {"finish_reason": "length"}), ("choice", {"finish_reason": None}),
    ("choice", {"index": False}), ("choice", {"partial": True}), ("choice", {"delta": {}}),
    ("message", {"partial": True}), ("message", {"role": "user"}), ("message", {"context_shifted": True}),
    ("message", {"tool_calls": [{}]}), ("message", {"function_call": {}}), ("message", {"refusal": "no"}),
    ("message", {"content": "private-key"}), ("message", {"content": "  "}), ("message", {"content": [1]}),
    ("message", {"content": "47" + " " * 512}), ("message", {"reasoning": "é" * 257}),
])
async def test_invalid_completion_aborts_without_partial_score(worker, part, fields, caplog):
    getattr(worker.replies[2], part).update(fields)
    progress = []
    with pytest.raises(ProviderError) as exc:
        await quality.evaluate(worker, TRIAL, progress=progress.append)
    assert len(worker.requests) == 3 and worker.replies[2].closed
    public = str(progress) + caplog.text + "".join(traceback.format_exception(exc.value))
    assert not any(value in public for value in ("private-", *PROMPTS, "M4-K7-R2"))


@pytest.mark.parametrize("fault", ["missing model", "duplicate", "incomplete"])
async def test_invalid_json_envelope(worker, fault):
    reply = worker.replies[0]
    if fault == "missing model":
        del reply.body["model"]
    elif fault == "duplicate":
        reply.body["choices"].append(reply.choice)
    else:
        reply.body = b'{"model":"private-model"'
    with pytest.raises(ProviderError):
        await quality.evaluate(worker, TRIAL)
    assert len(worker.requests) == 1


@pytest.mark.parametrize("changes", [dict(running=False), dict(verified=False), dict(api_key=""),
                                     dict(model="private-key"), dict(url="http://example.invalid/v1"),
                                     dict(revision=""), dict(accelerator="cuda")])
async def test_no_requests_to_invalid_worker(worker, changes):
    vars(worker).update(changes)
    with pytest.raises(ProviderError):
        await quality.evaluate(worker, TRIAL)
    assert not worker.requests


async def test_no_external_mode_or_worker_switch(worker):
    with pytest.raises(ProviderError):
        await quality.evaluate(worker, Config(mode="external", model="private-model"))
    assert not worker.requests

    def change_model(message):
        if worker.requests:
            worker.model = "replacement"

    with pytest.raises(ProviderError):
        await quality.evaluate(worker, TRIAL, progress=change_model)
    assert len(worker.requests) == 1


@pytest.mark.parametrize("cancel", [True, False])
async def test_timeout_and_cancellation_close_the_inflight_response(worker, cancel):
    reply = worker.replies[0]
    reply.block = True
    if cancel:
        task = asyncio.create_task(quality.evaluate(worker, TRIAL))
        await asyncio.wait_for(reply.reading.wait(), 60)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(ProviderError) as exc:
            await quality.evaluate(worker, TRIAL.updated({"timeout": 1}))
        assert exc.value.code == "local_timeout"
    assert reply.closed and len(worker.requests) == 1
