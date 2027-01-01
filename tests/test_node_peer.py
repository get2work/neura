"""What a paired main may do on this computer, and what it gets back (server/node_peer.py). Real: the app of the private listener,
the grants, the transport, client, captcha and alert code, the records. Fake: each account's Chrome with Qwen's answers
(account_fakes), the TLS connection (``Main``), ntfy."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from types import SimpleNamespace

import aiohttp
import pytest

from account_fakes import CODE_A, ID_A, ID_B, LoginChrome, browser_account, code_account, configure, fast_browsers, local
from code_fakes import FakeQwenCode, json_of
from qwen_proxy import accounts, captcha, cdp, phone_alert
from qwen_proxy.account_runtime import RUNTIMES
from qwen_proxy.accounts import Group
from qwen_proxy.browser import BrowserTransport
from qwen_proxy.client import QwenClient
from qwen_proxy.code import router
from qwen_proxy.code.auth import CodeAuth
from qwen_proxy.code.backend import CodeBackend
from qwen_proxy.contracts import ChatRequest, ContentEvent, DoneEvent, UsageEvent
from qwen_proxy.errors import (
    AccountDisabled, AccountError, CaptchaRequired, ModelQuotaExhausted, ProjectError, QuotaExhausted, QwenError, TransportError)
from qwen_proxy.local import devices, pair_network, pair_store, pairing
from qwen_proxy.nodes import store, wire
from qwen_proxy.chat_log import CHATS
from qwen_proxy.projects import PROJECTS, ProjectDetails
from qwen_proxy.server import eventlog, moving, node_code, node_peer
from qwen_proxy.server.app import create_app
from qwen_proxy.settings import Settings, config_dir, set_settings
from qwen_proxy.signin import SIGNINS, SignIn
from test_accounts_api import change
from test_accounts_signin import SPARE, code, pc  # noqa: F401  (fixtures)
from test_b_browser import CHALLENGE, Resp, quiet_captcha  # noqa: F401  (autouse fixture)
from test_chat_accounts import BATCH, prune
from test_chat_forget import forget
from test_code_moving import says
from test_integration_chat import fresh_state, qwen_sse  # noqa: F401  (autouse fixture)
from test_moving import chat_limit
from test_local_devices import page
from test_model_limit import captured, soon_ms
from test_nodes_default_code import OTHER as SOMEBODY, posts, qwen  # noqa: F401  (fixture)
from test_nodes_store import NONE, OTHER, OTHER_TOKEN, PAIR, TOKEN, give
from test_neura_pair_store import BIND
from test_phone_alert import TOPIC, Publisher

WEB, HOME, MINE = ("browser", ID_A), ("browser", ID_B), ("browser", "default")
CODED = ("code", CODE_A)
HI = {"role": "user", "content": "hi"}
ID = "a" * 32
COMPLETIONS, NEW = "/api/v2/chat/completions", "/api/v2/chats/new"
QUIET = 60.0  # seconds: what happens in a test cannot come from the look every second


class Answer:
    """One request of a main and what comes back, frame by frame as it is written."""

    def __init__(self, app, body, token, reader) -> None:
        self.status, self.kind, self.raw, self.frames = None, "", b"", []
        self._reader, self._gone, self._asked = reader, asyncio.Event(), False
        raw = body if isinstance(body, bytes) else wire.pack(body)
        self._body = raw
        headers = {"host": "10.1.0.2:8443", "content-type": "application/json", "content-length": str(len(raw)),
                   devices.PEER_HEADER.lower(): token}
        self.task = asyncio.ensure_future(app.state.pairing._app({
            "type": "http", "http_version": "1.1", "scheme": "https", "method": "POST", "path": devices.PEER_PATH,
            "raw_path": devices.PEER_PATH.encode(), "root_path": "", "query_string": b"", "server": ("10.1.0.2", 8443),
            "client": ("10.1.0.3", 5678), "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
        }, self._receive, self._send))

    async def _receive(self):
        if not self._asked:
            self._asked = True
            return {"type": "http.request", "body": self._body, "more_body": False}
        await self._gone.wait()
        return {"type": "http.disconnect"}

    async def _send(self, message) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
            self.kind = dict(message["headers"])[b"content-type"].decode().partition(";")[0]
            return
        self.raw += message["body"]
        if self.kind == "text/event-stream" and message["body"]:
            assert message["body"].startswith(b"data: ") and message["body"].endswith(b"\n\n")
            self.frames.append(self._reader.read(message["body"][6:-2]))

    def leave(self) -> None:
        self._gone.set()

    async def until(self, kind, seconds: float = 60):
        """The first frame of that class."""
        async with asyncio.timeout(seconds):
            while not (found := [f for f in self.frames if isinstance(f, kind)]):
                assert not self.task.done(), (self.status, self.raw)
                await asyncio.sleep(0.005)
        return found[0]

    async def end(self, seconds: float = 60) -> Answer:
        async with asyncio.timeout(seconds):
            await self.task
        return self

    @property
    def json(self) -> dict:
        return json.loads(self.raw)

    @property
    def text(self) -> str:
        return "".join(f.text for f in self.frames if isinstance(f, ContentEvent))

    @property
    def error(self) -> QwenError:
        """Why there is no answer: from the stream, or instead of one."""
        if self.frames:
            assert isinstance(self.frames[-1], wire.Failed), self.frames
            return self.frames[-1].error
        with pytest.raises(QwenError) as error:
            wire.check_reply(self.json)
        return error.value


class Main:
    def __init__(self, app, token=TOKEN) -> None:
        self.app, self.token = app, token

    def ask(self, body, reader=None) -> Answer:
        return Answer(self.app, body, self.token, reader or wire.Reply())

    def turn(self, *messages, account=WEB, model="qwen4-max", rev=None, **more) -> Answer:
        """A turn as the main sends it. ``rev``: another revision than that of now."""
        granted = store.granted(self.token)
        fields = {name: more.pop(name) for name in ("tools", "all_files", "kind") if name in more}
        chat = ChatRequest(model, list(messages) or [HI], **fields)
        return self.ask(wire.turn_request(chat, turn=ID, grant=rev or (granted.use.rev if granted else ID), account=account[1],
                                          **{"sends": 5, **more}))

    async def manage(self, action, account=WEB, *, rev=None) -> Answer:
        granted = store.granted(self.token)
        rev = rev or (granted.manage.rev if granted else ID)
        return await self.ask(wire.manage_request(rev, action, *account)).end()

    async def status(self) -> wire.Status:
        return wire.parse_status((await self.ask(wire.status_request()).end()).json, time.time())


class Listener:
    running = False

    async def start(self, address, port, context, app):
        self.running = True
        return port or 8443

    async def close(self):
        self.running = False


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(node_peer, "TICK_SECONDS", 0.005)
    monkeypatch.setattr(node_peer, "LOOK_SECONDS", QUIET)


@pytest.fixture
async def node(monkeypatch, quick, quiet_captcha):  # noqa: F811
    """This computer: its default account, "work" (a) and "home" (b), each signed in to a fake Chrome that runs, and two paired
    mains. Nothing is granted yet."""
    fast_browsers(monkeypatch)
    set_settings(Settings(chat_title="", update_check=False, project_header=True))
    eventlog.REQUESTS.clear()

    async def no_launch(**kwargs):
        pytest.fail(f"launched a browser: {kwargs}")

    monkeypatch.setattr(cdp, "launch_chrome", no_launch)
    monkeypatch.setattr(pair_network, "Listener", Listener)
    callbacks = list(store._callbacks)
    async with LoginChrome("main") as main, LoginChrome("a") as a, LoginChrome("b") as b:
        for chrome in (main, a, b):
            chrome.add_tab("https://chat.qwen.ai/")
            chrome.routes[f"/api/v2/projects/project-{chrome.name}"] = Resp(text=json.dumps(
                {"success": True, "data": {"id": f"project-{chrome.name}", "name": "work", "custom_instruction": ""}}))
        config_dir().mkdir(parents=True, exist_ok=True)
        pair_store.mutate(lambda data: data.update(BIND, inbound=[PAIR, OTHER], outbound=[]))
        configs = browser_account(ID_A, "work", a.port), browser_account(ID_B, "home", b.port), code_account(CODE_A, "coder")
        configure(*configs)
        for config, email in zip(configs, (a.email, b.email, "code@example.com")):
            accounts.check_login(config, email)
        accounts.note_default_login(main.email)
        backend = QwenClient(BrowserTransport(port=main.port))
        app = create_app(backend_factory=lambda: backend)
        async with local(app) as http:
            yield SimpleNamespace(app=app, http=http, default=main, a=a, b=b, main=Main(app), other=Main(app, OTHER_TOKEN),
                                  chromes=(main, a, b))
        for task in list(app.state.shared_turns or ()):
            task.cancel()
        await asyncio.gather(*(app.state.shared_turns or ()), return_exceptions=True)
        await node_peer.close(app)
        await phone_alert.close()
        await backend.close()
        await RUNTIMES.close()
    store._callbacks[:] = callbacks


def took(node) -> tuple[int, int, int]:
    """Messages that the default account, "work" and "home" were sent."""
    return tuple(len(chrome.sent) for chrome in node.chromes)


def stalls(chrome, *text) -> None:
    """The next answers there begin and do not end."""
    def answer(args):
        chrome.sent.append(json.loads(args["body"]))
        return Resp(ct="text/event-stream", chunks=[qwen_sse(*(text or ("part",))).split('data: {"response_id": "resp-1", "usage"')[0]],
                    stall=True)

    chrome.routes[COMPLETIONS] = answer


def captcha_at(chrome) -> None:
    """The next message there meets a captcha, which stays until the person solves it."""
    answers = chrome.routes[COMPLETIONS]

    def challenge(args):
        chrome.routes[COMPLETIONS] = answers
        chrome.tab().captcha = "puzzle"
        return Resp(ct="text/html", chunks=[CHALLENGE])

    chrome.routes[COMPLETIONS] = challenge


def unpair(pair=PAIR) -> None:
    """As a write of another process: nobody in this one is told."""
    pair_store.mutate(lambda data: data["inbound"].remove(next(row for row in data["inbound"] if row["id"] == pair["id"])))


async def until(condition, seconds: float = 60) -> None:
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.005)


def quiet_end() -> bool:
    return eventlog.REQUESTS.running == 0


# -- a turn ------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("account", "sent"), [(MINE, (1, 0, 0)), (WEB, (0, 1, 0)), (HOME, (0, 0, 1))], ids=["default", "a", "b"])
async def test_a_turn_is_answered_by_the_account_it_names_and_no_other(node, account, sent):
    give(use=[account])
    answer = await node.main.turn(account=account).end()
    assert [type(f) for f in answer.frames] == [wire.Accepted, wire.Posted, ContentEvent, UsageEvent, DoneEvent]
    assert answer.text == "same answer" and answer.frames[1].model == "qwen4-max" and took(node) == sent
    assert eventlog.REQUESTS.running == 0 and node_peer._node(node.app).calls == set()


async def test_nothing_of_the_accounts_leaves_with_an_answer(node):
    give(use=[WEB], manage=[WEB, MINE])
    answer = await node.main.turn().end()
    status = await node.main.ask(wire.status_request()).end()
    everything = (answer.raw + status.raw).decode()
    for secret in (*(c.email for c in node.chromes), *(accounts.confirmed_login(i) for _, i in (WEB, HOME, MINE)), "local-token",
                   str(config_dir()), json.dumps(str(config_dir()))[1:-1], "browser-profile", "0000-4000-8000", str(node.a.port),
                   TOKEN, PAIR["digest"], node.app.state.ui.token):
        assert secret not in everything
    assert "home" not in everything


async def test_the_request_shows_here_with_the_name_of_the_device(node):
    give(use=[WEB])
    await node.main.turn().end()
    [row] = eventlog.REQUESTS.recent()
    shown = row.as_dict()
    assert shown["endpoint"] == f"node turn from {PAIR['name']}" and (shown["account"], shown["account_label"]) == (ID_A, "work")
    assert (shown["status"], shown["model"], shown["backend"]) == (200, "qwen4-max", "web")
    assert shown["tokens"] == {"prompt": 3, "completion": 4}


async def test_each_main_continues_its_own_chats_and_nobody_elses(node):
    give(use=[WEB])
    give(OTHER["id"], use=[WEB])
    more = [HI, {"role": "assistant", "content": "same answer"}, {"role": "user", "content": "go on"}]
    for who, chats in ((node.main, 1), (node.other, 2)):
        await who.turn().end()
        assert len(node.a.created) == chats
    own = await node.http.post("/v1/chat/completions", json={"messages": [HI]}, headers={"X-Qwen-Account": "work"})
    assert own.status_code == 200 and len(node.a.created) == 3
    for who in (node.other, node.main):
        assert (await who.turn(*more).end()).text == "same answer"
    assert len(node.a.created) == 3
    first, second = (sent["chat_id"] for sent in node.a.sent[-2:])
    assert (first, second) == (node.a.sent[1]["chat_id"], node.a.sent[0]["chat_id"])


async def test_a_limit_is_told_and_nothing_else_is_tried(node):
    set_settings(Settings(chat_title="", update_check=False, fallback_models="qwen3.8-max", rotate=True))
    configure(*accounts.load(), groups=(Group("office", ("default", ID_A, ID_B), other_projects=True),))
    give(use=[WEB, HOME])
    for account, chrome, limit, kind in ((WEB, node.a, chat_limit(), QuotaExhausted), (HOME, node.b, captured(soon_ms()), ModelQuotaExhausted)):
        asked = []
        chrome.routes[COMPLETIONS] = lambda args, asked=asked, limit=limit: asked.append(args) or Resp(ct="text/event-stream", chunks=[limit])
        answer = await node.main.turn(account=account).end()
        assert type(answer.error) is kind and answer.error.recovers_at > time.time()
        assert len(asked) == 1
        # Known now: the next turn costs no message, and the state says it.
        again = await node.main.turn(account=account).end()
        assert type(again.error) is kind and not again.frames[-1].sent and len(asked) == 1
    assert took(node) == (0, 0, 0)
    rows = {row.id: [limit.kind for limit in row.limits] for row in (await node.main.status()).accounts}
    assert rows == {ID_A: ["chat"], ID_B: ["model"]}


async def test_an_answer_with_a_key_of_this_computer_in_it_does_not_go_out(node):
    give(use=[WEB])
    node.a.routes[COMPLETIONS] = Resp(ct="text/event-stream", chunks=[qwen_sse(f"the key is {node.app.state.ui.token}.")])
    answer = await node.main.turn().end()
    assert isinstance(answer.error, TransportError) and answer.frames[-1].sent
    assert node.app.state.ui.token.encode() not in answer.raw


# -- projects ----------------------------------------------------------------------------------------------------------


class Projects:
    """Qwen's projects of the account in ``chrome``. ``mine``: the person's, with a private file. ``made``: created since, by id."""

    def __init__(self, chrome, *mine: str, instruction: str = "private words") -> None:
        self.chrome, self.all, self.put, self.made = chrome, {}, [], []
        self.answer = None  # to a creation, instead of the right one
        for name in mine:
            self._add(name, instruction, [{"file_id": "f", "name": "private.pdf", "size": 42}])
        self.mine = list(self.all)
        chrome.routes["/api/v2/projects/"] = self._list

    def _add(self, name, instruction, files) -> str:
        found = f"p-{self.chrome.name}-{len(self.all)}"
        self.all[found] = {"id": found, "name": name, "custom_instruction": instruction, "files": files}
        self.chrome.routes[f"/api/v2/projects/{found}"] = lambda args: self._one(found, args)
        self.chrome.routes[f"/api/v2/projects/{found}/files"] = lambda args: self._say({"files": self.all[found]["files"]})
        return found

    @staticmethod
    def _say(data, ok=True) -> Resp:
        return Resp(text=json.dumps({"success": ok, "data": data}))

    def _list(self, args) -> Resp:
        if args["method"] == "GET":
            return self._say([{k: v for k, v in p.items() if k != "files"} for p in self.all.values() if not p.get("deleted")])
        if self.answer is not None:
            return self.answer
        body = json.loads(args["body"])
        self.made.append(self._add(body["name"], body["custom_instruction"], []))
        return self._say({"id": self.made[-1]})

    def _one(self, found, args) -> Resp:
        if self.all[found].get("deleted"):
            return self._say({"code": "Not_Found"}, ok=False)
        if args["method"] == "PUT":
            self.put.append((found, json.loads(args["body"])))
            self.all[found].update(self.put[-1][1])
            return self._say({"status": True})
        return self._say(self.all[found])

    def names(self) -> list[str]:
        return [self.all[found]["name"] for found in self.made]

    def entered(self) -> list[str]:
        return [made["project_id"] for made in self.chrome.created]

    def untouched(self) -> bool:
        """Nobody asked for one of the person's projects, wrote to it or made a chat in it."""
        return not any(self.chrome.requests(found) for found in self.mine) and not set(self.entered()) & set(self.mine)


