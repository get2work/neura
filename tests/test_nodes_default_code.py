"""The default Qwen Code login for turns of paired devices (account_runtime.SharedCode): the real login, route and gateway client over
code_fakes.FakeQwenCode. The default Chrome is a fake of the transport's two questions about its login."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from aiohttp import web

from code_fakes import FakeQwenCode
from qwen_proxy import account_runtime, accounts, usage
from qwen_proxy.account_runtime import DEFAULT_CODE, RUNTIMES
from qwen_proxy.code import router
from qwen_proxy.code.backend import CodeBackend
from qwen_proxy.code.router import Route, fresh_pct
from qwen_proxy.nodes.wire import NodeUnverified

ME, OTHER = "me@example.com", "other@example.com"
BODY = {"model": "qwen4-max", "messages": [{"role": "user", "content": "Hi"}]}


@pytest.fixture
async def qwen(monkeypatch):
    """``sign_in(email)``: another login is saved, as by `neura code login`. ``email``: whose a renewed token is; None: Qwen does not
    say. ``during``: called while Qwen is asked."""
    fake = FakeQwenCode()
    await fake.start()
    route = fake.route()
    monkeypatch.setattr(router, "CODE", route)
    fake.email, fake.owners, fake.during = ME, {}, None

    def sign_in(email: str | None) -> str:
        fake.email = email
        token = fake.log_in(route.auth).access_token
        fake.owners[token] = email
        return token

    async def userinfo(request, record):
        token = fake.bearer(record)
        if token not in fake.access:
            return web.json_response({"error": "invalid_token"}, status=401)
        during, fake.during = fake.during, None
        if during is not None:
            during()
        email = fake.owners.get(token, fake.email)
        if email is None:
            return web.json_response({"error": "busy"}, status=503)
        return web.json_response({"email": email, "member_type": "pro"})

    fake._userinfo, fake.sign_in, fake.code = userinfo, sign_in, RUNTIMES.shared_code
    yield fake
    await route.close()
    await fake.close()


def asked(qwen) -> int:
    return sum(r["path"].endswith("/userinfo") for r in qwen.requests)


def posts(qwen) -> list[str]:
    return [qwen.bearer(r) for r in qwen.requests if r["path"].endswith("/chat/completions")]


async def post(qwen, email: str = ME) -> int:
    """One message of a turn that was granted for ``email``'s login."""
    backend = CodeBackend(qwen.code.auth_for(accounts.code_fingerprint(email)), base=router.CODE.backend.base)
    try:
        response = await backend._post(BODY, stream=False)
        response.release()
        return response.status
    finally:
        await backend.close()


# -- whose it is ---------------------------------------------------------------------------------------------


async def test_a_turn_of_this_computer_asks_nobody(qwen):
    qwen.sign_in(ME)
    body = {**BODY, "model": "code/qwen4-max", "stream": False}
    await DEFAULT_CODE.route.run(body, Route("code", "test", "qwen4-max", explicit=True))
    assert len(posts(qwen)) == 1 and asked(qwen) == 0
    assert DEFAULT_CODE.route is router.CODE and router.CODE.web is account_runtime.DEFAULT_WEB
    assert accounts.confirmed_login(accounts.CODE_LOGIN) is None


async def test_it_is_asked_once_for_each_token(qwen):
    await qwen.code.confirm()
    assert not qwen.code.confirmed and qwen.code.problem is None and asked(qwen) == 0  # nobody is signed in
    qwen.sign_in(ME)
    for _ in range(3):
        await qwen.code.confirm()
    assert asked(qwen) == 1 and qwen.code.login == accounts.confirmed_login(accounts.CODE_LOGIN) == accounts.code_fingerprint(ME)
    await router.CODE.auth.refresh()
    assert not qwen.code.confirmed and qwen.code.login is None                         # a new token is nobody's until Qwen says so
    await qwen.code.confirm()
    assert qwen.code.confirmed and asked(qwen) == 2


async def test_qwen_says_nothing(qwen, monkeypatch, caplog):
    qwen.sign_in(ME)
    await qwen.code.confirm()
    qwen.sign_in(None)
    for _ in range(3):
        await qwen.code.confirm()
    assert not qwen.code.confirmed and qwen.code.problem == "failed" and asked(qwen) == 2 and ME not in caplog.text
    assert accounts.confirmed_login(accounts.CODE_LOGIN) == accounts.code_fingerprint(ME)  # so a grant is not lost by a bad minute
    monkeypatch.setattr(account_runtime.time, "monotonic", lambda now=time.monotonic(): now + account_runtime.CONFIRM_AGAIN + 1)
    qwen.owners[router.CODE.auth.load().access_token] = OTHER
    await qwen.code.confirm()
    assert qwen.code.login == accounts.code_fingerprint(OTHER) and qwen.code.problem is None
    qwen.sign_in("")
    assert qwen.code.problem is None                                                  # nobody asked for this one yet
    await qwen.code.confirm()
    assert not qwen.code.confirmed and qwen.code.problem == "silent"


async def test_an_answer_that_came_while_the_login_was_replaced_counts_for_neither(qwen):
    qwen.sign_in(ME)
    qwen.during = lambda: qwen.sign_in(OTHER)
    await qwen.code.confirm()
    assert asked(qwen) == 2 and qwen.code.login == accounts.code_fingerprint(OTHER)


