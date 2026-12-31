"""Synthetic HTTP responses, real local JSON transport and tool validation. No model or MCP server."""

import asyncio
import json
import traceback

import pytest

from qwen_proxy import timing
from qwen_proxy.local import tool_checks, transport
from qwen_proxy.local.config import Config
from qwen_proxy.providers import protocol
from qwen_proxy.providers.errors import ProviderError
from test_neura_quality import Response, TRIAL, worker  # noqa: F401

CHECKS = ("Tool selection", "Arguments", "Nested JSON", "Multiple calls", "Tool result")
PROMPTS = (
    "Use the appropriate tool once to find which shelf holds item Q7.",
    "Use the tool once to quote item K2, quantity 17, with express shipping disabled.",
    "Use the tool once with a filter containing tags red then blue in that order, and limit 3.",
    "Check stock for items A3 and B8. Make two tool calls in the same reply, one per item.",
    "Look up the shelf for item M5 using the tool once. Then reply with only the shelf code.",
)


def call(name, raw, key="private-id"):
    return {"id": key, "type": "function", "function": {"name": name, "arguments": raw}}


def batch(*calls):
    response = Response(None)
    response.choice.update(finish_reason="tool_calls")
    response.message.update(tool_calls=list(calls))
    return response


@pytest.fixture
def engine(worker):
    worker.version = "b13810"
    worker.replies = [
        batch(call("locate_item", '{"item":"Q7"}')),
        batch(call("quote_order", '{"express":false, "quantity":17, "item":"K2"}')),
        batch(call("find_items", '{"filter":{"limit":3,"tags":["red","blue"]}}')),
        batch(call("count_item", '{"item":"B8"}'), call("count_item", '{"item":"A3"}', "private-second")),
        batch(call("locate_item", '{"item":"M5"}', "private-followup")),
        Response(" Z9-41\n"),
    ]
    return worker


@pytest.mark.parametrize("budget", [48, 4096])
async def test_real_transport_fixed_tasks_and_validated_tool_history(engine, budget, caplog):
    trial = TRIAL.updated({"max_tokens": budget, "temperature": 1.6, "top_p": 0.1, "timeout": 600})
    engine.replies[0].body.update(usage={"prompt_tokens": 22, "completion_tokens": 13, "total_tokens": 35})
    engine.replies[4].message.update(reasoning_content="private reasoning")
    progress = []
    clock = timing.Timing()
    token = timing.CURRENT.set(clock)
    try:
        result = await tool_checks.evaluate(engine, trial, progress=progress.append)
    finally:
        timing.CURRENT.reset(token)
    assert clock == timing.Timing()
    assert result == {"mcp_checks": dict.fromkeys(CHECKS, True), "mcp_passed": 5, "mcp_total": 5, "mcp_version": 1}
    assert tool_checks.CHECKS == CHECKS and type(result["mcp_passed"]) is int
    assert all(value is True for value in result["mcp_checks"].values())
    assert len(engine.requests) == 6 and all(r.closed for r in engine.replies)
    assert len(progress) == 5 and all(name in line for name, line in zip(CHECKS, progress))
    offered = [["count_item", "locate_item"], ["quote_order"], ["find_items"], ["count_item"], ["locate_item"]]
    for i, (method, url, headers, body, timeout, redirects) in enumerate(engine.requests):
        assert method == "POST" and url == engine.url + "/chat/completions" and not redirects
        assert headers[transport.LOCAL_HEADER] == "1" and headers["Authorization"] == "Bearer " + engine.api_key
        assert timeout == 300 and engine.api_key not in json.dumps(body)
        assert [tool["function"]["name"] for tool in body["tools"]] == offered[min(i, 4)]
        assert all(t["type"] == "function" and not t["function"]["parameters"]["additionalProperties"]
                   for t in body["tools"])
        history = [{"role": "user", "content": PROMPTS[min(i, 4)]}]
        if i == 5:
            history.extend([{"role": "assistant", "content": None, "tool_calls": engine.replies[4].message["tool_calls"]},
                            {"role": "tool", "tool_call_id": "private-followup", "content": '{"shelf":"Z9-41"}'}])
        else:
            assert "Z9-41" not in json.dumps(body)
        assert body == {"messages": history, "model": engine.model, "tools": body["tools"], "tool_choice": "auto",
                        "parallel_tool_calls": i == 3, "max_tokens": min(budget, 128), "stream": False,
                        "temperature": 0, "top_p": 1, "chat_template_kwargs": {"enable_thinking": False}}
        protocol.validate_messages(body["messages"])
    public = json.dumps([result, progress]) + caplog.text
    assert not any(value in public for value in (*PROMPTS, "private", "Z9-41", "locate_item"))