OF_MAIN = f" ({PAIR['name']})"
APP = "app", ProjectDetails("", 0, ())


@pytest.mark.parametrize("instruction", ["private words", ""])
async def test_a_main_never_enters_the_persons_project_of_that_name(node, instruction):
    give(use=[WEB])
    projects = Projects(node.a, "app", "other", instruction=instruction)
    answer = await node.main.turn(project=("app", ProjectDetails("words of the main", 0, ()))).end()
    assert answer.text == "same answer" and projects.untouched() and projects.put == []
    assert projects.names() == ["app" + OF_MAIN] and projects.entered() == projects.made
    assert projects.all[projects.made[0]]["custom_instruction"] == "words of the main"
    assert [type(f) for f in answer.frames] == [wire.Accepted, wire.Posted, ContentEvent, UsageEvent, DoneEvent]
    [record] = CHATS.records()
    assert record.project == "app" + OF_MAIN  # what the person sees in the list of chats


async def test_the_project_made_for_a_main_is_entered_again_also_after_a_restart(node):
    give(use=[WEB])
    projects = Projects(node.a)
    await node.main.turn(project=APP).end()
    more = [HI, {"role": "assistant", "content": "same answer"}, {"role": "user", "content": "go on"}]
    await node.main.turn(*more, project=APP).end()
    assert len(node.a.created) == 1 and len(node.a.sent) == 2  # and its chat goes on
    await node_peer.close(node.app)
    del node.app.state.node_peer
    RUNTIMES._web[ID_A].projects.clear()
    await node.main.turn(kind="summary", project=APP).end()
    assert len(projects.made) == 1 and projects.entered() == projects.made * 2
    raw = (config_dir() / "local-pairing" / "node-projects.json").read_text(encoding="utf-8")
    assert projects.made[0] in raw
    for word in ("app", PAIR["name"], json.dumps(PAIR["name"]), "work", "@", accounts.confirmed_login(ID_A), str(config_dir()), ID_A):
        assert word not in raw