async def test_a_login_that_cannot_be_remembered_is_not_confirmed(qwen, monkeypatch):
    def fails(*args, **more):
        raise OSError("full")

    qwen.sign_in(ME)
    monkeypatch.setattr(accounts, "_keep_login", fails)
    await qwen.code.confirm()
    assert not qwen.code.confirmed and qwen.code.problem == "unsaved"


# -- what is sent --------------------------------------------------------------------------------------------


async def test_only_the_login_that_was_granted_is_sent(qwen):
    token = qwen.sign_in(ME)
    assert await post(qwen) == 200 and posts(qwen) == [token]
    qwen.sign_in(OTHER)
    with pytest.raises(NodeUnverified):
        await post(qwen)
    qwen.sign_in(None)
    with pytest.raises(NodeUnverified):
        await post(qwen)
    assert posts(qwen) == [token]


@pytest.mark.parametrize("then", [ME, OTHER, None])
async def test_the_token_of_a_renewal_after_a_401_is_confirmed_too(qwen, then):
    token = qwen.sign_in(ME)
    await qwen.code.confirm()
    qwen.access.discard(token)
    qwen.email = then                                                                  # whose the new one is
    if then == ME:
        assert await post(qwen) == 200 and len(posts(qwen)) == 2
        return
    with pytest.raises(NodeUnverified):
        await post(qwen)
    assert posts(qwen) == [token]


# -- the weekly limit -----------------------------------------------------------------------------------------


class Chrome:
    """The default account's transport: who is signed in, as known in the page (``known``) and as Qwen says (``email``)."""

    def __init__(self, email: str | None, *, known: bool = True) -> None:
        self.email, self.known, self.during, self.asked = email, known, None, 0

    async def known_owner(self):
        return accounts._fingerprint("default", self.email) if self.known and self.email else None

    async def shared_owner(self):
        self.asked, self.known = self.asked + 1, True
        return accounts._fingerprint("default", self.email or "nobody@example.com")


@pytest.fixture
def week(monkeypatch):
    """What Qwen's usage page says of the login in the Chrome: 40 % left. The default account's own record says 77."""
    reads = []

    async def read(self, transport, token=None, *, refresh=False):
        assert token is None and refresh
        reads.append(transport.email)
        if transport.during is not None:
            await transport.during()
        self.parts, self.read_at = {"agent": {"remaining_percent": 40}}, self._clock()     # the answer comes after what happened
        self.parts_at = {"agent": self._clock()}

    monkeypatch.setattr(usage.UsageState, "read", read)
    usage.USAGE.parts, usage.USAGE.parts_at = {"agent": {"remaining_percent": 77}}, {"agent": usage.USAGE._clock()}
    return reads


def left(qwen) -> float | None:
    return fresh_pct(qwen.code.route.web.usage)


@pytest.mark.parametrize("known", [True, False])
async def test_the_weekly_limit_is_read_with_the_same_login(qwen, week, known):
    qwen.sign_in(ME)
    chrome = Chrome(ME, known=known)
    await qwen.code.read_weekly(chrome)
    assert left(qwen) is None and week == []                                          # not confirmed yet
    await qwen.code.confirm()
    assert left(qwen) is None                                                         # and never what the default account has
    for _ in range(3):
        await qwen.code.read_weekly(chrome)
    assert left(qwen) == 40 and week == [ME] and chrome.asked == (not known)
    assert fresh_pct(usage.USAGE) == 77 and fresh_pct(router.CODE.web.usage) == 77     # turns of this computer see what they saw
    await router.CODE.auth.refresh()
    assert left(qwen) is None
    await qwen.code.confirm()
    assert left(qwen) == 40


@pytest.mark.parametrize("email", [OTHER, None])
@pytest.mark.parametrize("known", [True, False])
async def test_the_weekly_limit_of_another_login_is_unknown(qwen, week, email, known):
    qwen.sign_in(ME)
    await qwen.code.confirm()
    await qwen.code.read_weekly(Chrome(email, known=known))
    await qwen.code.read_weekly(SimpleNamespace())                                     # no Chrome, an API key
    assert left(qwen) is None and week == []


async def test_a_weekly_limit_goes_with_the_login_it_was_read_for(qwen, week):
    qwen.sign_in(ME)
    await qwen.code.confirm()
    chrome = Chrome(ME)

    async def in_the_chrome() -> None:
        chrome.email = OTHER

    async def in_qwen_code() -> None:
        qwen.sign_in(OTHER)
        await qwen.code.confirm()

    chrome.during = in_the_chrome                                                      # another login came during the reading
    await qwen.code.read_weekly(chrome)
    assert left(qwen) is None
    chrome.email, chrome.during = ME, None
    await qwen.code.read_weekly(chrome)
    assert left(qwen) == 40
    chrome.email = OTHER                                                               # or after it
    await qwen.code.read_weekly(chrome)
    assert left(qwen) is None
    chrome.email = ME
    await qwen.code.read_weekly(chrome)
    assert left(qwen) == 40
    qwen.sign_in(OTHER)
    await qwen.code.confirm()
    assert left(qwen) is None
    qwen.sign_in(ME)
    await qwen.code.confirm()
    chrome.during = in_qwen_code
    await qwen.code.read_weekly(chrome)
    assert left(qwen) is None
