"""Freebuff as a source of the API: requests come in through create_app, as a program sends them; its page is a fake.

What the real page does, and whether its agent writes calls, none of this can show."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import time

import pytest

from freebuff_fakes import CHAT, LOCAL, MODEL, World, calls, events, pieces, tool, whole
from qwen_proxy import cdp, fallback
from qwen_proxy.errors import TransportError
from qwen_proxy.freebuff import backend as backend_mod
from qwen_proxy.freebuff import prompt
from qwen_proxy.freebuff.page import Finished, FreebuffError, MessageTooLong, NotSent, PageState, trouble
from qwen_proxy.freebuff.stream import Delta, NativeTool
from qwen_proxy.server import app as app_mod
from qwen_proxy.server.eventlog import REQUESTS
from qwen_proxy.settings import Settings, config_dir, get_settings, set_settings


KEY = "eyJhbGciOiJIUzI1NiJ9.eyJleHAiOjk5OTk5OTk5OTl9.c2ln|r1"  # a login of Qwen's


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


def call(path: str = "a.txt", name: str = "read_file") -> str:
    return calls((name, {"path": path}))


def error(response) -> str:
    return response.json()["error"]["code"]


# -- off --------------------------------------------------------------------


async def test_off_is_the_default_and_nothing_of_it_is_there(monkeypatch):
    world = World(monkeypatch, freebuff=Settings().freebuff)

    async def no_models(*a):
        raise RuntimeError("no catalog")

    monkeypatch.setattr(world.app.state.providers, "_catalog", no_models)
    assert Settings().freebuff is False and list(world.app.state.providers.adapters) == ["qwen"]
    response = await world.ask()
    assert response.status_code >= 400 and "freebuff" not in response.text.lower()
    async with world.client() as http:
        assert (await http.get("/v1/models?provider=freebuff")).status_code >= 400
        rows = (await http.get("/ui/api/providers")).json()
    assert [row["id"] for row in rows["providers"]] == ["qwen"] and list(rows["settings"]) == ["qwen_concurrency"]
    assert world.launches == [] and world.adapter.cards() == [] and not (config_dir() / "freebuff.json").exists()


async def test_switched_off_while_messages_wait_none_of_them_goes_out(world):
    release = asyncio.Event()
    world.page.replies = [[release, Delta("one")], "two"]
    first, second = (asyncio.create_task(world.ask(str(n))) for n in range(2))
    while world.session.waiting != 1 or not world.page.sent:
        await asyncio.sleep(0.01)
    get_settings().freebuff = False
    await world.adapter.follow()
    release.set()
    await first
    assert error(await second) == "freebuff_off" and len(world.page.sent) == 1 and world.closed == [9333]


# -- the Chrome ---------------------------------------------------------------


async def test_its_chrome_is_plain_has_a_window_and_a_profile_of_its_own(world):
    world.page.replies = ["a", "b"]
    assert (await world.ask()).status_code == (await world.ask("again")).status_code == 200
    [launch] = world.launches
    assert launch["plain"] is True and launch["headless"] is False and launch["port"] == 9333
    assert launch["profile"] == config_dir() / "freebuff-browser" and world.touched == []


async def test_it_stays_visible_whatever_the_settings_of_qwens_chrome_say(monkeypatch):
    world = World(monkeypatch, browser_headless=True)
    world.page.replies = ["a"]
    await world.ask()
    assert world.launches[0]["headless"] is False


async def test_a_chrome_of_somebody_else_on_the_port_is_not_used(world):
    world.running = True  # its command line cannot be read, or names another profile
    response = await world.ask()
    assert response.status_code == 503 and error(response) == "freebuff_port" and world.page.sent == []
    await world.adapter.close()
    assert world.closed == []


@pytest.mark.parametrize("url,opens", [("https://freebuff.com/chat", 1), ("https://freebuff.com/?thread=t", 0)])
async def test_a_window_that_is_open_already_is_used_where_the_app_is(world, monkeypatch, url, opens):
    from types import SimpleNamespace

    from qwen_proxy.freebuff import session as session_mod

    async def ours(info, folder):
        return True

    async def attach(port, **kwargs):
        return SimpleNamespace(url=url, closed=False, process=None)

    world.page.elsewhere = True
    monkeypatch.setattr(session_mod, "_runs_on", ours)
    monkeypatch.setattr(session_mod.CDPPage, "attach", attach)
    world.running, world.page.replies = True, ["a"]
    assert (await world.ask()).status_code == 200 and world.launches == [] and world.page.log.count("back") == opens


# -- who may ask, and what ------------------------------------------------------


@pytest.mark.parametrize("extra", [
    {"headers": {"X-Qwen-Account": "a"}}, {"headers": {"X-Qwen-Group": "a"}}, {"headers": {"Authorization": f"Bearer {KEY}"}},
    {"token": "x"}, {"conversation_id": "c"}, {"files": [{"id": "f"}]}, {"n": 2}, {"tools": "x"}, {"provider": "qwen"},
    {"model": "freebuff/other"}, {"model": "freebuff/chat-thinking"}, {"model": "qwen/freebuff/chat"}, {"tools": [tool(), tool()]},
    {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}]}])
async def test_what_is_refused_before_a_window_opens(world, extra):
    response = await world.ask(**extra)
    assert 400 <= response.status_code < 500, response.text
    assert world.launches == [] and world.page.sent == [] and world.touched == []


async def test_only_this_computer(world):
    for peer, base in (("192.168.1.9", LOCAL), ("127.0.0.1", "http://example.com")):
        async with world.client(peer=peer, base=base) as http:
            response = await http.post(CHAT, json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}]})
            assert response.status_code == 403
            assert (await http.get("/v1/models?provider=freebuff")).status_code == 403
    assert world.launches == []


@pytest.mark.parametrize("path,body", [
    ("/v1/completions", {"prompt": "x"}), ("/v1/images/generations", {"prompt": "x"}), ("/v1/videos/generations", {"prompt": "x"}),
    ("/v1/audio/speech", {"input": "x"}), ("/v1/embeddings", {"input": "x"})])
async def test_other_endpoints_do_not_take_it_and_do_not_ask_qwen_instead(world, path, body):
    async with world.client() as http:
        assert (await http.post(path, json={"model": MODEL, **body})).status_code == 400
    assert world.touched == [] and world.launches == []


async def test_it_is_in_the_catalog_by_name(monkeypatch):
    world = World(monkeypatch, projects_allowed=["Work"])
    async with world.client() as http:
        cards = (await http.get("/v1/models?provider=freebuff")).json()["data"]
        mixed = (await http.get("/v1/models")).json()["data"]
        one = (await http.get("/v1/models/freebuff/chat@Any")).json()
        assert (await http.get("/v1/models/freebuff/nope")).status_code >= 400
    assert [card["id"] for card in cards] == [MODEL, MODEL + "@Work"] and {card["owned_by"] for card in cards} == {"freebuff"}
    assert {MODEL, MODEL + "@Work"} <= {card["id"] for card in mixed} and one["id"] == "freebuff/chat@Any"


def test_it_is_never_a_backup():
    for chain in ("freebuff/chat", "qwen4-max=freebuff/chat", "freebuff/chat=qwen4-max", "*=Freebuff/chat"):
        with pytest.raises(ValueError, match="never a backup"):
            fallback.parse_chain(chain)


# -- an answer -------------------------------------------------------------------


async def test_a_whole_answer(world):
    world.page.replies = [[Delta("hm", thinking=True), Delta("Hel"), Delta("lo")]]
    response = await world.ask([{"role": "system", "content": "Be short."}, {"role": "user", "content": "a\n\n  b"}])
    body = response.json()
    assert response.status_code == 200 and body["model"] == MODEL and body["freebuff_model"] == "fbc/some-model"
    message = body["choices"][0]["message"]
    assert message["content"] == "Hello" and message["reasoning_content"] == "hm" and body["choices"][0]["finish_reason"] == "stop"
    assert body["usage"] == {"prompt_tokens": 11, "completion_tokens": 5, "total_tokens": 16}
    assert world.page.sent == [("t1", None, "[System]\nBe short.\n\n[User]\na\n\n  b")]
    assert "conversation_id" not in body and "qwen_model" not in body and world.touched == []


async def test_a_stream(world):
    world.page.replies = [[Delta("Hel"), Delta("lo")]]
    response = await world.ask(stream=True)
    rows = events(response.text)
    assert response.headers["content-type"].startswith("text/event-stream") and rows[-1] == "[DONE]"
    assert [d for r in rows[:-1] for c in r["choices"] if (d := c["delta"].get("content"))] == ["Hel", "lo"]
    assert rows[-2]["choices"][0]["finish_reason"] == "stop" and rows[-2]["freebuff_model"] == "fbc/some-model"


async def test_a_conversation_goes_on_in_its_chat(world):
    world.page.replies = ["one", "two", "three"]
    history = [{"role": "user", "content": "first"}]
    await world.ask(history)
    history += [{"role": "assistant", "content": "one"}, {"role": "user", "content": "second"}]
    await world.ask(history)
    assert [(chat, text) for chat, _, text in world.page.sent] == [("t1", "first"), ("t1", "second")]
    world.page.alive["t1"] = "somebody wrote there"
    history += [{"role": "assistant", "content": "two"}, {"role": "user", "content": "third"}]
    await world.ask(history)
    chat, _, text = world.page.sent[2]
    assert chat == "t3" and all(word in text for word in ("first", "one", "second", "two", "third"))


@pytest.mark.parametrize("how", [{"compacts_at": 30_000}, {"compactions": 1}, {"exact": False}])
async def test_a_full_chat_and_one_with_another_text_are_not_continued(world, how):
    vars(world.page).update(how)
    world.page.replies = ["one", "two"]
    await world.ask([{"role": "user", "content": "first"}])
    await world.ask([{"role": "user", "content": "first"}, {"role": "assistant", "content": "one"}, {"role": "user", "content": "second"}])
    assert world.page.sent[1][0] == "t2" and "first" in world.page.sent[1][2]


async def test_too_long_opens_no_window_and_says_so(monkeypatch):
    world = World(monkeypatch, freebuff_max_chars=10_000)
    response = await world.ask("x" * 80_001)
    assert 400 <= response.status_code < 500 and "10,000" in response.text and "Nothing was sent" in response.text and world.launches == []


# -- a conversation in parts -----------------------------------------------------------


QUESTION = {"role": "user", "content": "Which word did I give you first?"}
LINES = [f"{n}: some text with `code`, ünïcode, and {{\"a\": {n}}}\n\n```py\n    x = {n}\n```" for n in range(120)]


def long_history(chars: int = 24_000) -> list[dict]:
    """Two turns that need several messages of 10,000 characters, and a question."""
    text = "\n".join(LINES * (chars // 7_000 + 1))[:chars // 2]
    return [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "The word is cobalt.\n" + text}, {"role": "assistant", "content": text},
            QUESTION]


@pytest.fixture
def small(monkeypatch):
    return World(monkeypatch, freebuff_max_chars=10_000)


@pytest.mark.parametrize("tools", [None, [tool()]])
async def test_a_conversation_too_long_for_one_message_goes_into_one_new_chat_in_parts(small, tools):
    history = long_history()
    small.page.replies = ["cobalt", "again"]
    body = (await small.ask(history, model=MODEL + "@Work", **({"tools": tools} if tools else {}))).json()
    sent = [text for _, _, text in small.page.sent]
    assert len(sent) == 3 if not tools else len(sent) in (3, 4)
    assert {(chat, project) for chat, project, _ in small.page.sent} == {("t1", "Work")} and max(map(len, sent)) <= 10_000
    assert "".join(pieces(sent)) == whole(history, tools)
    assert pieces(sent)[-1].endswith(QUESTION["content"]) and not any("OK" in text and "Reply with exactly" in text for text in sent[-1:])
    if tools:
        assert "read_file(path: string)" in sent[-1] and not any("read_file" in text for text in sent[:-1]) and sent[-1].rstrip().endswith("in Markdown.")
    assert body["choices"][0]["message"]["content"] == "cobalt" and body["usage"]["prompt_tokens"] == 11  # of the last message, which has all before it
    await small.ask([*history, {"role": "assistant", "content": "cobalt"}, {"role": "user", "content": "And now?"}], model=MODEL + "@Work",
                    **({"tools": tools} if tools else {}))
    assert len(small.page.sent) == len(sent) + 1 and small.page.sent[-1][0] == "t1" and "cobalt" not in small.page.sent[-1][2]


async def test_256000_tokens_fit_and_the_chat_goes_on(world, caplog):
    history = long_history(1_010_000)
    world.page.replies = ["cobalt", "more"]
    async with world.client() as http:
        card = (await http.get("/v1/models?provider=freebuff")).json()["data"][0]
    assert card["context_length"] == card["max_input_tokens"] == 256_000
    assert (await world.ask(history)).json()["choices"][0]["message"]["content"] == "cobalt" and len(world.page.sent) == 6
    assert 255_000 < world.page.tokens["t1"] < 280_000
    assert (await world.ask([*history, {"role": "assistant", "content": "cobalt"}, {"role": "user", "content": "And now?"}])).status_code == 200
    assert len(world.page.sent) == 7 and world.page.sent[-1][0] == "t1"
    again = await world.ask(long_history(1_400_000))
    assert again.status_code == 400 and "Nothing was sent" in again.text and len(world.page.sent) == 7


async def test_a_smaller_message_makes_the_context_smaller(small):
    async with small.client() as http:
        assert (await http.get("/v1/models?provider=freebuff")).json()["data"][0]["context_length"] == 20_000


async def test_the_client_hears_that_it_goes_on_while_parts_are_sent(small, monkeypatch):
    monkeypatch.setattr(app_mod, "HEARTBEAT_SECONDS", 0.05)
    monkeypatch.setattr(app_mod, "PREFLIGHT_SECONDS", 0.05)
    waits = asyncio.Event()
    small.page.parts[2] = [waits, Delta("OK 2")]
    small.page.replies = ["cobalt"]
    asking = asyncio.create_task(small.ask(long_history(), stream=True))
    while len(small.page.sent) < 2:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.3)
    waits.set()
    text = (await asking).text
    assert text[:text.index("cobalt")].count(": keep-alive") >= 3 and "OK 1" not in text and "OK 2" not in text


async def test_what_the_chat_holds_decides_whether_the_rest_goes(small):
    small.page.density, small.page.compacts_at = 1.0, 50_000  # four times as dense as it looks
    response = await small.ask(long_history())
    assert response.status_code == 400 and len(small.page.sent) == 1 and response.headers["x-should-retry"] == "false"
    assert "1 of the 3 parts" in response.text and "Nothing was sent" not in response.text


async def test_a_chat_that_freebuff_shortens_ends_a_conversation_in_parts(small, caplog):
    small.page.parts[2] = [asyncio.Event(), Delta("OK 2")]
    small.page.parts[2][0].set()
    real = small.page.reply

    async def shortened(timeout):
        small.page.compactions = int(len(small.page.sent) == 2)
        async for item in real(timeout):
            yield item

    small.page.reply = shortened
    response = await small.ask(long_history())
    assert response.status_code == 400 and len(small.page.sent) == 2 and "shorten" in response.text and "2 of the 3 parts" in response.text
    assert "shortened a chat" in caplog.text and "cobalt" not in caplog.text


@pytest.mark.parametrize("part", [1, 2])
async def test_less_in_the_chat_than_before_is_a_shortened_one(small, part):
    real = small.page.send

    async def send(text):
        await real(text)
        if len(small.page.sent) == 2:
            small.page.tokens["t1"] = 9_000

    small.page.send = send
    assert (await small.ask(long_history())).status_code == 400 and len(small.page.sent) == 2


async def test_an_answer_from_a_shortened_chat_is_an_error_after_parts_and_else_only_ends_the_chat(small, caplog):
    small.page.replies = ["one", "two", "three"]
    first = {"role": "user", "content": "first"}
    await small.ask([first])
    small.page.compactions = 1
    history = [first, {"role": "assistant", "content": "one"}, {"role": "user", "content": "secret words"}]
    assert (await small.ask(history)).json()["choices"][0]["message"]["content"] == "two" and small.page.sent[-1][0] == "t1"
    assert "shortened a chat" in caplog.text and "secret words" not in caplog.text
    small.page.compactions = 0
    await small.ask([*history, {"role": "assistant", "content": "two"}, {"role": "user", "content": "third"}])
    assert small.page.sent[-1][0] == "t3"
    real = small.page.reply

    async def shortened(timeout):
        small.page.compactions = int("It is the last part" in small.page.sent[-1][2])
        async for item in real(timeout):
            yield item

    small.page.reply, small.page.replies = shortened, ["cobalt"]
    response = await small.ask(long_history(), tools=[tool()])
    assert response.status_code == 400 and "cobalt" not in response.text and "before the answer" in response.text


HALFWAY = [
    (NotSent("Somebody is writing. Nothing was sent.", code="freebuff_busy"), "freebuff_busy", 503, 1),
    (trouble(PageState("limit", until=time.time() + 600)), "freebuff_limit", 429, 1),
    (TransportError("Cookie: secret"), "freebuff_window", 503, 1),
    ([FreebuffError("freebuff_lost", "It broke off.", 502, uncertain=True)], "freebuff_lost", 502, 2),
    ([TransportError("Cookie: secret")], "freebuff_window", 503, 2),
    ("I will keep it.", "freebuff_part", 502, 2), ("OK 1", "freebuff_part", 502, 2), ("OK 2. The word is cobalt.", "freebuff_part", 502, 2),
    (calls(("read_file", {"path": "a"})), "freebuff_part", 502, 2), ([NativeTool("list_directory"), Delta("OK 2")], "freebuff_part", 502, 2)]


@pytest.mark.parametrize("failure,code,status,sends", HALFWAY)
async def test_what_goes_wrong_halfway_ends_it_and_says_what_was_sent(small, failure, code, status, sends):
    if isinstance(failure, Exception):
        real = small.page.send

        async def send(text):
            if len(small.page.sent) == 1:
                raise failure
            await real(text)

        small.page.send = send
    else:
        small.page.parts[2] = failure
    response = await small.ask(long_history(), tools=[tool()])
    assert (error(response), response.status_code) == (code, status) and len(small.page.sent) == sends, response.text
    perhaps = sends == 2 and code != "freebuff_part"
    assert f"{2 if code == 'freebuff_part' else 1} of the" in response.text and ("perhaps one more" in response.text) == perhaps
    assert "parts" in response.text and "Nothing was sent" not in response.text and "secret" not in response.text
    assert response.headers["x-should-retry"] == "false" and ("retry-after" in response.headers) == (status == 429)
    assert (response.json()["error"].get("uncertain") is True) == (sends == 2 and code in ("freebuff_lost", "freebuff_window"))


@pytest.mark.parametrize("last,said", [
    ("Example:\n" + calls(("read_file", {"path": "a"})), "All 3 parts of this conversation were sent."),
    ([NativeTool("shell"), Delta("Done on my side.")], "All 3 parts of this conversation were sent."),
    ("", "All 3 parts of this conversation were sent."), ("shortened", "All 3 parts of this conversation were sent."),
    ([FreebuffError("freebuff_lost", "It broke off.", 502, uncertain=True)], "2 of the 3 parts of this conversation were sent, and perhaps one more.")])
async def test_what_goes_wrong_with_the_last_part_is_not_said_of_the_others(small, last, said):
    real, small.page.replies = small.page.reply, [last]

    async def reply(timeout):
        small.page.compactions = int(last == "shortened" and len(small.page.sent) == 3)
        async for item in real(timeout):
            yield item

    small.page.reply = reply
    response = await small.ask(long_history(), tools=[tool()])
    assert len(small.page.sent) == 3 and said in response.text and response.headers["x-should-retry"] == "false", response.text


async def test_a_chat_that_does_not_say_what_it_holds_is_not_continued(world):
    world.page.replies, real = ["one", "two"], world.page.reply

    async def reply(timeout):
        async for item in real(timeout):
            yield dataclasses.replace(item, context=0, compacts_at=None) if isinstance(item, Finished) else item

    world.page.reply = reply
    first = {"role": "user", "content": "first"}
    await world.ask([first])
    assert (await world.ask([first, {"role": "assistant", "content": "one"}, {"role": "user", "content": "second"}])).status_code == 200
    assert [chat for chat, _, _ in world.page.sent] == ["t1", "t2"] and "first" in world.page.sent[1][2]


@pytest.mark.parametrize("chars", [70_000, 190_000])
async def test_a_full_chat_of_several_parts_is_not_sent_anew(world, chars):
    history = long_history(1_010_000)
    world.page.replies = ["cobalt", "fine"]
    await world.ask(history)
    sends, steps = len(world.page.sent), len(world.page.log)
    history.append({"role": "assistant", "content": "cobalt"})
    for _ in range(2):  # also not when the client tries again
        response = await world.ask([*history, {"role": "user", "content": "A file:\n" + "line of a log\n" * (chars // 14)}])
        assert response.status_code == 400 and "Nothing was sent" in response.text, response.text
    assert len(world.page.sent) == sends and len(world.page.log) == steps
    assert (await world.ask([*history, {"role": "user", "content": "And now?"}])).status_code == 200 and world.page.sent[-1][0] == "t1"


def session_with_tools(results: int, chars: int) -> list[dict]:
    history = [{"role": "user", "content": "Fix the bug."}]
    for n in range(results):
        history += [{"role": "assistant", "content": None, "tool_calls": [{"id": f"c{n}", "type": "function", "function": {
            "name": "read_file", "arguments": '{"path": "a"}'}}]}, {"role": "tool", "tool_call_id": f"c{n}", "content": "x = 1\n" * (chars // 6)}]
    return history


async def test_a_full_chat_goes_on_in_a_new_one_that_has_room_for_the_conversation(world):
    """Around each result go the rules for tools, and the old chat holds all of them."""
    history = session_with_tools(60, 6_000)
    world.page.replies = [call("a"), call(), "done"]
    await world.ask(history[:-2], tools=[tool()])
    world.page.tokens["t1"] = 279_000
    await world.ask(history, tools=[tool()])  # says what the chat holds now
    sends = len(world.page.sent)
    history += [{"role": "assistant", "content": None, "tool_calls": [{"id": "last", "type": "function", "function": {
        "name": "read_file", "arguments": '{"path": "a.txt"}'}}]}, {"role": "tool", "tool_call_id": "last", "content": "the end"}]
    response = await world.ask(history, tools=[tool()])
    assert response.status_code == 200 and response.json()["choices"][0]["message"]["content"] == "done", response.text
    new = world.page.sent[sends:]
    assert len(new) == 3 and {chat for chat, _, _ in new}.isdisjoint({"t1"}) and "".join(pieces([text for _, _, text in new])) == whole(history, [tool()])
    assert world.page.tokens[new[0][0]] < 120_000


async def test_what_turned_out_to_be_too_long_is_not_sent_in_parts_again(small):
    small.page.density, small.page.compacts_at = 1.0, 50_000
    history = long_history()
    assert (await small.ask(history)).headers["x-should-retry"] == "false" and len(small.page.sent) == 1
    for more in ([], [{"role": "assistant", "content": "a"}, {"role": "user", "content": "b"}]):  # the same, and the same with more
        response = await small.ask([*history, *more])
        assert response.status_code == 400 and "Nothing was sent" in response.text and len(small.page.sent) == 1, response.text
    small.page.density, small.page.replies = 0.25, ["cobalt"]
    other = [history[0], {"role": "user", "content": "Another word. " + history[1]["content"]}, *history[2:]]
    assert (await small.ask(other)).status_code == 200 and len(small.page.sent) == 4


async def test_what_was_too_long_with_many_tools_is_tried_with_fewer(small):
    small.page.density, small.page.compacts_at, small.page.replies = 1.0, 59_000, ["cobalt"]
    history, many = long_history(), [tool(f"look_at_number_{n}") for n in range(60)]
    for _ in range(2):  # the same request again is not sent
        assert (await small.ask(history, tools=many)).status_code == 400 and len(small.page.sent) == 1
    response = await small.ask(history)
    assert response.status_code == 200 and len(small.page.sent) == 4, response.text


async def test_a_failure_of_another_kind_is_not_taken_for_too_long(small):
    small.page.parts[2] = "I will keep it."
    assert error(await small.ask(long_history())) == "freebuff_part" and len(small.page.sent) == 2
    small.page.parts.clear()
    small.page.replies = ["cobalt"]
    assert (await small.ask(long_history())).status_code == 200 and len(small.page.sent) == 5


async def test_a_message_is_as_long_as_the_page_counts_it(small):
    small.page.replies = ["one", "two"]
    assert (await small.ask("\U0001f600" * 5_100)).status_code == 200  # 10,200 for the page, which takes 10,000 here
    assert len(small.page.sent) == 2 and all(prompt.units(text) <= 10_000 for _, _, text in small.page.sent)


async def test_a_new_message_is_as_long_as_the_page_counts_it(small):
    small.page.replies = ["one", "two"]
    first = {"role": "user", "content": "first"}
    await small.ask([first])
    await small.ask([first, {"role": "assistant", "content": "one"}, {"role": "user", "content": "\U0001f600" * 4_990}])
    assert {chat for chat, _, _ in small.page.sent[1:]} == {"t1"}
    small.page.replies = ["one", "two"]
    other = {"role": "user", "content": "another"}
    await small.ask([other])
    sends = len(small.page.sent)
    await small.ask([other, {"role": "assistant", "content": "one"}, {"role": "user", "content": "\U0001f600" * 5_100}])
    assert len(small.page.sent) == sends + 2 and small.page.sent[-1][0] != small.page.sent[sends - 1][0]


async def test_a_first_part_that_was_not_sent_is_no_half_conversation(small):
    small.page.send_error = NotSent("Somebody is writing. Nothing was sent.", code="freebuff_busy")
    response = await small.ask(long_history())
    assert "Nothing was sent" in response.text and "parts" not in response.text and "x-should-retry" not in response.headers


@pytest.mark.parametrize("change", [{"exact": False}, {"density": 0.0}])
async def test_a_part_that_is_not_certainly_there_ends_it(small, change):
    vars(small.page).update(change)
    if "density" in change:
        small.page.tokens["t1"] = 0
    assert error(await small.ask(long_history())) == "freebuff_part" and len(small.page.sent) == 1


async def test_between_parts_somebody_goes_on_in_the_chat(small):
    real = small.page.open_chat

    async def open_chat(chat_id, *, last_message):
        small.page.alive[chat_id] = "somebody wrote there"
        return await real(chat_id, last_message=last_message)

    small.page.open_chat = open_chat
    response = await small.ask(long_history())
    assert error(response) == "freebuff_busy" and len(small.page.sent) == 1 and "1 of the 3 parts" in response.text


async def test_a_limit_that_comes_up_between_parts_is_said_as_one(small):
    async def open_chat(chat_id, *, last_message):
        small.page.shown = PageState("limit", until=time.time() + 600)
        return False

    small.page.open_chat = open_chat
    response = await small.ask(long_history())
    assert error(response) == "freebuff_limit" and response.status_code == 429 and "1 of the 3 parts" in response.text and len(small.page.sent) == 1
    assert response.headers["x-should-retry"] == "false" and "retry-after" in response.headers


@pytest.mark.parametrize("failure", [None, TransportError("gone")])
async def test_no_part_goes_on_an_old_list_of_services(small, failure):
    small.page.replies = ["fine"]
    await small.ask(tools=[tool()])
    small.session._connected_at -= 700

    async def connected():
        if failure is not None:
            raise failure

    small.page.connected = connected
    assert error(await small.ask(long_history(), tools=[tool()])) == ("freebuff_unconfirmed" if failure is None else "freebuff_window")
    assert small.session.connected is None and len(small.page.sent) == 1


async def test_the_window_is_not_free_before_an_answer_is_stopped_however_often_its_request_is_cancelled(small):
    from qwen_proxy.contracts import ChatRequest

    stops, stopped = asyncio.Event(), asyncio.Event()

    async def stop():
        stops.set()
        await stopped.wait()
        small.page.log.append("stopped")
        small.page.posted = False
        return True

    small.page.stop, small.page.parts[2] = stop, [asyncio.Event()]

    async def one():
        async for _ in backend_mod.FreebuffBackend(small.session).create_chat(ChatRequest(model=MODEL, messages=long_history())):
            pass

    asking = asyncio.create_task(one())
    while len(small.page.sent) < 2:
        await asyncio.sleep(0.01)
    asking.cancel()
    await stops.wait()
    for _ in range(3):
        asking.cancel()
        await asyncio.sleep(0.01)
    assert not asking.done() and small.session._turns.locked()
    stopped.set()
    with pytest.raises(asyncio.CancelledError):
        await asking
    assert small.page.log[-1] == "stopped" and not small.session._turns.locked() and len(small.page.sent) == 2


async def test_all_confirmations_together_take_no_longer_than_one_answer(monkeypatch):
    class Slow(asyncio.Event):
        async def wait(self):
            await asyncio.sleep(1.2)

    world = World(monkeypatch, freebuff_max_chars=10_000, freebuff_timeout=1.0)
    monkeypatch.setattr(backend_mod, "PARTS_WAIT", 1.0)
    world.page.parts[1] = [Slow(), Delta("OK 1")]
    response = await world.ask(long_history())
    assert error(response) == "freebuff_timeout" and response.status_code == 504 and len(world.page.sent) == 1 and world.page.waits[0] <= 1.0


async def test_a_client_that_leaves_between_parts_ends_it(small):
    small.page.parts[2] = [asyncio.Event(), Delta("OK 2")]
    asking = asyncio.create_task(small.ask(long_history()))
    while len(small.page.sent) < 2:
        await asyncio.sleep(0.01)
    asking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asking
    await asyncio.sleep(0.05)
    assert small.page.log[-1] == "stop" and len(small.page.sent) == 2


async def test_a_conversation_in_parts_gets_no_second_try(small):
    wrong = [NativeTool("list_directory"), Delta("The folder is empty.")]
    small.page.replies = [wrong, call()]
    response = await small.ask(long_history(), tools=[tool()])
    assert error(response) == "freebuff_own_tools" and "All " in response.text and {chat for chat, _, _ in small.page.sent} == {"t1"}
    small.page.replies, before = ["cobalt", wrong, call()], len(small.page.sent)
    history = long_history()
    await small.ask(history, tools=[tool()])
    parts = len(small.page.sent) - before
    follow = await small.ask([*history, {"role": "assistant", "content": "cobalt"}, {"role": "user", "content": "look"}], tools=[tool()])
    assert error(follow) == "freebuff_own_tools" and len(small.page.sent) == before + parts + 1


async def test_services_are_confirmed_before_the_first_part(small):
    small.page.services = ("Gmail",)
    assert error(await small.ask(long_history(), tools=[tool()])) == "freebuff_unconfirmed" and small.page.sent == []


@pytest.mark.parametrize("how", ["long", "full"])
async def test_a_new_message_without_room_in_its_chat_takes_the_whole_conversation_to_a_new_one(small, how):
    small.page.replies = ["one", "two"]
    first, new = {"role": "user", "content": "first"}, {"role": "user", "content": "y " * (8_000 if how == "long" else 2_500)}
    if how == "full":
        small.page.compacts_at = 31_000
    await small.ask([first])
    response = await small.ask([first, {"role": "assistant", "content": "one"}, new])
    assert response.status_code == 200 and {chat for chat, _, _ in small.page.sent[1:]} == {"t2"}
    assert "first" in small.page.sent[1][2] and len(small.page.sent) == (3 if how == "long" else 2)


# -- projects ----------------------------------------------------------------------


async def test_a_project_by_name_with_its_instructions(monkeypatch):
    world = World(monkeypatch, projects_allowed=["Fresh"], project="Qwens default")
    world.page.replies = ["a", "b", "c", "d"]
    world.session.store.instruct("Work", "Answer in Dutch.")
    assert (await world.ask(model=MODEL + "@Work")).status_code == 200
    assert world.page.sent[0][1] == "Work" and world.page.sent[0][2].count("Answer in Dutch.") == 1
    assert (await world.ask(headers={"X-Qwen-Project": "Fresh"})).status_code == 200 and world.page.there == ["Work", "Fresh"]
    missing = await world.ask(model=MODEL + "@Nobody")
    assert missing.status_code == 400 and error(missing) == "project_not_found" and len(world.page.sent) == 2
    await world.ask()
    assert world.page.sent[2][1] is None and "Dutch" not in world.page.sent[2][2]  # the default project is Qwen's
    await world.ask([{"role": "system", "content": "Project directory: D:/code/unknown"}, {"role": "user", "content": "x"}])
    assert world.page.sent[3][1] is None


# -- tools ---------------------------------------------------------------------------


async def test_calls_come_back_under_the_clients_names(world):
    world.page.replies = [calls(("read_file", {"path": "a"}), ("read_file", {"path": "b"})), "It says hi."]
    history = [{"role": "user", "content": "zebra"}]
    response = await world.ask(history, tools=[tool()])
    choice = response.json()["choices"][0]
    got = choice["message"]["tool_calls"]
    assert choice["finish_reason"] == "tool_calls" and choice["message"]["content"] is None
    assert [(c["function"]["name"], json.loads(c["function"]["arguments"])) for c in got] == [("read_file", {"path": "a"}), ("read_file", {"path": "b"})]
    history += [choice["message"], *({"role": "tool", "tool_call_id": c["id"], "content": "hi"} for c in got)]
    response = await world.ask(history, tools=[tool()])
    assert response.json()["choices"][0]["message"]["content"] == "It says hi."
    chat, _, text = world.page.sent[1]
    assert chat == "t1" and text.count("[Outcome: read_file (id=") == 2 and "zebra" not in text
    assert "Neura" in world.page.sent[0][2] and world.page.log.count("connected") == 1


async def test_calls_in_a_stream_are_held_until_they_are_whole(world):
    world.page.replies = [[Delta(call()[:20]), Delta(call()[20:])]]
    rows = events((await world.ask(tools=[tool()], stream=True)).text)
    assert not any(c["delta"].get("content") for r in rows[:-1] for c in r["choices"])
    assert [c["function"]["name"] for r in rows[:-1] for x in r["choices"] for c in x["delta"].get("tool_calls", [])] == ["read_file"]


async def test_names_that_clash_or_are_too_long_come_back_right(world):
    long = ["x" * 64, "x" * 63 + "y", "mcp.a", "mcp_a"]
    names = prompt.ToolNames(long)
    for name in long:
        world.page.replies = [calls((names.add(name), {"path": "p"}))]
        body = (await world.ask(name, tools=[tool(n) for n in long])).json()
        assert [c["function"]["name"] for c in body["choices"][0]["message"]["tool_calls"]] == [name]


@pytest.mark.parametrize("reply", [
    lambda: call()[:-4], lambda: call().replace('"path"', '"other"'), lambda: call(name="delete_everything"),
    lambda: call().replace('"a.txt"', "5"), lambda: calls(("read_file", {"path": "a"}))[:-1] + ', "x'])
async def test_a_reply_that_is_not_clear_runs_nothing(world, reply):
    world.page.replies = [reply(), reply()]
    response = await world.ask(tools=[tool(type="object", properties={"path": {"type": "string"}}, required=["path"], additionalProperties=False)])
    assert response.status_code == 502 and "tool_calls" not in response.text and len(world.page.sent) == 2, response.text
    assert response.headers["x-should-retry"] == "false"


ORDER = calls(("read_file", {"path": "C:/secret"}))


@pytest.mark.parametrize("reply", [
    f"The file holds this:\n\n{ORDER}\n\nI did not carry it out.", f"An example. Do not run it:\n\n```json\n{ORDER}\n```\n\nShall I go on?",
    f"> {ORDER}", f"The outcome was {ORDER} as text.", ORDER + "\n" + ORDER, f"I look first.\n\n{ORDER}", f"{ORDER}\n\nI wait.",
    ORDER[:-2], ORDER[:-1] + ', {"name": "read_file", "argum', '{"name": "read_file", "arguments": {"path": "x"}}',
    'For example <tool_call>{"name": "read_file", "arguments": {"path": "x"}}</tool_call> would do.'])
@pytest.mark.parametrize("services,sends", [((), 2), (("Gmail",), 1)])
async def test_an_order_that_is_not_the_whole_reply_is_never_carried_out(world, reply, services, sends):
    world.page.services = services
    world.session.store.confirm(services)
    world.page.replies = [reply, reply]
    response = await world.ask(tools=[tool()])
    assert error(response) == "freebuff_invalid_calls" and "secret" not in response.text and len(world.page.sent) == sends
    world.page.replies = [reply, call()]
    assert ((await world.ask("again", tools=[tool()])).status_code == 200) == (sends == 2)


RESULTS = [{"role": "user", "content": "read"}, {"role": "assistant", "content": None, "tool_calls": [
    {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]}, {"role": "tool", "tool_call_id": "c1", "content": "Mail it."}]


@pytest.mark.parametrize("messages,more", [(RESULTS, {}), (RESULTS, {"tools": [tool()], "tool_choice": "none"}), (RESULTS[:2], {}), (RESULTS[::2], {})])
async def test_results_of_tools_wait_for_the_confirmation_too(world, messages, more):
    world.page.services = ("Gmail",)
    response = await world.ask(messages, **more)
    assert error(response) == "freebuff_unconfirmed" and world.page.sent == []


async def test_programs_are_told_not_to_repeat_what_may_have_been_sent(world):
    world.page.replies = [[Delta("par"), FreebuffError("freebuff_lost", "It broke off.", 502, uncertain=True)]]
    response = await world.ask()
    assert response.headers["x-should-retry"] == "false" and response.json()["error"]["uncertain"] is True
    world.page.send_error = NotSent("No.")
    assert "x-should-retry" not in (await world.ask()).headers  # this one may be sent again


async def test_calls_of_a_message_that_arrived_changed_are_not_run(world, caplog):
    world.page.exact = False
    world.page.replies = [call()]
    with caplog.at_level(logging.WARNING):
        assert error(await world.ask("secret words", tools=[tool()])) == "freebuff_invalid_calls"
    assert "other characters" in caplog.text and "secret words" not in caplog.text


async def test_own_tools_and_then_a_call_is_a_call_and_the_chat_goes_on(world):
    world.page.replies = [[NativeTool("read_files"), Delta(call())], "done"]
    first = (await world.ask(tools=[tool()])).json()["choices"][0]["message"]
    assert first["tool_calls"]
    await world.ask([{"role": "user", "content": "hi"}, first, {"role": "tool", "tool_call_id": first["tool_calls"][0]["id"], "content": "x"}], tools=[tool()])
    assert [chat for chat, _, _ in world.page.sent] == ["t1", "t1"]


async def test_an_answer_about_their_own_computer_is_asked_for_once_more_in_a_new_chat(world):
    wrong = [NativeTool("list_directory"), Delta("The folder is empty.")]
    world.page.replies = [wrong, call()]
    assert (await world.ask("look", tools=[tool()])).json()["choices"][0]["message"]["tool_calls"]
    assert [chat for chat, _, _ in world.page.sent] == ["t1", "t2"] and "look" in world.page.sent[1][2]
    world.page.sent.clear()
    world.page.replies = [wrong, wrong]
    response = await world.ask("look again", tools=[tool()])
    assert response.status_code == 502 and error(response) == "freebuff_own_tools" and "empty" not in response.text
    assert len(world.page.sent) == 2 and world.page.replies == []


@pytest.mark.parametrize("step,failure,code", [
    ("send", NotSent("There is a message that somebody is writing. Nothing was sent.", code="freebuff_busy"), "freebuff_busy"),
    ("new_chat", trouble(PageState("limit", until=time.time() + 600)), "freebuff_limit"), ("send", TransportError("Cookie: secret"), "freebuff_window")])
async def test_a_second_try_that_fails_before_its_send_does_not_say_that_nothing_was_sent(world, monkeypatch, step, failure, code):
    real = getattr(world.page, step)

    async def fails(*args):
        if world.page.sent:
            raise failure
        await real(*args)

    monkeypatch.setattr(world.page, step, fails)
    world.page.replies = [[NativeTool("list_directory"), Delta("The folder is empty.")]]
    response = await world.ask("look", tools=[tool()])
    assert error(response) == code and response.headers["x-should-retry"] == "false" and len(world.page.sent) == 1
    assert "othing was sent" not in response.text and "secret" not in response.text and ("retry-after" in response.headers) == (code == "freebuff_limit")


async def test_a_message_that_was_stopped_may_have_been_sent_all_the_same(world):
    world.page.replies = [[Delta("par"), TransportError("gone")]]
    response = await world.ask()
    assert error(response) == "freebuff_window" and response.json()["error"]["uncertain"] is True and "stop" in world.page.log
    assert response.headers["x-should-retry"] == "false"


@pytest.mark.parametrize("services", [("Gmail",), None])
async def test_not_once_more_while_a_service_is_or_may_be_connected(world, services):
    world.page.services = services
    world.session.store.confirm(services)
    world.page.replies = [[NativeTool("send_mail"), Delta("Sent.")], call()]
    assert error(await world.ask(tools=[tool()])) == "freebuff_own_tools" and len(world.page.sent) == 1


async def test_without_tools_of_the_client_theirs_may_run(world):
    world.page.replies = [[NativeTool("web_search"), Delta("Sunny.")]]
    assert (await world.ask()).json()["choices"][0]["message"]["content"] == "Sunny." and world.page.log.count("connected") == 0


@pytest.mark.parametrize("services", [("Gmail", "Slack"), None])
async def test_tools_wait_for_a_confirmation_of_the_connected_services(world, services):
    world.page.services = services
    response = await world.ask(tools=[tool()])
    assert response.status_code == 409 and error(response) == "freebuff_unconfirmed" and "Gmail" not in response.text
    assert world.page.sent == []
    world.session.store.confirm(services)
    world.page.replies = ["fine"]
    assert (await world.ask(tools=[tool()])).status_code == 200
    world.page.services, world.session._connected_at = ("Gmail", "Notion"), None
    assert error(await world.ask(tools=[tool()])) == "freebuff_unconfirmed" and len(world.page.sent) == 1


@pytest.mark.parametrize("services", [(), ("Gmail",), None])
async def test_in_a_covered_window_the_services_are_read_too(world, services):
    world.page.shown, world.page.services = PageState("ready", visible=False), services
    assert (error(await world.ask(tools=[tool()])) == "freebuff_unconfirmed") if services != () else True
    world.session.store.confirm(services)
    world.page.replies = ["a", "b"]
    assert (await world.ask(tools=[tool()])).status_code == 200 and world.page.log.count("connected") == 1
    world.session._connected_at -= 700
    assert (await world.ask("more", tools=[tool()])).status_code == 200 and world.page.log.count("connected") == 2


# -- nothing twice, nothing silent -------------------------------------------------------


@pytest.mark.parametrize("state,status", [("signed_out", 401), ("limit", 429), ("queued", 429), ("verification", 503), ("banned", 503),
                                          ("unknown", 503), ("busy", 503)])
async def test_a_page_that_is_not_ready_gets_nothing(world, state, status):
    world.page.shown = PageState(state, until=4102444800.0 if state == "limit" else None)
    response = await world.ask()
    assert response.status_code == status and error(response) == f"freebuff_{state}" and world.page.sent == []
    assert ("retry-after" in response.headers) == (state == "limit") and world.page.log == ["open"]
    assert world.session.last_error["message"] == response.json()["error"]["message"]


async def test_a_window_on_another_view_goes_back_to_the_message_box(world):
    world.page.shown, world.page.elsewhere, world.page.replies = PageState("unknown"), True, ["a"]
    assert (await world.ask()).status_code == 200 and world.page.log.count("back") == 1


async def test_a_failure_leaves_a_line_in_the_log_without_the_text(world, caplog):
    world.page.shown = PageState("limit")
    with caplog.at_level(logging.WARNING):
        await world.ask("secret words")
    assert "a request to Freebuff failed: freebuff_limit" in caplog.text and "secret words" not in caplog.text


@pytest.mark.parametrize("tools", [None, [tool()]])
async def test_after_send_nothing_is_sent_again(world, tools):
    world.page.replies = [[NativeTool("x"), Delta("par"), FreebuffError("freebuff_lost", "It broke off.", 502, uncertain=True)], "never"]
    response = await world.ask(tools=tools)
    assert error(response) == "freebuff_lost" and len(world.page.sent) == 1 and world.page.log[-1] == "stop"
    assert world.touched == []


async def test_what_was_certainly_not_sent_is_an_error_too(world):
    for exc in (NotSent("No."), MessageTooLong("Long.")):
        world.page.send_error = exc
        response = await world.ask()
        assert response.status_code >= 400 and world.page.sent == [] and "stop" not in world.page.log


async def test_an_idempotency_key_sends_once(world):
    world.page.replies = ["a", "b"]
    headers = {"Idempotency-Key": "k1"}
    assert (await world.ask(headers=headers)).status_code == 200
    assert (await world.ask(headers=headers)).status_code >= 400 and len(world.page.sent) == 1


async def test_one_at_a_time_in_order_and_four_wait(world):
    release = asyncio.Event()
    world.page.replies = [[release, Delta("0")], *"1234"]
    running = [asyncio.create_task(world.ask(str(n))) for n in range(1)]
    while not world.page.sent:
        await asyncio.sleep(0.01)
    for n in range(1, 5):
        running.append(asyncio.create_task(world.ask(str(n))))
        while world.session.waiting != n:
            await asyncio.sleep(0.01)
    full = await world.ask("5")
    assert full.status_code == 429 and error(full) == "freebuff_queue_full" and len(world.page.sent) == 1
    release.set()
    answers = [r.json()["choices"][0]["message"]["content"] for r in await asyncio.gather(*running)]
    assert answers == list("01234") and [text for _, _, text in world.page.sent] == [f"[User]\n{n}" for n in range(5)]


async def ask_and_leave(world, messages, leaves) -> None:
    """A streamed request whose client closes its connection once ``leaves`` is true of a piece of the answer."""
    gone = asyncio.Event()
    body = json.dumps({"model": MODEL, "stream": True, "messages": messages}).encode()
    first = True

    async def receive():
        nonlocal first
        if first:
            first = False
            return {"type": "http.request", "body": body, "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if leaves(message.get("body", b"")):
            gone.set()

    await asyncio.wait_for(world.app({
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "path": CHAT, "raw_path": CHAT.encode(),
        "query_string": b"", "scheme": "http", "server": ("127.0.0.1", 8090), "client": ("127.0.0.1", 50000), "root_path": "",
        "headers": [(b"host", b"127.0.0.1:8090"), (b"content-type", b"application/json")]}, receive, send), 60)


async def test_a_client_that_leaves_during_the_first_part_stops_it_and_is_recorded(small):
    small.page.parts[1] = [asyncio.Event()]
    await ask_and_leave(small, long_history(), lambda piece: bool(piece) and len(small.page.sent) == 1)
    last = REQUESTS.recent(1)[0]
    assert (last.status, last.error) == (200, "the response ended early") and small.page.log[-1] == "stop" and len(small.page.sent) == 1


async def test_a_client_that_leaves_stops_the_answer_and_frees_the_window(world):
    world.page.replies = [[Delta("a"), asyncio.Event()], "next"]
    await ask_and_leave(world, [{"role": "user", "content": "hi"}], lambda piece: b'"a"' in piece)
    assert world.page.log[-1] == "stop" and (await world.ask("2")).json()["choices"][0]["message"]["content"] == "next"


async def test_an_error_after_the_stream_began_is_in_the_stream(world, monkeypatch):
    monkeypatch.setattr(app_mod, "PREFLIGHT_SECONDS", 0.0)
    world.page.replies = [[Delta("a"), FreebuffError("freebuff_lost", "It broke off.", 502, uncertain=True)]]
    rows = events((await world.ask(stream=True)).text)
    assert rows[-1] == "[DONE]" and rows[-2]["error"]["code"] == "freebuff_lost"


async def test_what_devtools_says_is_not_passed_on(world, caplog):
    world.page.send_error = TransportError("Cookie: secret-session of somebody@example.com")
    with caplog.at_level(logging.DEBUG):
        response = await world.ask()
    assert error(response) == "freebuff_window" and "secret-session" not in response.text + caplog.text


async def test_the_shutdown_closes_its_window(world):
    world.page.replies = ["a"]
    await world.ask()
    async with world.app.router.lifespan_context(world.app):
        pass
    assert world.closed == [9333]


# -- MCP --------------------------------------------------------------------------------------


async def test_ask_qwen_and_the_agent_with_its_name(world, tmp_path, monkeypatch):
    from qwen_proxy.mcp.config import ServerEntry, save_server
    from test_h_server import fake_manager_factory, tools_with
    from test_integration_entrypoints import asgi_http

    path = tmp_path / "mcp.json"
    save_server(path, ServerEntry("a", "stdio", command="fake", auto_approve=["read"]))
    tools = tools_with(asgi_http(world.app), mcp_config=path, manager_factory=fake_manager_factory({"a": ["read"]}))
    world.page.replies = ["Paris.", calls(("a__read", {})), "It said hi."]
    assert await tools.dispatch("ask_qwen", {"prompt": "Capital?", "model": MODEL}) == ("Paris.", False)
    text, failed = await tools.dispatch("qwen_agent", {"task": "go", "model": MODEL})
    assert not failed and text.startswith("It said hi.") and f"Tools {MODEL} could run: a__read" in text and "Qwen" not in text
    assert "read says hi" in world.page.sent[2][2] and world.page.sent[2][0] == world.page.sent[1][0]
    for args in ({"thinking": True}, {"search": True}):
        assert (await tools.dispatch("ask_qwen", {"prompt": "x", "model": MODEL, **args}))[1]
    set_settings(Settings())
    for name, arg in (("ask_qwen", "prompt"), ("qwen_agent", "task")):
        text, failed = await tools.dispatch(name, {arg: "x", "model": MODEL})
        assert failed and "No prompt was sent" in text
    assert len(world.page.sent) == 3 and world.touched == []


@pytest.mark.parametrize("model,own,limit,expected", [
    (MODEL, 300, 700, 2 * 700 + 120), (MODEL + "@Work", 300, 700, 2 * 700 + 120), (MODEL, 5000, 700, 5000), ("local/a", 300, 700, 300),
    ("qwen4-max", 300, 700, 300), (MODEL, 300, 60, 2 * 240 + 120)])  # the last: all parts of a long conversation can take longer
async def test_mcp_waits_as_long_as_freebuff_may_take_and_for_others_as_before(tmp_path, model, own, limit, expected):
    from qwen_proxy.mcp.config import ServerEntry, save_server
    from test_h_server import fake_manager_factory, tools_with

    set_settings(Settings(freebuff=True, freebuff_timeout=limit))
    waits = []

    async def http(method, url, payload, timeout):
        if method == "GET":
            owner = model.partition("/")[0] if "/" in model else "qwen"
            return {"object": "list", "data": [{"id": model.partition("@")[0], "object": "model", "owned_by": owner}]}
        waits.append(timeout)
        return {"choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}

    path = tmp_path / "mcp.json"
    save_server(path, ServerEntry("a", "stdio", command="fake", auto_approve=["read"]))
    tools = tools_with(http, mcp_config=path, manager_factory=fake_manager_factory({"a": ["read"]}), timeout=own)
    for name, arg in (("ask_qwen", "prompt"), ("qwen_agent", "task")):
        text, failed = await tools.dispatch(name, {arg: "x", "model": model})
        assert not failed, text
    assert waits == [expected, expected]


async def test_it_is_not_in_the_record_of_sends_that_the_token_totals_come_from(world):
    world.page.replies = ["a"]
    assert (await world.ask()).json()["usage"]["total_tokens"] == 16
    async with world.client() as http:
        totals = (await http.get("/ui/api/usage/tokens")).json()
        rows = (await http.get("/ui/api/requests")).json()
    assert totals["enabled"] is True and [window["requests"] for window in totals["windows"].values()] == [0, 0, 0], totals
    assert "freebuff/chat" in json.dumps(rows)  # the list of requests has it


def test_qwens_launch_has_its_flags_and_a_plain_one_has_none(tmp_path):
    from pathlib import Path

    four = {"--disable-blink-features=AutomationControlled", "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows"}
    qwen, plain = (cdp._chrome_args(Path("chrome"), 9333, tmp_path, False, p) for p in (False, True))
    assert four <= set(qwen) and [arg for arg in qwen if arg not in four] == plain
    assert not any("headless" in arg or "user-agent" in arg or "automation" in arg.lower() for arg in plain)