async def test_files_that_only_the_persons_project_has_are_no_help(node, caplog):
    moving._files_noted.clear()
    give(use=[WEB])
    projects = Projects(node.a, "app")
    answer = await node.main.turn(project=("app", ProjectDetails("", 1, (("private.pdf", 42),)))).end()
    assert isinstance(answer.error, ProjectError) and not answer.frames[-1].sent
    why = "projects with files cannot be used on another device yet, so this device is passed over"
    assert answer.error.message == f"project app has files; {why}" and answer.error.said == "cannot take a project with files yet"
    assert why in caplog.text and "Add the files" not in caplog.text  # the person cannot add them to what is made for a main
    assert projects.untouched() and projects.made == [] and took(node) == (0, 0, 0)


async def test_a_project_that_the_person_deleted_is_made_anew(node):
    give(use=[WEB])
    projects = Projects(node.a)
    await node.main.turn(project=APP).end()
    projects.all[projects.made[0]]["deleted"] = True
    more = [HI, {"role": "assistant", "content": "same answer"}, {"role": "user", "content": "go on"}]
    for _ in range(2):
        assert (await node.main.turn(*more, project=APP).end()).text == "same answer"
    assert len(projects.made) == 2 and projects.entered()[1:] == [projects.made[1]] * 2


async def test_each_main_has_a_project_of_its_own_also_under_a_new_grant(node):
    projects = Projects(node.a, "app" + OF_MAIN)  # a person can have called one so
    pair_store.mutate(lambda data: data.update(inbound=[PAIR, {**OTHER, "name": "Studio"}]))
    give(use=[WEB])
    give(OTHER["id"], use=[WEB])
    await node.main.turn(project=APP).end()
    await node.other.turn(project=APP).end()
    give(use=[WEB, HOME])  # more is granted, and nothing taken away
    await node.main.turn({**HI, "content": "another"}, project=APP).end()
    assert len(projects.made) == 2
    give(use=[])
    assert isinstance((await node.main.turn(project=APP).end()).error, wire.NodeRevoked)
    give(use=[WEB])  # another grant: it goes on in no chat of the earlier one, but in the project that was made then
    await node.main.turn(project=APP).end()
    assert projects.names() == [f"app{OF_MAIN} 2", "app (Studio)"]
    first, second = projects.made
    assert projects.entered() == [first, second, first, first] and projects.untouched()


@pytest.mark.parametrize("limit", [None, 12], ids=["not said", "12"])
async def test_the_projects_of_mains_leave_the_person_three_places(node, limit):
    pair_store.mutate(lambda data: data.update(inbound=[PAIR, {**OTHER, "name": "Studio"}]))
    give(use=[WEB])
    give(OTHER["id"], use=[WEB])
    projects = Projects(node.a, "mine", "mine too")
    if limit is not None:
        node.a.routes["/api/v2/configs/"] = Projects._say({"features": {"limits": {"project": {"project_max_count": limit}}}})
    room = (limit or 10) - 3 - len(projects.mine)

    async def turn(n: int, main=node.main):
        return await main.turn({**HI, "content": f"question {n} {time.perf_counter()}"}, project=(f"name-{n}", ProjectDetails("", 0, ()))).end()

    for n in range(room):
        assert (await turn(n, node.other if n == 1 else node.main)).text == "same answer"
    sent = len(node.a.sent)
    for main in (node.main, node.other):
        full = await turn(99, main)
        assert isinstance(full.error, ProjectError) and not full.frames[-1].sent and full.error.said == "has too few free projects for this one"
        assert full.error.message == ("project name-99 cannot be made on that device: the account there has too few free projects, so this "
                                      "device is passed over")
    assert len(node.a.sent) == sent == len(projects.made) == room and projects.untouched()
    assert (await turn(0)).text == "same answer" and projects.entered()[-1] == projects.made[0]  # made before: it goes on
    projects.all[projects.made[2]]["deleted"] = True
    assert (await turn(99)).text == "same answer" and len(projects.made) == room + 1


async def test_two_turns_at_once_make_one_project(node):
    give(use=[WEB])
    projects = Projects(node.a)
    await asyncio.gather(*(node.main.turn({**HI, "content": text}, project=APP).end() for text in ("one", "two")))
    assert len(projects.made) == 1 and projects.entered() == projects.made * 2


@pytest.mark.parametrize("why", ["full", "refused", "no id"])
async def test_a_project_that_cannot_be_made_tells_nothing_of_the_others(node, why):
    give(use=[WEB])
    projects = Projects(node.a, *(f"secret {n}" for n in range(10 if why == "full" else 1)), "app" if why != "full" else "secret")
    if why != "full":
        projects.answer = Projects._say({"code": "secret"} if why == "refused" else {}, ok=why == "no id")
    answer = await node.main.turn(project=APP).end()
    assert isinstance(answer.error, ProjectError) and not answer.frames[-1].sent and took(node) == (0, 0, 0)
    assert "secret" not in answer.raw.decode() and not any(c.isdigit() for c in answer.error.message)
    assert projects.untouched() and node.a.created == []