@pytest.mark.parametrize("index,wrong", [
    (0, batch(call("count_item", '{"item":"Q7"}'))),  # valid but wrong offered function
    (0, batch(call("private_tool", '{"item":"Q7"}'))),
    (0, Response('<tool_call>{"name":"locate_item","arguments":{"item":"Q7"}}</tool_call>')),
    (1, batch(call("quote_order", '{"item":"K2","quantity":17,"express":0}'))),
    (1, batch(call("quote_order", '{"item":"K2","quantity":17.0,"express":false}'))),
    (1, batch(call("quote_order", '{"item":"K2","quantity":17,"quantity":17,"express":false}'))),
    (1, batch(call("quote_order", '{"item":"K2","quantity":17,"express":false,"extra":0}'))),
    (1, batch(call("quote_order", {"item": "K2", "quantity": 17, "express": False}))),
    (2, batch(call("find_items", '{"filter":{"tags":["blue","red"],"limit":3}}'))),
    (2, batch(call("find_items", '{"tags":["red","blue"],"limit":3}'))),
    (3, batch(call("count_item", '{"item":"A3"}'))),
    (3, batch(call("count_item", '{"item":"A3"}'), call("count_item", '{"item":"B8"}'))),  # same id
    (3, batch(call("count_item", '{"item":"A3"}'), call("count_item", '{"item":"A3"}', "b"))),
    (3, batch(call("count_item", '{"item":"A3"}'), call("count_item", '{"item":"B8"', "b"))),
    (3, batch(call("count_item", '{"item":"A3"}'), call("count_item", '{"item":"B8"}', "b"), {})),
    (4, Response("Z9-41")),  # no call, even if the model guessed the result
    (4, batch(call("locate_item", '{"item":"Q7"}'))),
    (5, Response("Shelf Z9-41")), (5, Response("Z9-42")),
    (5, batch(call("locate_item", '{"item":"M5"}', "again"))),
])
async def test_completed_wrong_answers_fail_only_their_check(engine, index, wrong):
    engine.replies[index] = wrong
    result = await tool_checks.evaluate(engine, TRIAL)
    assert result["mcp_passed"] == 4
    assert result["mcp_checks"] == {name: i != min(index, 4) for i, name in enumerate(CHECKS)}
    assert len(engine.requests) == (5 if index == 4 else 6) and wrong.closed


@pytest.mark.parametrize("runtime,version,accelerator", [("mlx", "0.8.6", "metal"), ("vllm", "0.35.0", "cuda")])
async def test_compatible_runtime_returning_only_text_scores_zero(engine, runtime, version, accelerator):
    engine.version, engine.accelerator = version, accelerator
    engine.replies = [Response("private answer") for _ in CHECKS]
    result = await tool_checks.evaluate(engine, TRIAL.updated({"engine": runtime, "accelerator": accelerator}))
    assert result["mcp_checks"] == dict.fromkeys(CHECKS, False)
    assert len(engine.requests) == 5 and all(r.closed for r in engine.replies)


async def test_bad_grammar_scores_zero_and_never_triggers_tool_result(engine):
    engine.replies[0].message.update(content="private extra text")
    engine.replies[1].message["tool_calls"][0].pop("id")
    engine.replies[2].message["tool_calls"][0].update(type="not-a-function")
    engine.replies[3].message["tool_calls"][1].update(index=0)
    engine.replies[4].choice.update(finish_reason="stop")
    result = await tool_checks.evaluate(engine, TRIAL)
    assert result["mcp_passed"] == 0 and all(v is False for v in result["mcp_checks"].values())
    assert len(engine.requests) == 5


