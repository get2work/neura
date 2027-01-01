"""Grants of accounts to paired devices, and the main's list of them: real files, no device, no Qwen."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest

from account_fakes import CODE_A, ID_A, ID_B, browser_account, code_account, configure
from qwen_proxy import accounts
from qwen_proxy.errors import AccountDisabled, InvalidRequest
from qwen_proxy.local import pair_store
from qwen_proxy.mcp import config as mcp
from qwen_proxy.nodes import store, wire
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.settings import config_dir
from test_neura_pair_store import BIND, inbound, outbound

PAIR, OTHER = inbound(0), inbound(1)
TOKEN, OTHER_TOKEN = (hashlib.sha256(f"in:{n}".encode()).hexdigest() for n in (0, 1))
WEB, DEFAULT, CODED = ("browser", ID_A), ("browser", "default"), ("code", CODE_A)
PLAIN = ("code", "default")
NONE = dict.fromkeys(store.RIGHTS)
EMAILS = {ID_A: "work@example.com", CODE_A: "code@example.com"}
WORK, CODE = browser_account(ID_A, "Work", 23456), code_account(CODE_A, "Coder")


def servers(**entries) -> None:
    path = mcp.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": entries}), encoding="utf-8")


FILES, SEARCH = {"command": "files-server", "args": ["--ro"]}, {"url": "https://mcp.example.com/x"}


@pytest.fixture(autouse=True)
def device():
    """Two paired devices, a web and a Qwen Code account with confirmed logins, two MCP servers."""
    config_dir().mkdir(parents=True, exist_ok=True)
    pair_store.mutate(lambda data: data.update(BIND, inbound=[PAIR, OTHER], outbound=[outbound()]))
    configure(WORK, CODE)
    accounts.check_login(WORK, EMAILS[ID_A])
    accounts.check_login(CODE, EMAILS[CODE_A])
    accounts.note_default_login("me@example.com")
    servers(files=FILES, search=SEARCH)
    callbacks = list(store._callbacks)
    yield
    store._callbacks[:] = callbacks


def path(name="node-grants.json"):
    return config_dir() / "local-pairing" / name


def give(pair=PAIR["id"], *, use=(WEB,), manage=(), tools=(), expected=None, **more) -> store.Grant:
    if expected is None:
        old = store.grants(pair)
        expected = old.expected if old else NONE
    return store.set_grant(pair, use=use, manage=manage, tools=tools, expected=expected, **more)


def refused(*args, **more) -> None:
    with pytest.raises(wire.NodeRevoked) as error:
        store.check(*args, **more)
    assert error.value.__context__ is None and str(error.value) == "the account is not granted to this device"


def test_a_grant_is_for_one_account_of_one_device():
    found = give(use=[WEB], manage=[CODED])
    assert found == store.grants(PAIR["id"]) == store.granted(TOKEN)
    assert found.use.items == (WEB,) and found.manage.items == (CODED,) and found.tools.items == ()
    assert found.use.live == found.use.rev and found.tools.live is None and found.tools.rev
    allowed = store.check(TOKEN, "use", *WEB, found.use.rev)
    assert (allowed.pair, allowed.pair_name, allowed.kind, allowed.id, allowed.server) == (PAIR["id"], PAIR["name"], *WEB, None)
    assert allowed.identity == accounts.confirmed_login(ID_A)
    assert allowed.identity not in repr(allowed) and PAIR["digest"] not in repr(allowed)
    store.check(TOKEN, "manage", *CODED, found.manage.rev)
    for args in ((OTHER_TOKEN, "use", *WEB, found.use.rev), (TOKEN, "use", *DEFAULT, found.use.rev), (TOKEN, "use", *CODED, found.use.rev),
                 (TOKEN, "manage", *WEB, found.manage.rev), (TOKEN, "use", *WEB, found.manage.rev), (TOKEN, "manage", *CODED, found.use.rev),
                 (TOKEN, "all", *WEB, found.use.rev), (TOKEN, "use", "code", ID_A, found.use.rev), (TOKEN, "use", "browser", "Work", found.use.rev),
                 (TOKEN, "use", "browser", store.member_id(PAIR["id"], *WEB), found.use.rev), (TOKEN, "use", *WEB, "0" * 32),
                 (TOKEN, "use", *WEB, None), (TOKEN, "use", *WEB, ""), ("", "use", *WEB, found.use.rev), (None, "use", *WEB, found.use.rev),
                 (PAIR["digest"], "use", *WEB, found.use.rev), (outbound()["token"], "use", *WEB, found.use.rev)):
        refused(*args)
    assert store.grants(OTHER["id"]) is None and store.granted(OTHER_TOKEN) is None


def test_default_accounts_of_the_two_kinds_are_not_one():
    found = give(use=[DEFAULT])
    assert store.check(TOKEN, "use", *DEFAULT, found.use.rev).kind == "browser"
    refused(TOKEN, "use", "code", "default", found.use.rev)
    assert store.login_of("code", "default") is None                                  # nobody asked whose that login is
    with pytest.raises(ProviderError) as error:
        give(use=[DEFAULT, PLAIN])
    assert error.value.http_status == 409 and store.grants(PAIR["id"]) == found
    accounts.note_code_login("me@example.com")
    assert store.login_of(*PLAIN) != store.login_of(*DEFAULT) == accounts.confirmed_login("default")
    refused(TOKEN, "use", *PLAIN, found.use.rev)


def test_the_default_qwen_code_login_is_granted_for_one_login_and_only_to_use():
    accounts.note_code_login("Coder@example.com ")
    accounts.note_code_login("coder@example.com")
    found = give(use=[PLAIN])
    running = store.check(TOKEN, "use", *PLAIN, found.use.rev)
    assert running.identity == accounts.code_fingerprint("coder@example.com")
    assert "example" not in path().read_text() and not store.grants(PAIR["id"]).use.void
    accounts.note_code_login("other@example.com")
    refused(TOKEN, "use", *PLAIN, found.use.rev)
    with pytest.raises(wire.NodeRevoked):
        store.still(running)
    assert store.granted(TOKEN).use == store.Right(found.use.rev, (), (PLAIN,))
    # Under that id only the browser account can be managed, and a grant for the one must never reach the other.
    with pytest.raises(ProviderError) as error:
        give(use=[PLAIN], manage=[PLAIN])
    assert error.value.http_status == 409 and "not managed" in error.value.message
    data = json.loads(path().read_text())
    entry = data["grants"][PAIR["id"]]
    entry["manage"]["accounts"] = [{"kind": "code", "id": "default", "identity": store.login_of(*PLAIN), "since": "a" * 32}]
    path().write_text(json.dumps(data))
    refused(TOKEN, "manage", *PLAIN, entry["manage"]["rev"])


@pytest.mark.parametrize("flags", [{}, {"allow_inference": True, "allow_management": True, "allow_automatic": True}])
def test_old_pairs_and_old_shares_grant_nothing(flags):
    share = {"account": ID_A, "identity": accounts.confirmed_login(ID_A), "grant": "e" * 32}
    tools = {"revision": "f" * 32, "tools": [{"server": "files", "tool": "read", "stamp": "0" * 64}]}
    pair_store.mutate(lambda data: data.update(inbound=[{**PAIR, **flags, "qwen": share, "mcp": tools}]))
    assert store.granted(TOKEN) is None and store.grants(PAIR["id"]) is None
    for right in store.RIGHTS:
        for rev in (share["grant"], tools["revision"], "0" * 32):
            refused(TOKEN, right, *WEB, rev, server="files" if right == "tools" else None)
    assert not path().exists()


def test_nothing_is_written_to_look():
    path("pairs.json").unlink()
    path("pairs.lock").unlink()
    path().parent.rmdir()
    assert store.granted(TOKEN) is None and store.grants(PAIR["id"]) is None and store.config() == store.NodesConfig()
    refused(TOKEN, "use", *WEB, "0" * 32)
    assert not path().parent.exists()


# ---------------------------------------------------------------------------
# Revisions


def test_each_change_is_a_new_revision_and_an_old_one_loses():
    first = give(expected=NONE)
    for stale in (NONE, {**first.expected, "use": "0" * 32}, {**first.expected, "tools": None}, {**first.expected, "manage": "0" * 32}):
        with pytest.raises(ProviderError) as error:
            give(use=[WEB, CODED], expected=stale)
        assert error.value.http_status == 409
    assert store.grants(PAIR["id"]) == first
    second = give(use=[WEB, CODED], expected=first.expected)
    assert second.use.rev != first.use.rev and second.manage.rev == first.manage.rev
    refused(TOKEN, "use", *WEB, first.use.rev)
    third = give(use=[], expected=second.expected)
    assert third.use == store.Right(third.use.rev) and third.use.rev not in (None, first.use.rev, second.use.rev)
    # A late click on what the page showed at the very first must not bring it back.
    for late in (NONE, first.expected, second.expected):
        with pytest.raises(ProviderError):
            give(expected=late)
    fourth = give(expected=third.expected)
    assert len({first.use.rev, second.use.rev, third.use.rev, fourth.use.rev}) == 4
    assert give(expected=fourth.expected) == fourth  # nothing changed


def test_of_many_changes_at_once_one_wins():
    start, results = threading.Barrier(6), []

    def change(account):
        start.wait()
        try:
            results.append(give(use=[account], expected=NONE))
        except ProviderError as exc:
            results.append(exc.http_status)

    threads = [threading.Thread(target=change, args=((WEB, CODED, DEFAULT)[n % 3],)) for n in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert sorted(map(str, (r for r in results if r == 409))) == ["409"] * 5 and len(results) == 6
    [won] = [r for r in results if r != 409]
    assert store.grants(PAIR["id"]) == won


def test_a_change_waits_for_no_reader():
    """Windows neither replaces a file that is read nor opens one that is replaced."""
    found, stop, problems = give(), threading.Event(), []

    def read():
        while not stop.is_set():
            try:
                store.check(TOKEN, "use", *WEB, store.grants(PAIR["id"]).use.rev)
            except wire.NodeRevoked:
                pass  # it changed between the two
            except Exception as exc:
                problems.append(exc)

    threads = [threading.Thread(target=read) for _ in range(3)]
    for thread in threads:
        thread.start()
    try:
        for n in range(10):
            found = give(use=[WEB, CODED] if n % 2 else [WEB], manage=[WEB] if n % 3 else [], expected=found.expected)
    finally:
        stop.set()
        for thread in threads:
            thread.join(60)
    assert not problems and store.grants(PAIR["id"]) == found


def test_what_is_running_goes_on_when_something_else_is_granted():
    first = give()
    running = store.check(TOKEN, "use", *WEB, first.use.rev)
    second = give(use=[CODED, WEB], manage=[WEB])
    store.still(running)
    assert store.check(TOKEN, "use", *WEB, second.use.rev) == running
    give(use=[CODED])
    with pytest.raises(wire.NodeRevoked):
        store.still(running)
    give(use=[CODED, WEB])
    with pytest.raises(wire.NodeRevoked):
        store.still(running)  # granted again is not granted all the time


# ---------------------------------------------------------------------------
# What voids a grant


def test_another_login_voids_it_until_it_is_granted_again():
    found = give(use=[WEB, DEFAULT], manage=[WEB], tools=["files"])
    running = store.check(TOKEN, "use", *DEFAULT, found.use.rev)
    accounts.note_default_login("somebody.else@example.com")
    refused(TOKEN, "use", *DEFAULT, found.use.rev)
    with pytest.raises(wire.NodeRevoked):
        store.still(running)
    now = store.granted(TOKEN)
    assert now.use.items == (WEB,) and now.use.void == (DEFAULT,) and now.use.rev == found.use.rev
    store.check(TOKEN, "use", *WEB, found.use.rev)  # the other account keeps its own
    again = give(use=[WEB, DEFAULT], manage=[WEB], tools=["files"])
    assert again.use.void == () and again.use.rev != found.use.rev and again.manage.rev == found.manage.rev
    store.check(TOKEN, "use", *DEFAULT, again.use.rev)
    with pytest.raises(wire.NodeRevoked):
        store.still(running)


@pytest.mark.parametrize("account", [WEB, CODED])
def test_an_unconfirmed_login_voids_it(account):
    found = give(use=[account], manage=[account])
    accounts.mark_unverified(account[1])
    for right in ("use", "manage"):
        refused(TOKEN, right, *account, found.use.rev if right == "use" else found.manage.rev)
    login = accounts._login_file(account[1])
    login.write_text("{", encoding="utf-8")
    refused(TOKEN, "use", *account, found.use.rev)
    assert store.login_of(*account) is None


def test_a_login_that_changed_while_the_person_looked():
    seen = {WEB: store.login_of(*WEB)}
    accounts._keep_login(ID_A, "1" * 64)
    with pytest.raises(ProviderError) as error:
        give(logins=seen)
    assert error.value.http_status == 409 and store.grants(PAIR["id"]) is None
    with pytest.raises(ProviderError):
        give(logins={})
    give(logins={WEB: "1" * 64})


def test_a_removed_account_and_unreadable_accounts():
    found = give(use=[WEB, CODED], manage=[WEB])
    configure(CODE)
    refused(TOKEN, "use", *WEB, found.use.rev)
    refused(TOKEN, "manage", *WEB, found.manage.rev)
    store.check(TOKEN, "use", *CODED, found.use.rev)
    accounts.accounts_path().write_text("{", encoding="utf-8")
    accounts._cache = None
    refused(TOKEN, "use", *CODED, found.use.rev)
    assert store.granted(TOKEN).use.void == (WEB, CODED)
    # Taking away needs none of that, one account or all.
    assert give(use=[CODED]).use.void == (CODED,)
    assert give(use=[]).use == store.Right(store.grants(PAIR["id"]).use.rev)


def test_a_disabled_account_can_only_be_managed():
    found = give(use=[WEB], manage=[WEB], tools=["files"])
    configure(browser_account(ID_A, "Work", 23456, enabled=False), CODE)
    for right, server in (("use", None), ("tools", "files")):
        with pytest.raises(AccountDisabled) as error:
            store.check(TOKEN, right, *WEB, getattr(found, right).rev, server=server)
        assert not isinstance(error.value, wire.NodeRevoked)
    store.check(TOKEN, "manage", *WEB, found.manage.rev)
    refused(OTHER_TOKEN, "use", *WEB, found.use.rev)  # who was granted nothing does not hear that


def test_a_new_or_replaced_pairing_has_nothing():
    found = give(use=[WEB], manage=[WEB], tools=["files"])
    token = hashlib.sha256(b"in:9").hexdigest()
    again = {**PAIR, "digest": inbound(9)["digest"]}
    pair_store.mutate(lambda data: data.update(inbound=[again, OTHER]))
    for sender in (TOKEN, token):
        for right in store.RIGHTS:
            refused(sender, right, *WEB, getattr(found, right).rev, server="files" if right == "tools" else None)
    assert store.grants(PAIR["id"]) is None and store.granted(token) is None
    with pytest.raises(ProviderError):
        give(expected=found.expected)
    assert give(expected=NONE).use.rev != found.use.rev


def test_a_removed_pairing_leaves_nothing_behind():
    found = give()
    running = store.check(TOKEN, "use", *WEB, found.use.rev)
    pair_store.mutate(lambda data: data["inbound"].remove(PAIR))
    refused(TOKEN, "use", *WEB, found.use.rev)
    with pytest.raises(wire.NodeRevoked):
        store.still(running)
    with pytest.raises(ProviderError):
        give(expected=found.expected)
    give(OTHER["id"])
    assert json.loads(path().read_text())["grants"].keys() == {OTHER["id"]}


# ---------------------------------------------------------------------------
# Tools


def test_tools_are_named_one_by_one():
    found = give(use=[WEB, CODED], tools=["files"])
    assert found.tools.items == ("files",)
    allowed = store.check(TOKEN, "tools", *WEB, found.tools.rev, server="files")
    assert (allowed.right, allowed.server, allowed.id) == ("tools", "files", ID_A)
    store.check(TOKEN, "tools", *CODED, found.tools.rev, server="files")
    for args, server in (((TOKEN, "tools", *WEB, found.tools.rev), "search"), ((TOKEN, "tools", *WEB, found.tools.rev), None),
                         ((TOKEN, "tools", *WEB, found.tools.rev), "*"), ((TOKEN, "tools", *WEB, found.tools.rev), "all"),
                         ((TOKEN, "tools", *DEFAULT, found.tools.rev), "files"), ((TOKEN, "tools", *WEB, found.use.rev), "files"),
                         ((TOKEN, "use", *WEB, found.use.rev), "files"), ((OTHER_TOKEN, "tools", *WEB, found.tools.rev), "files")):
        refused(*args, server=server)
    for bad in (["*x"], [""], ["files", "files"], [None], ["a/b"]):
        with pytest.raises(InvalidRequest):
            give(tools=bad)
    for unknown in ("all", "nope"):
        with pytest.raises(ProviderError) as error:
            give(tools=["files", unknown])
        assert error.value.http_status == 409
    assert store.grants(PAIR["id"]) == found


def test_tools_are_off_and_have_a_revision_of_their_own():
    first = give(use=[WEB], manage=[WEB])
    assert first.tools.items == () and first.tools.live is None
    second = give(use=[WEB], manage=[WEB], tools=["files"])
    assert second.tools.rev != first.tools.rev and (second.use, second.manage) == (first.use, first.manage)
    running = store.check(TOKEN, "tools", *WEB, second.tools.rev, server="files")
    third = give(use=[WEB], manage=[WEB], tools=["search", "files"])
    store.still(running)
    fourth = give(use=[WEB], manage=[WEB], tools=["search"])
    assert len({r.tools.rev for r in (first, second, third, fourth)}) == 4
    with pytest.raises(wire.NodeRevoked):
        store.still(running)


def test_a_server_that_is_removed_switched_off_or_another_one_gives_nothing():
    found = give(tools=["files", "search"])
    changes = [
        dict(search=SEARCH), dict(files={**FILES, "disabled": True}, search=SEARCH), dict(files={**FILES, "args": []}, search=SEARCH),
        dict(files={"command": "other"}, search=SEARCH), dict(files={"command": "neura", "args": ["mcp"]}, search=SEARCH),
        dict(files={"command": 5}, search=SEARCH),
    ]
    for change in changes:
        servers(**change)
        refused(TOKEN, "tools", *WEB, found.tools.rev, server="files")
        assert store.granted(TOKEN).tools == store.Right(found.tools.rev, ("search",), ("files",))
        store.check(TOKEN, "tools", *WEB, found.tools.rev, server="search")
    for text in ("", "{", '{"mcpServers": []}', '{"mcpServers": {"files": %s, "files": %s}}' % ((json.dumps(FILES),) * 2)):
        mcp.config_path().write_text(text, encoding="utf-8")
        refused(TOKEN, "tools", *WEB, found.tools.rev, server="files")
        assert store.granted(TOKEN).tools.live is None
    mcp.config_path().unlink()
    refused(TOKEN, "tools", *WEB, found.tools.rev, server="files")
    store.check(TOKEN, "use", *WEB, found.use.rev)
    servers(files={**FILES, "env": {"KEY": "rotated"}, "autoApprove": ["read"]})
    store.check(TOKEN, "tools", *WEB, found.tools.rev, server="files")


UNSET = {"command": "${NOT_SET_HERE}", "args": ["${NOR_THIS}"], "env": {"KEY": "${NOR_THAT}"}}


def test_many_checks_log_nothing_of_variables_that_are_not_set(caplog):
    caplog.set_level(logging.DEBUG)
    servers(files=UNSET, search={"url": "https://${NO_HOST}/x", "headers": {"A": "${NO_TOKEN}"}})
    found = give(tools=["files", "search"])
    running = store.check(TOKEN, "tools", *WEB, found.tools.rev, server="files")
    for _ in range(5):
        store.still(running)
        store.check(TOKEN, "tools", *WEB, found.tools.rev, server="search")
        assert store.granted(TOKEN).tools.items == ("files", "search")
    assert caplog.records == []
    mcp.expand_vars(mcp.entry_from_json("files", UNSET))                              # where a server is started it is said
    assert [name in caplog.text for name in ("NOT_SET_HERE", "NOR_THIS", "NOR_THAT")] == [True] * 3


@pytest.mark.parametrize("after", [{"command": "filez-server", "args": ["--ro"]}, {**FILES, "disabled": True}, None])
def test_a_server_that_changed_within_one_tick_gives_nothing_at_the_next_check(after):
    """The file has the time and the length it had: only its text tells."""
    file = mcp.config_path()

    def write(entry) -> None:
        text = json.dumps({"mcpServers": {} if entry is None else {"files": entry}})
        file.write_text(text.ljust(200), encoding="utf-8")
        os.utime(file, ns=(10**18, 10**18))

    write(FILES)
    was = file.stat()
    found = give(tools=["files"])
    running = store.check(TOKEN, "tools", *WEB, found.tools.rev, server="files")
    write(after)
    assert (file.stat().st_mtime_ns, file.stat().st_size) == (was.st_mtime_ns, was.st_size)
    with pytest.raises(wire.NodeRevoked):
        store.still(running)
    refused(TOKEN, "tools", *WEB, found.tools.rev, server="files")
    assert store.granted(TOKEN).tools.live is None
    write(FILES)
    store.still(running)


@pytest.mark.parametrize("error", [PermissionError, OSError, UnicodeDecodeError])
def test_a_list_of_servers_that_cannot_be_read_gives_nothing(error, monkeypatch):
    found = give(tools=["files"])
    running = store.check(TOKEN, "tools", *WEB, found.tools.rev, server="files")
    real, file = Path.read_text, mcp.config_path()

    def read_text(self, *args, **more):
        if self == file:
            raise error("utf-8", b"x", 0, 1, "bad") if error is UnicodeDecodeError else error("no")
        return real(self, *args, **more)

    with monkeypatch.context() as broken:
        broken.setattr(Path, "read_text", read_text)
        with pytest.raises(wire.NodeRevoked):
            store.still(running)
        refused(TOKEN, "tools", *WEB, found.tools.rev, server="files")
        assert store.granted(TOKEN).tools.live is None
    store.still(running)


@pytest.mark.parametrize("text", ["${SET}", "${SET:-x}", "a${NOT_SET_HERE:-b}c", "${NOT_SET_HERE:-}", "${NOT_SET_HERE}", "${EMPTY:-x}", "$SET", "${SET}${SET}"])
def test_variables_are_filled_in_as_where_a_server_is_started(text, monkeypatch):
    monkeypatch.setenv("SET", "neura")
    monkeypatch.setenv("EMPTY", "")
    seen = []
    monkeypatch.setattr(mcp, "self_reason", lambda run: seen.append((run.command, run.args, run.url)))
    entry = mcp.ServerEntry("x", "stdio", command=text, args=[text, "y"], url=text)
    store._is_neura(entry)
    run = mcp.expand_vars(entry)
    assert seen == [(run.command, run.args, run.url)]


@pytest.mark.parametrize("entry", [
    {"command": "neura", "args": ["mcp"]}, {"command": "run", "args": ["${NOT_SET_HERE:-neura-mcp}"]}, {"url": "http://${NOT_SET_HERE:-127.0.0.1}:8090/mcp"}, {"command": "${NOT_SET_HERE:-qwen-proxy}", "args": ["mcp"]}, {"command": "uvx", "args": ["neura-mcp"]},
    {"command": "python", "args": ["-m", "qwen_proxy.mcp.server"]}, {"url": "http://127.0.0.1:8090/mcp"},
])
def test_neura_is_no_server_of_its_own(entry):
    servers(files=FILES, me=entry)
    with pytest.raises(ProviderError) as error:
        give(tools=["files", "me"])
    assert error.value.http_status == 409
    assert give(tools=["files"]).tools.items == ("files",)


def test_tools_end_with_use():
    found = give(use=[WEB, CODED], tools=["files"])
    accounts._keep_login(ID_A, "1" * 64)
    refused(TOKEN, "tools", *WEB, found.tools.rev, server="files")
    store.check(TOKEN, "tools", *CODED, found.tools.rev, server="files")
    accounts._keep_login(CODE_A, "2" * 64)
    refused(TOKEN, "tools", *CODED, found.tools.rev, server="files")
    now = store.granted(TOKEN)
    assert now.use.live is now.tools.live is None and now.tools.void == ("files",)
    ended = give(use=[], tools=["files"])
    assert ended.tools == store.Right(ended.tools.rev) and ended.tools.rev != found.tools.rev
    back = give(use=[WEB])
    assert back.tools.items == () and back.tools.void == ()  # they do not come back by themselves


# ---------------------------------------------------------------------------
# The file


def damage(change) -> bytes:
    data = json.loads(path().read_text())
    entry = data["grants"][PAIR["id"]]
    change(data, entry)
    return json.dumps(data).encode()


DAMAGED = {
    "newer": lambda d, e: d.update(v=2), "no version": lambda d, e: d.pop("v"), "true": lambda d, e: d.update(v=True),
    "extra": lambda d, e: d.update(all=True), "entry": lambda d, e: e.update(note="x"), "right": lambda d, e: e["use"].update(all=True),
    "account": lambda d, e: e["use"]["accounts"][0].update(label="x"), "no login": lambda d, e: e["use"]["accounts"][0].pop("identity"),
    "null login": lambda d, e: e["use"]["accounts"][0].update(identity=None), "id": lambda d, e: e["use"]["accounts"][0].update(id="*"),
    "kind": lambda d, e: e["use"]["accounts"][0].update(kind="any"), "twice": lambda d, e: e["use"]["accounts"].append(e["use"]["accounts"][0]),
    "rev": lambda d, e: e["use"].update(rev=None), "no tools": lambda d, e: e.pop("tools"), "digest": lambda d, e: e.update(digest="x"),
    "server": lambda d, e: e["tools"]["servers"][0].update(tools=["x"]), "any server": lambda d, e: e["tools"]["servers"][0].update(name="*"),
    "tools without use": lambda d, e: e["use"].update(accounts=[]), "pair": lambda d, e: d["grants"].update({"*": e}),
    "list": lambda d, e: d.update(grants=[]),
}


@pytest.mark.parametrize("name", [*DAMAGED, "empty", "cut", "bytes", "duplicate", "huge", "deep"])
def test_a_damaged_or_newer_file_is_no_access_and_stays_as_it_is(name):
    found = give(use=[WEB], manage=[WEB], tools=["files"])
    good = path().read_bytes()
    raw = damage(DAMAGED[name]) if name in DAMAGED else {
        "empty": b"", "cut": good[:-9], "bytes": b"\xff" + good, "duplicate": b'{"v": 1, ' + good[1:],
        "huge": b" " * store._LIMIT + good, "deep": b"[" * 100_000}[name]
    path().write_bytes(raw)
    for right in store.RIGHTS:
        refused(TOKEN, right, *WEB, getattr(found, right).rev, server="files" if right == "tools" else None)
    assert store.granted(TOKEN) is None
    for change in (lambda: store.grants(PAIR["id"]), lambda: give(expected=found.expected), lambda: give(expected=NONE)):
        with pytest.raises(ProviderError) as error:
            change()
        assert error.value.http_status == 503 and error.value.__context__ is None
    assert path().read_bytes() == raw
    path().write_bytes(good)
    store.check(TOKEN, "use", *WEB, found.use.rev)


def test_damaged_pairs_are_no_access():
    found = give()
    path("pairs.json").write_bytes(b"{}")
    refused(TOKEN, "use", *WEB, found.use.rev)
    assert store.granted(TOKEN) is None


def test_a_file_others_can_reach_is_no_access():
    found = give()
    os.link(path(), path("alias"))
    refused(TOKEN, "use", *WEB, found.use.rev)


def test_the_file_holds_no_secret():
    servers(files={"command": "files-server", "args": ["--token", "SECRET-ARG"], "env": {"KEY": "SECRET-ENV"}})
    give(use=[WEB, DEFAULT, CODED], manage=[WEB], tools=["files"])
    store.set_main("self")
    store.set_members([dict(device=outbound()["id"], kind="browser", account="default", group=None, position=None)])
    text = path().read_text() + path("nodes.json").read_text()
    for secret in ("@", "example", TOKEN, outbound()["token"], "SECRET", "files-server", "Work", "Coder", str(config_dir()), "/", "\\"):
        assert secret not in text
    assert json.loads(path().read_text())["grants"][PAIR["id"]].keys() == {"digest", "use", "manage", "tools"}
    assert "identity" not in repr(store._stored(path().parent))


# ---------------------------------------------------------------------------
# Taking away


def test_who_runs_something_is_told_after_the_write():
    told = []

    def tell(pair):
        told.append((pair, [a["id"] for a in json.loads(path().read_text())["grants"][pair]["use"]["accounts"]]))
        store.granted(TOKEN)  # the lock is free again

    store.on_revoke(Mock(side_effect=RuntimeError("broken")))
    remove = store.on_revoke(tell)
    give(use=[WEB])
    give(use=[WEB, CODED], manage=[WEB], tools=["files"])
    assert told == []  # nothing was taken away
    give(use=[CODED], manage=[WEB], tools=["files"])
    give(use=[CODED], manage=[WEB], tools=[])
    give(use=[CODED], manage=[])
    accounts._keep_login(CODE_A, "2" * 64)
    give(use=[CODED])  # for another login
    assert told == [(PAIR["id"], [CODE_A])] * 4
    remove()
    remove()
    give(use=[])
    assert len(told) == 4


def test_a_failed_write_changes_nothing_and_tells_nobody(monkeypatch):
    found, callback = give(), Mock()
    store.on_revoke(callback)
    monkeypatch.setattr(accounts, "BUSY_WAITS", (0.0,))
    with monkeypatch.context() as patch:
        patch.setattr(pair_store.os, "replace", Mock(side_effect=PermissionError("C:\\SECRET")))
        with pytest.raises(ProviderError) as error:
            give(use=[], expected=found.expected)
    assert "SECRET" not in str(error.value) and error.value.__context__ is None
    callback.assert_not_called()
    assert store.grants(PAIR["id"]) == found and not list(path().parent.glob("*.tmp"))


@pytest.mark.parametrize("change", [
    {"use": ["default"]}, {"use": [("browser", "Work")]}, {"use": [("web", "default")]}, {"use": [WEB, WEB]}, {"use": None},
    {"use": [("browser", "node-aaaaaaaaaaaa")]}, {"manage": [("code", ID_A)]}, {"expected": {}}, {"expected": {"use": None, "manage": None}},
    {"expected": {**NONE, "all": None}}, {"expected": {**NONE, "use": "x"}}, {"tools": None}, {"tools": [5]},
])
def test_set_grant_refusals(change):
    with pytest.raises(InvalidRequest):
        store.set_grant(PAIR["id"], **{**dict(use=[WEB], manage=[], tools=[], expected=NONE), **change})
    assert not path().exists()


def test_only_known_accounts_and_paired_devices():
    for account in (("browser", ID_B), ("code", "code-cccccccccccc")):
        with pytest.raises(ProviderError) as error:
            give(use=[account])
        assert error.value.http_status == 409
    for pair in ("d-" + "9" * 32, outbound()["id"], "*", None):
        with pytest.raises(ProviderError):
            give(pair, expected=NONE)
    assert not path().exists()


# ---------------------------------------------------------------------------
# The main's list

ROW = dict(device=outbound()["id"], kind="browser", account="default", group=None, position=None)


def test_nodes_round_trip():
    assert store.config() == store.NodesConfig() and not store.config().routes
    rows = [ROW, {**ROW, "kind": "code", "group": "Work", "position": 0}, {**ROW, "account": ID_A, "position": 3}]
    assert store.set_members(rows).main is None
    found = store.set_main("self")
    assert found == store.config() and found.routes and found.members == tuple(store.RemoteMember(**row) for row in rows)
    assert json.loads(path("nodes.json").read_text()) == {"v": 1, "main": "self", "members": rows}
    other = store.set_main(ROW["device"])
    assert not other.routes and other.members == found.members
    assert store.set_main(None).main is None and store.set_members([]).members == ()


def test_member_ids():
    ids = {store.member_id(device, kind, account) for device in (PAIR["id"], OTHER["id"]) for kind in ("browser", "code")
           for account in ("default", ID_A)}
    assert len(ids) == 8 and store.RemoteMember(**ROW).id == store.member_id(ROW["device"], "browser", "default")
    for found in ids:
        assert found.startswith("node-") and len(found) == 17
        assert not accounts.is_account_id(found) and not wire.is_account("browser", found) and not wire.is_account("code", found)


@pytest.mark.parametrize("change", [
    {"device": "studio"}, {"device": None}, {"kind": "web"}, {"account": CODE_A}, {"account": "node-aaaaaaaaaaaa"}, {"group": ""},
    {"group": "a@b"}, {"group": 5}, {"position": -1}, {"position": True}, {"position": "0"}, {"label": "x"},
])
def test_member_refusals(change):
    with pytest.raises(InvalidRequest):
        store.set_members([{**ROW, **change}])
    assert not path("nodes.json").exists()


def test_member_lists_that_are_refused():
    missing = [[{k: v for k, v in ROW.items() if k != key}] for key in ROW]
    for rows in (*missing, [ROW, {**ROW, "group": "Work"}], [5], None):
        with pytest.raises(InvalidRequest):
            store.set_members(rows)
    assert not path("nodes.json").exists()


@pytest.mark.parametrize("value", ["", "SELF", "default", "d-1", True, ["self"]])
def test_main_refusals(value):
    with pytest.raises(InvalidRequest):
        store.set_main(value)
    assert not path("nodes.json").exists()


@pytest.mark.parametrize("raw", [
    b"", b"{", b"\xff", b"[]", b'{"v": 2, "main": "self", "members": []}', b'{"v": 1, "main": "self"}', b'{"main": "self", "members": []}',
    b'{"v": 1, "main": "self", "members": [], "new": 1}', b'{"v": 1, "main": "self", "main": "self", "members": []}',
    json.dumps({"v": 1, "main": "self", "members": [ROW, ROW]}).encode(), json.dumps({"v": 1, "main": "self", "members": [{**ROW, "x": 1}]}).encode(),
])
def test_damaged_nodes_mean_no_remote_accounts(raw):
    store.set_main("self")
    path("nodes.json").write_bytes(raw)
    assert store.config() == store.NodesConfig(damaged=True) and not store.config().routes
    for change in (lambda: store.set_main("self"), lambda: store.set_members([ROW])):
        with pytest.raises(ProviderError) as error:
            change()
        assert error.value.http_status == 503
    assert path("nodes.json").read_bytes() == raw


async def test_config_never_makes_the_event_loop_wait(monkeypatch):
    store.set_main("self")
    monkeypatch.setattr(pair_store, "_read", Mock(side_effect=PermissionError))
    monkeypatch.setattr(store.time, "sleep", Mock(side_effect=AssertionError))
    assert store.config().damaged