async def test_a_damaged_list_of_projects_enters_and_makes_none(node):
    give(use=[WEB])
    projects = Projects(node.a, "app")
    path = config_dir() / "local-pairing" / "node-projects.json"
    path.write_text('{"v": 1, "projects": [{"id": "' + projects.mine[0] + '"}]}', encoding="utf-8")
    before = path.read_bytes()
    answer = await node.main.turn(project=APP).end()
    assert isinstance(answer.error, wire.NodeUnavailable) and projects.made == [] and projects.untouched() and path.read_bytes() == before
    assert (await node.main.turn().end()).text == "same answer"  # one without a project needs no list


# -- chats that are deleted here ---------------------------------------------------------------------------------------


NEXT = [HI, {"role": "assistant", "content": "same answer"}, {"role": "user", "content": "go on"}]
UNRELATED = [{"role": "user", "content": "unrelated"}, NEXT[1], NEXT[2]]
ANSWERED = [wire.Accepted, wire.Posted, ContentEvent, UsageEvent, DoneEvent]


@pytest.mark.parametrize("account", [WEB, MINE], ids=["added", "default"])
@pytest.mark.parametrize("how", ["forget", "delete", "gone"])
async def test_a_chat_that_is_deleted_here_is_not_continued(node, account, how):
    give(use=[account])
    chrome = node.a if account is WEB else node.default
    await node.main.turn(account=account).end()
    await node.main.turn(UNRELATED[0], account=account).end()
    chat, other = (sent["chat_id"] for sent in chrome.sent)
    if how == "forget":
        assert await forget(node.http, chat) == {"forgotten": 1}
    else:
        chrome.routes[BATCH] = Projects._say({"status": True})
        if how == "gone":
            chrome.routes[BATCH] = chrome.routes[f"/api/v2/chats/{chat}"] = Resp(status=404)
        reply = await prune(None, [chat], account[1], http=node.http)
        assert reply.json()["deleted" if how == "delete" else "gone"] == 1, reply.text
    answer = await node.main.turn(*NEXT, account=account).end()
    print("goes on in the deleted chat:", chrome.sent[-1]["chat_id"] == chat)
    assert chrome.sent[-1]["chat_id"] not in (chat, other) and len(chrome.created) == 3
    assert "same answer" in json.dumps(chrome.sent[-1]["messages"])  # the history that the main sent
    assert [type(f) for f in answer.frames] == ANSWERED
    await node.main.turn(*UNRELATED, account=account).end()
    assert chrome.sent[-1]["chat_id"] == other and len(chrome.created) == 3


async def test_a_chat_of_a_removed_account_is_not_continued_when_the_account_comes_back(node):
    give(use=[WEB])
    await node.main.turn().end()
    known, login = accounts.load(), accounts.confirmed_login(ID_A)
    reply = await change(node.http, "DELETE", f"/{ID_A}", {"delete_profile": False, "forget_chats": True})
    assert reply.status_code == 200 and not CHATS.records(), reply.text
    assert isinstance((await node.main.turn(*NEXT).end()).error, wire.NodeRevoked) and len(node.a.sent) == 1
    configure(*known)  # by hand: Neura gives a new id
    accounts.check_login(known.find(ID_A), node.a.email)
    assert accounts.confirmed_login(ID_A) == login
    assert (await node.main.turn(*NEXT).end()).text == "same answer"
    assert len(node.a.created) == 2 and node.a.sent[-1]["chat_id"] != node.a.sent[0]["chat_id"]


@pytest.mark.parametrize("deleted", [False, True])
async def test_a_chat_that_is_answering_is_kept_and_one_deleted_under_it_not_used_again(node, deleted):
    give(use=[WEB])
    await node.main.turn().end()
    chat, complete = node.a.sent[0]["chat_id"], node.a.routes[COMPLETIONS]
    held = Resp(ct="text/event-stream", chunks=[], stall=True)
    node.a.routes[COMPLETIONS] = lambda args: node.a.sent.append(json.loads(args["body"])) or held
    running = node.main.turn(*NEXT)
    await until(lambda: len(node.a.sent) == 2)
    assert await forget(node.http, chat) == {"forgotten": 0, "kept": 1}
    if deleted:  # by a request that was on its way when the turn began
        RUNTIMES._web[ID_A].cache.forget({chat})
    held.chunks, held.stall = [qwen_sse("same answer", rid="r2")], False
    assert (await running.end()).text == "same answer"
    node.a.routes[COMPLETIONS] = complete
    await node.main.turn(*NEXT, NEXT[1], {"role": "user", "content": "and on"}).end()
    assert (node.a.sent[-1]["chat_id"] == chat) is not deleted


@pytest.mark.parametrize("what", ["new grant", "another login between", "more granted"])
async def test_a_new_grant_continues_no_chat_of_an_earlier_one(node, what):
    give(use=[MINE])
    await node.main.turn(account=MINE).end()
    memory = node_peer._node(node.app)._caches
    assert len(memory) == 1
    tab = node.default.tab()
    if what == "more granted":
        give(use=[MINE, WEB])
    else:
        if what == "another login between":
            mine = tab.email, tab.token
            tab.email, tab.token = "somebody@example.com", "another-token"
            accounts.note_default_login(tab.email)
            assert isinstance((await node.main.turn(*NEXT, account=MINE).end()).error, wire.NodeRevoked)
            give(use=[MINE])
            await node.main.turn(*NEXT, account=MINE).end()
            assert len(node.default.created) == 2
            tab.email, tab.token = mine
            accounts.note_default_login(tab.email)
        await take_grant(node)
        await until(lambda: not memory)
        give(use=[MINE])
    made = len(node.default.created)
    assert (await node.main.turn(*NEXT, account=MINE).end()).text == "same answer"
    first = node.default.sent[0]["chat_id"]
    if what == "more granted":
        assert len(node.default.created) == made and node.default.sent[-1]["chat_id"] == first
    else:
        assert len(node.default.created) == made + 1 and node.default.sent[-1]["chat_id"] != first


async def test_a_revoke_leaves_the_chats_of_what_stays_granted(node):
    give(use=[WEB, HOME])
    for account in (WEB, HOME):
        await node.main.turn(account=account).end()
    memory = node_peer._node(node.app)._caches
    await asyncio.to_thread(give, use=[WEB])
    await until(lambda: len(memory) == 1)
    await node.main.turn(*NEXT).end()
    assert len(node.a.created) == 1 and len(node.a.sent) == 2


# -- what is not granted -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("why", ["nothing", "old share", "another account", "another device", "manage only", "old revision", "damaged"])
async def test_without_a_grant_nothing_is_sent(node, why):
    who, rev = node.main, None
    if why == "old share":
        share = {"account": ID_A, "identity": accounts.confirmed_login(ID_A), "grant": ID}
        row = {**PAIR, "allow_inference": True, "allow_management": True, "allow_automatic": True, "qwen": share}
        pair_store.mutate(lambda data: data.update(inbound=[row, OTHER]))
    elif why == "another account":
        give(use=[HOME])
    elif why == "another device":
        who, rev = node.other, give(use=[WEB]).use.rev
    elif why == "manage only":
        give(use=[], manage=[WEB])
    elif why == "old revision":
        rev = give(use=[WEB]).use.rev
        give(use=[WEB, HOME])
    elif why == "damaged":
        rev = give(use=[WEB]).use.rev
        (config_dir() / "local-pairing" / "node-grants.json").write_text("{", encoding="utf-8")
    answer = await who.turn(rev=rev).end()
    assert (answer.status, answer.kind) == (200, "application/json") and isinstance(answer.error, wire.NodeRevoked)
    assert answer.error.posted is False and took(node) == (0, 0, 0) and node.a.asked() == 0
    if why in ("nothing", "old share"):
        assert not (config_dir() / "local-pairing" / "node-grants.json").exists()
        status = await who.status()
        assert (status.accounts, status.use, status.manage, status.tools) == ((), None, None, None)