@pytest.mark.parametrize("part, fields", [
    ("body", {"model": "other"}), ("body", {"error": "private error"}), ("body", {"choices": []}),
    ("body", {"object": "chat.completion.chunk"}), ("body", {"metadata": {"truncated": True}}),
    ("body", {"timings": {"partial": True}}), ("body", {"tool_calls": [{}]}),
    ("body", {"usage": {"prompt_tokens": 12, "completion_tokens": 129}}),
    ("body", {"usage": {"prompt_tokens": 8192, "completion_tokens": 1}}),
    ("body", {"usage": {"prompt_tokens": True, "completion_tokens": 1}}),
    ("body", {"usage": {"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 4}}),
    ("choice", {"delta": {}}), ("choice", {"finish_reason": "length"}), ("choice", {"finish_reason": None}),
    ("choice", {"index": False}), ("choice", {"partial": True}), ("message", {"role": "user"}),
    ("message", {"partial": True}), ("message", {"refusal": "private refusal"}), ("message", {"content": [1]}),
    ("message", {"reasoning": "a", "reasoning_content": "b"}), ("message", {"reasoning": {}}),
    ("message", {"reasoning": "é" * 2049}), ("message", {"reasoning_content": "private-key"}),
])
async def test_bad_envelope_aborts_without_score_or_disclosure(engine, part, fields, caplog):
    getattr(engine.replies[3], part).update(fields)
    progress = []
    with pytest.raises(ProviderError) as error:
        await tool_checks.evaluate(engine, TRIAL, progress=progress.append)
    assert len(engine.requests) == 4 and engine.replies[3].closed
    public = str(progress) + caplog.text + "".join(traceback.format_exception(error.value))
    for value in (*PROMPTS, "private", "locate_item", "Z9-41"):
        assert value not in public


@pytest.mark.parametrize("fault", ["http", "broken", "empty", "duplicate"])
async def test_interrupted_followup_has_no_score(engine, fault):
    reply = engine.replies[5]
    if fault == "http":
        reply.status = 503
    elif fault == "broken":
        reply.body = b'{"model":"private-model"'
    elif fault == "empty":
        reply.message.update(content=" ")
    else:
        reply.body["choices"].append(reply.choice)
    with pytest.raises(ProviderError):
        await tool_checks.evaluate(engine, TRIAL)
    assert len(engine.requests) == 6 and reply.closed


@pytest.mark.parametrize("trial", [Config(), Config(mode="external", model="private-model"),
                                   TRIAL.updated({"tools": False}), TRIAL.updated({"revision": "b" * 40})])
async def test_only_enabled_managed_target(engine, trial):
    with pytest.raises(ProviderError):
        await tool_checks.evaluate(engine, trial)
    assert not engine.requests


@pytest.mark.parametrize("changes", [dict(url="http://example.invalid/v1"), dict(verified=False), dict(running=False),
                                     dict(version="b13809"), dict(version="0.36.0"), dict(api_key=""),
                                     dict(model="private-key"), dict(accelerator="cuda"), dict(revision=""),
                                     dict(effective={"context": 2048})])
async def test_invalid_or_incompatible_worker_never_contacted(engine, changes):
    vars(engine).update(changes)
    with pytest.raises(ProviderError):
        await tool_checks.evaluate(engine, TRIAL)
    assert not engine.requests


@pytest.mark.parametrize("changes", [dict(url="http://127.0.0.1:45981/v1"), dict(version="b13811"),
                                     dict(model="other"), dict(api_key="other"), dict(revision="b" * 40)])
async def test_recheck_target_after_progress(engine, changes):
    def progress(message):
        if engine.requests:
            vars(engine).update(changes)

    with pytest.raises(ProviderError):
        await tool_checks.evaluate(engine, TRIAL, progress=progress)
    assert len(engine.requests) == 1


@pytest.mark.parametrize("step", [4, 5])
async def test_worker_lost_during_last_check(engine, step):
    reply = engine.replies[step]

    async def chunks(size):
        yield json.dumps(reply.body).encode()
        engine.verified = False

    reply.iter_chunked = chunks
    with pytest.raises(ProviderError):
        await tool_checks.evaluate(engine, TRIAL)
    assert len(engine.requests) == step + 1 and reply.closed


@pytest.mark.parametrize("cancel", [True, False])
async def test_cancellation_or_timeout_closes_response(engine, cancel):
    reply = engine.replies[0]
    reply.block = True
    if cancel:
        task = asyncio.create_task(tool_checks.evaluate(engine, TRIAL))
        await asyncio.wait_for(reply.reading.wait(), 60)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(ProviderError) as error:
            await tool_checks.evaluate(engine, TRIAL.updated({"timeout": 1}))
        assert error.value.code == "local_timeout"
    assert len(engine.requests) == 1 and reply.closed