async def test_an_unknown_device_learns_nothing(node):
    give(use=[WEB])
    stranger = Main(node.app, "f" * 64)
    for body in (wire.status_request(), wire.manage_request(ID, "signin", *WEB)):
        answer = await stranger.ask(body).end()
        assert answer.status == 403 and b"node" not in answer.raw and b"grant" not in answer.raw
    answer = await stranger.turn().end()
    assert answer.status == 403 and took(node) == (0, 0, 0)


async def test_a_turn_for_an_account_of_a_third_device_is_refused(node):
    give(use=[WEB])
    body = wire.turn_request(ChatRequest("qwen4-max", [HI]), turn=ID, grant=ID, account=ID_A, sends=1)
    body["node"]["account"] = store.member_id(PAIR["id"], *WEB)
    answer = await node.main.ask(json.dumps(body).encode()).end()
    assert answer.status == 400 and took(node) == (0, 0, 0)


async def test_a_disabled_account_says_so(node):
    give(use=[WEB])
    known = accounts.load()
    configure(browser_account(ID_A, "work", node.a.port, enabled=False), *(a for a in known if a.id != ID_A))
    answer = await node.main.turn().end()
    assert type(answer.error) is AccountDisabled and "work" in answer.error.message and took(node) == (0, 0, 0)


@pytest.mark.parametrize("when", ["before", "first use"])
async def test_another_login_than_the_granted_one_gets_nothing(node, when):
    give(use=[MINE])
    if when == "first use":
        await node.main.turn(account=MINE).end()
    had = took(node)
    tab = node.default.tab()
    tab.email, tab.token = "somebody@example.com", "another-token"
    answer = await node.main.turn(account=MINE).end()
    assert isinstance(answer.error, wire.NodeRevoked) and not answer.error.posted and took(node) == had
    assert "somebody" not in answer.raw.decode()


async def test_a_login_that_changes_between_the_chat_and_the_message_gets_no_message(node):
    give(use=[MINE])
    makes, tab = node.default.routes[NEW], node.default.tab()

    def change_it(args):
        tab.email, tab.token = "somebody@example.com", "another-token"
        return makes(args)

    node.default.routes[NEW] = change_it
    answer = await node.main.turn(account=MINE).end()
    assert isinstance(answer.error, (AccountError, TransportError)) and node.default.created and node.default.sent == []


async def test_a_request_that_is_too_long_is_not_read(node, monkeypatch):
    monkeypatch.setattr(wire, "MAX_REQUEST", 9000)
    give(use=[WEB])
    raw = json.dumps(wire.turn_request(ChatRequest("qwen4-max", [{**HI, "content": "x" * 9000}]), turn=ID, grant=ID, account=ID_A,
                                       sends=1)).encode()
    answer = await node.main.ask(raw).end()
    assert answer.status == 413 and took(node) == (0, 0, 0)


async def test_another_version_is_told_which_ones_there_are(node):
    answer = await node.main.ask(b'{"node": {"v": 2, "op": "status"}}').end()
    assert answer.json == {"error": {"code": "version", "versions": [1]}}


# -- taking it away ----------------------------------------------------------------------------------------------------


async def page_revoke(node) -> None:
    reply = await node.http.post("/ui/api/local/pairing/revoke", json={"id": PAIR["id"]}, headers=await page(node.http))
    assert reply.status_code == 200, reply.text


async def take_grant(node) -> None:
    await asyncio.to_thread(give, use=[])


async def unseen(node) -> None:
    await asyncio.to_thread(unpair)


@pytest.mark.parametrize("how", [take_grant, page_revoke, unseen])
async def test_a_running_turn_ends_when_it_is_taken_away(node, how, monkeypatch):
    if how is unseen:
        monkeypatch.setattr(node_peer, "LOOK_SECONDS", 0.05)
    give(use=[WEB])
    stalls(node.a)
    answer = node.main.turn()
    await answer.until(ContentEvent)
    await how(node)
    await answer.end(20)
    failed = answer.frames[-1]
    assert isinstance(failed, wire.Failed) and failed.sent and isinstance(failed.error, TransportError)
    assert "not granted" in failed.error.message
    await until(lambda: node.a.tab().aborted)
    assert took(node) == (0, 1, 0) and quiet_end()


async def test_what_is_taken_from_one_device_ends_no_turn_of_another(node):
    give(use=[WEB])
    give(OTHER["id"], use=[WEB, HOME])
    stalls(node.a)
    ends, stays = node.main.turn(), node.other.turn()
    await asyncio.gather(ends.until(ContentEvent), stays.until(ContentEvent))
    await asyncio.to_thread(give, use=[])
    await asyncio.to_thread(give, OTHER["id"], use=[WEB])  # this one keeps what its turn needs
    await ends.end(20)
    await asyncio.sleep(0.1)
    assert isinstance(ends.frames[-1], wire.Failed) and not stays.task.done()
    stays.leave()
    await asyncio.wait({stays.task})


async def test_the_grant_is_asked_for_again_right_before_the_message(node):
    give(use=[WEB])
    makes = node.a.routes[NEW]

    def taken(args):
        unpair()
        return makes(args)

    node.a.routes[NEW] = taken
    answer = await node.main.turn().end()
    assert isinstance(answer.error, wire.NodeRevoked) and not answer.frames[-1].sent
    assert not any(isinstance(f, wire.Posted) for f in answer.frames)
    assert len(node.a.created) == 1 and node.a.sent == []


async def test_the_grant_is_asked_for_again_after_a_captcha(node):
    give(use=[WEB])
    captcha_at(node.a)
    answer = node.main.turn()
    await answer.until(wire.CaptchaWait)
    unpair()
    node.a.tab().captcha = None
    await answer.end()
    assert isinstance(answer.error, (wire.NodeRevoked, TransportError)) and node.a.sent == []


async def test_a_turn_that_waits_at_a_captcha_ends_when_it_is_taken_away(node):
    give(use=[WEB])
    captcha_at(node.a)
    answer = node.main.turn()
    await answer.until(wire.CaptchaWait)
    await take_grant(node)
    await answer.end(20)
    assert isinstance(answer.frames[-1], wire.Failed) and node.a.sent == [] and node.a.tab().captcha == "puzzle"


# -- a captcha ---------------------------------------------------------------------------------------------------------


@pytest.fixture
def phone(monkeypatch):
    publisher = Publisher()
    set_settings(Settings(chat_title="", update_check=False, ntfy_url=TOPIC))
    monkeypatch.setattr(phone_alert, "computer_name", lambda: "Flow Z13")
    monkeypatch.setattr(phone_alert, "aiohttp", SimpleNamespace(
        ClientSession=publisher.session, ClientTimeout=aiohttp.ClientTimeout, DummyCookieJar=aiohttp.DummyCookieJar))
    return publisher


async def test_a_captcha_calls_the_person_here_and_the_main_only_learns_that_it_waits(node, phone):
    give(use=[WEB])
    captcha_at(node.a)
    answer = node.main.turn()
    waits = await answer.until(wire.CaptchaWait)
    assert waits.since <= time.time() + 1 and waits.until > time.time()
    await until(lambda: phone.posts)
    said = json.dumps([str(post) for post in phone.posts])
    assert "Flow Z13" in said
    assert (await node.main.status()).accounts[0].captcha is True
    assert node.a.sent == [] and not any(isinstance(f, ContentEvent) for f in answer.frames)
    before = answer.raw
    for word in (b"http", b"puzzle", b"Chrome", b"work", b"code"):
        assert word not in before
    node.a.tab().captcha = None  # the person solves it, in the Chrome of this computer
    await answer.end()
    assert answer.text == "same answer" and len(node.a.sent) == 1 and took(node) == (0, 1, 0)
    assert [type(f) for f in answer.frames if isinstance(f, (wire.CaptchaWait, wire.CaptchaOver))] == [wire.CaptchaWait, wire.CaptchaOver]


@pytest.mark.parametrize(("rule", "there_before"), [(("now", 0), False), (("wait", 0), False), (("now", 0), True), (("wait", 0), True)])
async def test_a_main_whose_rule_is_to_go_on_leaves_the_captcha_for_the_person(node, rule, there_before):
    give(use=[WEB])
    captcha_at(node.a)
    first = node.main.turn()
    if there_before:
        await first.until(wire.CaptchaWait)
    else:
        first.leave()
        with contextlib.suppress(asyncio.CancelledError):
            await first.task
        captcha.CAPTCHA.forget()
        node.a.tab().captcha = None
        node.a.routes[COMPLETIONS] = node.a._complete
        captcha_at(node.a)
    answer = await node.main.turn(captcha=rule).end(30)
    # Qwen turned the message away, so it may go to another account (moving._may_leave).
    assert isinstance(answer.error, CaptchaRequired) and answer.error.taken is False
    assert answer.frames[-1].sent is not there_before
    assert node.a.sent == [] and node.a.tab().captcha == "puzzle"
    first.leave()


@pytest.mark.parametrize("rule", [("never", 0), ("wait", 100)])
async def test_the_main_hears_that_the_captcha_is_over_before_the_answer(node, rule, monkeypatch):
    give(use=[WEB])
    captcha_at(node.a)
    answer = node.main.turn(captcha=rule)
    await answer.until(wire.CaptchaWait)
    monkeypatch.setattr(node_peer, "TICK_SECONDS", QUIET)  # no look comes between the person and the answer
    await asyncio.sleep(0.1)
    node.a.tab().captcha = None
    await answer.end()
    assert [type(f) for f in answer.frames] == [
        wire.Accepted, wire.Posted, wire.CaptchaWait, wire.CaptchaOver, ContentEvent, UsageEvent, DoneEvent]


@pytest.mark.parametrize("rule", [("never", 0), ("wait", 100), ("wait", 1)], ids=["revoked", "revoked, kept", "left"])
async def test_a_captcha_that_is_still_there_is_not_over_when_the_turn_ends(node, rule):
    give(use=[WEB])
    captcha_at(node.a)
    answer = node.main.turn(captcha=rule)
    await answer.until(wire.CaptchaWait)
    if rule[1] != 1:
        await take_grant(node)
    await answer.end(20)
    assert isinstance(answer.frames[-1], wire.Failed) and node.a.tab().captcha == "puzzle"
    assert not any(isinstance(f, wire.CaptchaOver) for f in answer.frames)
    assert b"puzzle" not in answer.raw


# -- how many, and how they end -----------------------------------------------------------------------------------------


async def test_a_fifth_turn_is_refused(node):
    give(use=[WEB, HOME])
    give(OTHER["id"], use=[HOME])
    stalls(node.a)
    stalls(node.b)
    running = [who.turn(account=account) for who, account in ((node.main, WEB), (node.main, WEB), (node.main, HOME), (node.other, HOME))]
    await asyncio.gather(*(answer.until(wire.Accepted) for answer in running))
    fifth = await node.other.turn(account=HOME).end()
    assert isinstance(fifth.error, wire.NodeBusy) and not fifth.error.posted
    assert (await node.main.status()).busy == 4
    running[0].leave()
    await asyncio.wait({running[0].task})
    sixth = node.other.turn(account=HOME)
    await sixth.until(wire.Accepted)
    for answer in (*running, sixth):
        answer.leave()
    await asyncio.wait({answer.task for answer in (*running, sixth)})


async def test_a_main_that_leaves_ends_the_turn(node):
    give(use=[WEB])
    stalls(node.a)
    answer = node.main.turn()
    await answer.until(ContentEvent)
    answer.leave()
    await asyncio.wait({answer.task}, timeout=20)
    await until(lambda: node.a.tab().aborted)
    assert not any(isinstance(f, (wire.Failed, DoneEvent)) for f in answer.frames) and quiet_end()
    assert eventlog.REQUESTS.recent()[0].as_dict()["status"] == 499


async def test_beats_come_while_the_answer_does_not(node, monkeypatch):
    monkeypatch.setattr(node_peer, "BEAT_SECONDS", 0.02)
    give(use=[WEB])
    stalls(node.a)
    answer = node.main.turn()
    await until(lambda: sum(isinstance(f, wire.Beat) for f in answer.frames) > 3)
    answer.leave()
    await asyncio.wait({answer.task})


async def test_removals_and_restarts_see_the_turn(node):
    give(use=[WEB])
    stalls(node.a)
    answer = node.main.turn()
    await answer.until(ContentEvent)
    assert eventlog.REQUESTS.running == 1 and eventlog.REQUESTS.answering(ID_A)
    reply = await change(node.http, "DELETE", f"/{ID_A}", {"delete_profile": False, "forget_chats": False})
    assert reply.status_code == 409 and "answering a request" in reply.json()["error"]["message"]
    assert accounts.load().find(ID_A) is not None and not answer.task.done()
    answer.leave()
    await asyncio.wait({answer.task})


async def test_a_turn_the_shutdown_ends_says_so(node):
    lifespan = node.app.router.lifespan_context(node.app)
    await lifespan.__aenter__()
    give(use=[WEB])
    stalls(node.a)
    answer = node.main.turn()
    await answer.until(ContentEvent)
    heard = len(store._callbacks)
    await lifespan.__aexit__(None, None, None)
    await asyncio.wait({answer.task}, timeout=20)
    failed = answer.frames[-1]
    assert isinstance(failed, wire.Failed) and failed.sent and "stopping" in failed.error.message
    assert len(store._callbacks) == heard - 1
    late = await node.main.turn().end()
    assert late.status == 403 and took(node) == (0, 1, 0)
    call = node_peer.Call(node_peer._node(node.app), node_peer.Peer(node.app, PAIR["id"], "Mac", TOKEN), "turn")
    with pytest.raises(wire.NodeUnavailable):
        await call.still()


@pytest.mark.parametrize(("posted", "exc", "sent", "kind"), [
    (0, AccountError("off"), False, AccountError), (1, AccountError("off"), True, TransportError),
    (1, wire.NodeRevoked("gone"), True, TransportError), (0, wire.NodeRevoked("gone"), False, wire.NodeRevoked),
    (1, QuotaExhausted("limit"), True, QuotaExhausted), (1, TransportError("cut"), True, TransportError)])
async def test_after_a_send_no_error_lets_the_turn_go_elsewhere(node, posted, exc, sent, kind):
    call = node_peer.Call(node_peer._node(node.app), node_peer.Peer(node.app, PAIR["id"], "Mac", TOKEN), "code")
    call.posted = posted
    failed = wire.decode_event(wire.encode_event(call._failed(exc)), op="code")
    assert (failed.sent, type(failed.error)) == (sent, kind)


# -- Qwen Code ---------------------------------------------------------------------------------------------------------


async def test_a_qwen_code_turn_through_the_whole_way(node, monkeypatch):
    async with contextlib.AsyncExitStack() as stack:
        fake = FakeQwenCode()
        await fake.start()
        stack.push_async_callback(fake.close)
        config = accounts.load().find(CODE_A)
        mine = RUNTIMES._code_of(config, accounts.load())
        auth = CodeAuth(base=fake.url(), path=config.path, hint=mine.route.auth.hint, seen=mine._seen)
        fake.log_in(auth)
        mine.route.auth, mine.route.backend = auth, CodeBackend(auth, base=fake.url() + "/compatible-mode/v1")

        async def userinfo(request, record):
            from aiohttp import web
            return web.json_response({"sub": "u", "member_type": "pro", "email": "code@example.com"})

        fake._userinfo = userinfo
        grant = await asyncio.to_thread(give, use=[CODED])
        for automatic, reply, kind in ((False, says("from code"), wire.CodeDone), (True, json_of({"error": {
                "code": "insufficient_quota", "message": "used up", "quota": {"reset_at": time.time() + 60}}}, 402), wire.Failed)):
            fake.chat = [reply]
            body = wire.code_request({"model": "code/qwen4-max", "messages": [HI], "stream": True}, turn=ID, grant=grant.use.rev,
                                     account=CODE_A, automatic=automatic, instruction=("work", "words of the main", 0))
            answer = await node.main.ask(body, wire.CodeReply(stream=True)).end()
            assert isinstance(answer.frames[-1], kind), answer.raw
            assert b"code@example.com" not in answer.raw and b"SECRET" not in answer.raw
        assert isinstance(answer.error, QuotaExhausted) and took(node) == (0, 0, 0)
        # Qwen Code gets the main's own words, and no project of the person is asked for.
        assert "words of the main" in json.dumps(fake.chat_bodies[0]) and not any(c.requests("projects") for c in node.chromes)
        shown = eventlog.REQUESTS.recent()[0].as_dict()
        assert (shown["backend"], shown["account"]) == ("code", CODE_A)
        [row] = (await node.main.status()).accounts
        assert (row.id, row.signed_in, [limit.kind for limit in row.limits]) == (CODE_A, True, ["code_quota"])
        # A grant that is gone before the request sends nothing.
        fake.chat, before, real = [says("no")], len(fake.chat_bodies), node_code._confirm

        async def taken(runtime):
            await real(runtime)
            if pair_store.read()["inbound"][0] == PAIR:
                await asyncio.to_thread(unpair)

        mine.route.state.clear()
        monkeypatch.setattr(node_code, "_confirm", taken)
        answer = await node.main.ask(body, wire.CodeReply(stream=True)).end()
        assert isinstance(answer.error, wire.NodeRevoked) and len(fake.chat_bodies) == before


# -- the state ---------------------------------------------------------------------------------------------------------


async def test_the_state_names_what_is_granted_and_starts_nothing(node):
    give(use=[WEB], manage=[MINE])
    status = await node.main.status()
    assert [(row.id, row.use, row.manage, row.label) for row in status.accounts] == [(ID_A, True, False, "work"), ("default", False, True, "default")]
    assert status.use == store.granted(TOKEN).use.rev and status.tools is None and status.servers == ()
    assert ID_A not in RUNTIMES._web and node.a.asked() == 0  # a first look makes nothing of an account that nobody used
    await node.main.turn().end()
    await until(lambda: RUNTIMES._web[ID_A].switches.logged_in is not None)
    row = (await node.main.status()).accounts[0]
    assert row.running is True and row.captcha is False and row.signin is None
    assert (await node.other.status()).accounts == ()


@pytest.mark.parametrize("how", ["raises", "is refused"])
async def test_an_account_whose_state_cannot_be_told_does_not_hide_the_others(node, how, monkeypatch, caplog):
    give(use=[WEB, CODED, HOME])

    def limits(runtime):
        if how == "raises":
            raise KeyError("SECRET")
        return (wire.Limit("no such kind"),)

    monkeypatch.setattr(node_code, "limits", limits)
    answer = await node.main.ask(wire.status_request()).end()
    rows = {row.id: row for row in wire.parse_status(answer.json, time.time()).accounts}
    assert rows == {ID_A: wire.NodeAccount(ID_A, "browser", "work", True, False), ID_B: wire.NodeAccount(ID_B, "browser", "home", True, False),
                    CODE_A: wire.NodeAccount(CODE_A, "code", "coder", True, False, enabled=None)}
    assert "SECRET" not in answer.raw.decode() + caplog.text and "coder" in caplog.text


@pytest.fixture
async def browser_signin(node):
    """Somebody signs in to the default browser account, which has the id of the default Qwen Code login."""
    signin = SIGNINS._all["default"] = SignIn("default")
    signin.task = asyncio.ensure_future(asyncio.sleep(3600))
    signin.wait(None)
    yield signin
    signin.task.cancel()
    SIGNINS.forget("default")


async def test_the_default_qwen_code_login_is_used_as_it_was_granted(node, qwen, browser_signin):  # noqa: F811
    default = ("code", "default")
    qwen.sign_in("me@example.com")
    await qwen.code.confirm()
    grant = await asyncio.to_thread(give, use=[MINE, default], manage=[MINE])
    rows = {row.kind: row for row in (await node.main.status()).accounts}
    assert rows["browser"].signin == wire.SignInState("waiting") and rows["code"].signin is None
    assert (rows["code"].id, rows["code"].use, rows["code"].manage, rows["code"].enabled, rows["code"].signed_in) == (
        "default", True, False, True, True)
    assert isinstance((await node.main.manage("signin", default)).error, wire.NodeRevoked)
    SIGNINS.forget("default")
    body = wire.code_request({"model": "code/qwen4-max", "messages": [HI], "stream": True}, turn=ID, grant=grant.use.rev,
                             account="default", automatic=False)
    qwen.chat = [says("from the default login"), says("no")]
    answer = await node.main.ask(body, wire.CodeReply(stream=True)).end()
    assert isinstance(answer.frames[-1], wire.CodeDone) and b"from the default login" in answer.raw and b"@" not in answer.raw
    qwen.sign_in(SOMEBODY)
    answer = await node.main.ask(body, wire.CodeReply(stream=True)).end()
    assert isinstance(answer.error, wire.NodeRevoked) and not answer.frames[-1].sent and len(posts(qwen)) == 1
    assert [row.kind for row in (await node.main.status()).accounts] == ["browser"] and took(node) == (0, 0, 0)


async def test_a_default_login_that_comes_while_a_status_is_built_tells_nothing(node, qwen, monkeypatch):  # noqa: F811
    qwen.sign_in("me@example.com")
    await qwen.code.confirm()
    await asyncio.to_thread(give, use=[("code", "default")])
    real = store.granted

    def then_another(token):
        found = real(token)
        qwen.code._who = qwen.sign_in(SOMEBODY), SOMEBODY  # as SharedCode.confirm, which another request awaits
        accounts.note_code_login(SOMEBODY)
        node_code.limits(qwen.code)
        router.CODE.state.exhausted_until = time.time() + 500
        usage = qwen.code.route.web.usage
        usage.parts, usage.parts_at = {"agent": {"remaining_percent": 5}}, {"agent": usage._clock()}
        return found

    monkeypatch.setattr(store, "granted", then_another)
    [row] = (await node.main.status()).accounts
    assert (row.id, row.enabled, row.limits, row.weekly_left_pct) == ("default", True, (), None)


# -- management --------------------------------------------------------------------------------------------------------


async def test_a_main_switches_only_what_it_may_manage(node):
    configure(*accounts.load(), groups=(Group("office", ("default", ID_A, ID_B)),))
    give(use=[HOME], manage=[WEB, MINE])
    before = accounts.accounts_path().read_bytes()
    for refused in (await node.main.manage("disable", HOME), await node.main.manage("disable", WEB, rev=ID),
                    await node.other.manage("disable", WEB)):
        assert isinstance(refused.error, wire.NodeRevoked)
    order = {"v": 1, "op": "manage", "grant": store.granted(TOKEN).manage.rev, "action": "order", "kind": "browser", "group": "office",
             "accounts": [ID_A, "default"]}
    assert (await node.main.ask(json.dumps({"node": order}).encode()).end()).status == 400
    assert accounts.accounts_path().read_bytes() == before
    done = await node.main.manage("disable", WEB)
    assert done.json == {"v": 1, "ok": True, "signin": None} and accounts.load().find(ID_A).enabled is False
    assert (await node.main.manage("enable", WEB)).json["ok"] and accounts.load().find(ID_A).enabled is True
    assert accounts.load().group("office").browser == ("default", ID_A, ID_B)


@pytest.mark.parametrize("grants_say", ["no", "yes"])
async def test_the_default_qwen_code_login_is_never_managed(node, browser_signin, grants_say, monkeypatch):
    """Also when the grants would allow it: under its id there is a browser account."""
    configure(*accounts.load(), groups=(Group("office", ("default", ID_A), ("default", CODE_A)),))
    give(use=[], manage=[MINE, WEB, CODED])
    if grants_say == "yes":
        monkeypatch.setattr(store, "check", lambda *args, **more: None)
    before = accounts.accounts_path().read_bytes()
    refused = [await node.main.manage(action, ("code", "default")) for action in ("signin", "cancel_signin")]
    for answer in refused:
        assert isinstance(answer.error, wire.NodeRevoked)
    for action in ("enable", "disable"):
        body = {"v": 1, "op": "manage", "grant": store.granted(TOKEN).manage.rev, "action": action, "kind": "code", "account": "default"}
        assert (await node.main.ask(json.dumps({"node": body}).encode()).end()).status == 400
    assert SIGNINS.get("default") is browser_signin and browser_signin.open and accounts.accounts_path().read_bytes() == before


@pytest.mark.parametrize("by", ["the person", "another main"])
async def test_a_main_cancels_only_a_sign_in_that_it_asked_for(node, browser_signin, by):
    give(use=[], manage=[MINE])
    if by == "another main":
        node_peer._node(node.app).signins[MINE] = OTHER["id"], browser_signin
    refused = await node.main.manage("cancel_signin", MINE)
    assert isinstance(refused.error, wire.NodeRevoked) and browser_signin.open and not browser_signin.task.done()
    node_peer._node(node.app).signins[MINE] = PAIR["id"], browser_signin
    assert (await node.main.manage("cancel_signin", MINE)).json["signin"]["reason"] == "cancelled"
    assert (await node.main.manage("cancel_signin", MINE)).json["ok"]  # nothing waits any more


async def test_the_kind_says_which_account_is_meant(node):
    give(use=[], manage=[WEB, CODED])
    assert ID_A.partition("-")[2] == CODE_A.partition("-")[2]
    for account, other in ((CODED, ID_A), (WEB, CODE_A)):
        assert (await node.main.manage("disable", account)).json["ok"]
        assert not accounts.load().find(account[1]).enabled and accounts.load().find(other).enabled
        assert (await node.main.manage("enable", account)).json["ok"] and accounts.load().find(account[1]).enabled
    for action in ("enable", "disable", "signin", "cancel_signin"):
        for kind, account in (("browser", CODE_A), ("code", ID_A)):
            body = {"v": 1, "op": "manage", "grant": store.granted(TOKEN).manage.rev, "action": action, "kind": kind, "account": account}
            assert (await node.main.ask(json.dumps({"node": body}).encode()).end()).status == 400
    # accounts.json takes no id twice, so two with one id are only made here.
    both = accounts.Accounts((browser_account(ID_A, "web", 9301),), (code_account(ID_A, "coder"),))
    assert [node_peer._account_of(both, kind, ID_A).label for kind in ("browser", "code")] == ["web", "coder"]
    assert SIGNINS.get(ID_A) is SIGNINS.get(CODE_A) is None


@pytest.mark.parametrize("action", ["signin", "disable"])
async def test_an_account_that_is_removed_meanwhile_is_not_taken_for_the_default_one(node, action, monkeypatch):
    give(use=[], manage=[WEB, MINE])
    check = store.check

    def removed(*args, **more):
        found = check(*args, **more)
        configure(*(a for a in accounts.load() if a.id != ID_A))
        return found

    monkeypatch.setattr(store, "check", removed)
    answer = await node.main.manage(action, WEB)
    assert isinstance(answer.error, wire.NodeUnavailable) and SIGNINS.get("default") is None


@pytest.fixture
async def spare(pc, code, quick, monkeypatch):  # noqa: F811
    """A computer whose Chromes really start (signin_fakes), with a web and a Qwen Code account that a main may manage."""
    monkeypatch.setattr(pair_network, "Listener", Listener)
    callbacks = list(store._callbacks)
    [web, coder] = configure(browser_account(ID_A, "work", pc.ports[0]), code_account(CODE_A, "coder"))
    accounts.check_login(web, SPARE)
    accounts.check_login(coder, "code@example.com")
    pair_store.mutate(lambda data: data.update(BIND, inbound=[PAIR, OTHER], outbound=[]))
    give(use=[], manage=[WEB, CODED])
    yield SimpleNamespace(pc=pc, code=code, main=Main(pc.app))
    await node_peer.close(pc.app)
    store._callbacks[:] = callbacks


@pytest.mark.parametrize("account", [WEB, CODED], ids=["browser", "code"])
async def test_a_sign_in_is_started_and_cancelled_and_the_main_gets_no_way_into_it(spare, account):
    kind, account_id = account
    begun = await spare.main.manage("signin", account)
    assert begun.json["ok"] and begun.json["signin"].keys() == {"state", "reason"}
    await until(lambda: SIGNINS.get(account_id).state == "waiting")
    status = await spare.main.ask(wire.status_request()).end()
    [shown] = [row["signin"] for row in status.json["accounts"] if row["id"] == account_id]
    assert shown == {"state": "waiting", "reason": None}
    for word in ("ABCD-1234", "http", "authorize", "Chrome window", "@"):
        assert word not in (begun.raw + status.raw).decode()
    here = next(row for row in (await spare.pc.http.get("/ui/api/accounts")).json()[kind] if row["id"] == account_id)["signin"]
    assert here["asked_by"] == PAIR["name"] and (kind == "browser" or here["code"] == "ABCD-1234")
    over = await spare.main.manage("cancel_signin", account)
    assert over.json["signin"]["reason"] == "cancelled"
    # One that somebody starts here is nobody else's.
    await change(spare.pc.http, "POST", f"/{account_id}/login", {})
    here = next(row for row in (await spare.pc.http.get("/ui/api/accounts")).json()[kind] if row["id"] == account_id)["signin"]
    assert "asked_by" not in here


async def test_a_code_sign_in_leaves_its_main_nothing_but_that_sign_in(spare):
    """It takes the confirmation of the old login away, and with that every grant of the account."""
    give(use=[CODED], manage=[WEB, CODED])
    give(OTHER["id"], use=[], manage=[CODED])
    use, other = store.granted(TOKEN).use.rev, Main(spare.pc.app, OTHER_TOKEN)
    await spare.main.manage("signin", CODED)
    await until(lambda: SIGNINS.get(CODE_A).state == "waiting")
    [row] = [row for row in (await spare.main.status()).accounts if row.id == CODE_A]
    assert (row.use, row.manage, row.signin) == (False, True, wire.SignInState("waiting"))
    assert (await other.status()).accounts == ()
    body = wire.code_request({"model": "code/qwen4-max", "messages": [HI], "stream": True}, turn=ID, grant=use, account=CODE_A, automatic=False)
    for refused in (await other.manage("cancel_signin", CODED), await spare.main.manage("disable", CODED),
                    await spare.main.manage("cancel_signin", CODED, rev=ID), await spare.main.ask(body, wire.CodeReply(stream=True)).end()):
        assert isinstance(refused.error, wire.NodeRevoked) and SIGNINS.waits(CODE_A)
    give(use=[], manage=[WEB])
    assert isinstance((await spare.main.manage("cancel_signin", CODED)).error, wire.NodeRevoked) and SIGNINS.waits(CODE_A)
    assert [row.id for row in (await spare.main.status()).accounts] == [ID_A]


async def test_a_code_sign_in_that_ran_out_can_be_asked_for_again(spare):
    for _ in range(2):
        assert (await spare.main.manage("signin", CODED)).json["ok"]
        await until(lambda: SIGNINS.get(CODE_A).state == "waiting")
        assert (await spare.main.manage("cancel_signin", CODED)).json["signin"]["reason"] == "cancelled"
    # One that somebody here began in the meantime is not this main's.
    await change(spare.pc.http, "POST", f"/{CODE_A}/login", {})
    for action in ("cancel_signin", "signin"):
        assert isinstance((await spare.main.manage(action, CODED)).error, wire.NodeRevoked) and SIGNINS.waits(CODE_A)
    assert [row.id for row in (await spare.main.status()).accounts] == [ID_A]


async def test_a_sign_in_needs_the_right_to_manage(spare):
    give(use=[WEB], manage=[])
    refused = await spare.main.manage("signin", WEB, rev=store.granted(TOKEN).use.rev)
    assert isinstance(refused.error, wire.NodeRevoked) and SIGNINS.get(ID_A) is None and spare.pc.computer.launched == []


def test_the_token_of_a_pair_shows_nowhere():
    who = node_peer.Peer(None, PAIR["id"], "Mac", TOKEN)
    assert TOKEN not in repr(who) and pairing._digest(TOKEN) == PAIR["digest"] and NONE == dict.fromkeys(store.RIGHTS)
