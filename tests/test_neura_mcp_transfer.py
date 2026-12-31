"""Two in-memory, view-only app pairs. No listener or downstream server."""

from __future__ import annotations

import asyncio
import re
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace

import pytest

from qwen_proxy.local import devices, pairing
from qwen_proxy.mcp import config, portable, transfer
from qwen_proxy.providers.errors import ProviderError
from test_neura_mcp_bridge import _IS_MAC, _MAC, _TOKEN, _Z13, _Response, link  # noqa: F401

_ENTRY = dict(name="notes", transport="stdio", command="node", args=["notes.js"], cwd=None,
              url=None, timeout=20, env_keys=["NOTES_TOKEN"], header_keys=[])
_OTHER = bytes(range(2, 34)).hex()
_ID = "d-" + "3" * 32


@pytest.fixture
async def copies(link, monkeypatch):  # noqa: F811
    @asynccontextmanager
    async def send(device, payload, *, timeout):
        assert _IS_MAC.get() and device.paired and timeout > 0
        assert payload.keys() == {"mcp_copy"}
        if device.id != _Z13:
            raise OSError("offline")
        assert device.pin.hex() == link.outbound["sha256"] and device.endpoint == link.outbound["endpoint"]
        message = payload["mcp_copy"]
        link.messages.append(deepcopy(message))
        flag = _IS_MAC.set(False)
        try:
            result = await link.z13.transfers.peer(device.token, deepcopy(payload))
        finally:
            _IS_MAC.reset(flag)
        if message["op"] in link.errors:
            raise OSError("private-wire-error")
        yield _Response(link.mutate(message, result))

    monkeypatch.setattr(devices, "_request", send)
    return link


async def _stale(work):
    with pytest.raises(ProviderError) as error:
        await work
    assert error.value.code == "local_stale" and error.value.__context__ is None


@pytest.mark.parametrize("reverse", [False, True])
async def test_transfer_both_directions_no_grants_or_execution(copies, reverse):
    mac, z13 = copies.mac.transfers, copies.z13.transfers
    unchanged = deepcopy(copies.peers)
    entry = deepcopy(_ENTRY)
    if reverse:
        item = await z13.send(_MAC, entry)
        assert not copies.messages
        pending = lambda: copies.direct(mac.pending())
        take = lambda value: copies.direct(mac.take(_Z13, item, value))
        key, name = _Z13, "Z13"
    else:
        item = await copies.direct(mac.send(_Z13, entry))
        pending = z13.pending
        take = lambda value: z13.take(_MAC, item, value)
        key, name = _MAC, "Mac"
    assert re.fullmatch("[a-f0-9]{32}", item)
    await _stale(take(_ENTRY))  # Not reviewed yet.
    entry["args"].clear()
    row, = await pending()
    assert row == dict(device=key, name=name, id=item, entry=_ENTRY)
    row["entry"]["args"].append("other.js")
    await _stale(take(row["entry"]))
    assert (await pending())[0]["entry"] == _ENTRY
    results = await asyncio.gather(take(_ENTRY), take(_ENTRY), return_exceptions=True)
    assert results.count(None) == 1
    error, = [r for r in results if r is not None]
    assert isinstance(error, ProviderError) and error.code == "local_stale"
    assert not await pending()
    replay = {"mcp_copy": next(m for m in copies.messages if m["op"] == ("take" if reverse else "push"))}
    with pytest.raises(ProviderError):
        await z13.peer(_TOKEN, replay)
    assert not await pending()
    assert copies.peers == unchanged and not copies.calls and not copies.z13.activity() and not copies.mac.activity()
    assert _TOKEN not in repr(copies.messages) and "digest" not in repr(copies.messages)


async def test_scoped_mailboxes_and_one_time_ticket(copies):
    copies.peers[0]["inbound"].append(dict(copies.inbound, id=_ID, name="Third", digest=pairing._digest(_OTHER)))
    z13 = copies.z13.transfers
    item = await z13.send(_MAC, _ENTRY)
    await copies.direct(copies.mac.transfers.pending())
    poll = copies.messages[-1]
    assert not (await z13.peer(_OTHER, {"mcp_copy": poll}))["items"]
    take = dict(poll, op="take", id=item, stamp=transfer.sharing._digest(_ENTRY))
    ticket = await z13.peer(_TOKEN, {"mcp_copy": {"op": "prepare"}})
    push = dict(ticket, op="push", entry=_ENTRY)
    for message in (take, push):
        with pytest.raises(ProviderError):
            await z13.peer(_OTHER, {"mcp_copy": message})
    for message in (dict(take, stamp="a" * 32), dict(take, reader="b" * 32), dict(take, name="Third")):
        with pytest.raises(ProviderError):
            await z13.peer(_TOKEN, {"mcp_copy": message})
    assert (await z13.peer(_TOKEN, {"mcp_copy": take}))["entry"] == _ENTRY
    assert await z13.peer(_TOKEN, {"mcp_copy": push}) == ticket
    with pytest.raises(ProviderError):
        await z13.peer(_TOKEN, {"mcp_copy": dict(push, entry=dict(_ENTRY, name="other"))})
    assert (await z13.pending())[0]["entry"] == _ENTRY
    await _stale(z13.take(_ID, ticket["id"], _ENTRY))


async def test_rejects_unpaired_malformed_and_sensitive(copies):
    z13 = copies.z13.transfers
    prepare = {"mcp_copy": {"op": "prepare"}}
    for token in (None, "", _OTHER):
        with pytest.raises(ProviderError):
            await z13.peer(token, prepare)
    ticket = await z13.peer(_TOKEN, prepare)
    for body in (None, {}, {**prepare, "mcp": {}}, {"mcp_copy": {"op": "prepare", "device": _MAC}},
                 {"mcp_copy": {"op": "push", "id": "F" * 32, "entry": _ENTRY}},
                 {"mcp_copy": {"op": "list", "reader": "a" * 32, "nonce": 1}},
                 {"mcp_copy": {"op": "push", **ticket, "entry": _ENTRY, "name": "Third"}}):
        with pytest.raises(ProviderError):
            await z13.peer(_TOKEN, body)
    for bad in (dict(_ENTRY, env={}), dict(_ENTRY, args=[_TOKEN]), dict(_ENTRY, autoApprove=[]),
                dict(_ENTRY, headers={}), dict(_ENTRY, args=["x" * 42000]), dict(_ENTRY, timeout=True)):
        with pytest.raises(ProviderError):
            await z13.peer(_TOKEN, {"mcp_copy": {**ticket, "op": "push", "entry": bad}})
        with pytest.raises(ProviderError):
            await copies.direct(copies.mac.transfers.send(_Z13, bad))
    assert not copies.messages and not await z13.pending()
    copies.peers[1]["outbound"].clear()
    with pytest.raises(ProviderError):
        await copies.direct(copies.mac.transfers.send(_Z13, _ENTRY))
    assert not copies.messages


async def test_limits_and_expiry(copies, monkeypatch):
    now = 10
    monkeypatch.setattr(transfer, "monotonic", lambda: now)
    mac, z13 = copies.mac.transfers, copies.z13.transfers
    for _ in range(transfer._LIMIT):
        direct = await copies.direct(mac.send(_Z13, _ENTRY))
        reverse = await z13.send(_MAC, _ENTRY)
    with pytest.raises(ProviderError):
        await copies.direct(mac.send(_Z13, _ENTRY))
    with pytest.raises(ProviderError):
        await z13.send(_MAC, _ENTRY)
    assert len(await z13.pending()) == len(await copies.direct(mac.pending())) == transfer._LIMIT
    now += transfer._TTL
    await _stale(z13.take(_MAC, direct, _ENTRY))
    await _stale(copies.direct(mac.take(_Z13, reverse, _ENTRY)))
    assert not await z13.pending() and not await copies.direct(mac.pending())
    assert await z13.send(_MAC, _ENTRY) != reverse
    assert await copies.direct(mac.send(_Z13, _ENTRY)) != direct


@pytest.mark.parametrize("change", ["pin", "token", "name", "removed", "restart"])
async def test_review_bound_to_current_sender(copies, change):
    mac, z13 = copies.mac.transfers, copies.z13.transfers
    item = await z13.send(_MAC, _ENTRY)
    assert await copies.direct(mac.pending())
    if change == "restart":
        await copies.mac.close()
        await copies.direct(copies.mac.start())
    elif change == "removed":
        copies.peers[1]["outbound"].clear()
    else:
        key, value = {"pin": ("sha256", "b" * 64), "token": ("token", _OTHER), "name": ("name", "other")}[change]
        copies.outbound[key] = value
    await _stale(copies.direct(mac.take(_Z13, item, _ENTRY)))
    assert not await copies.direct(mac.pending())
    assert all(m["op"] != "take" for m in copies.messages)


@pytest.mark.parametrize("change", ["expired", "changed", "taken", "empty"])
async def test_failed_poll_reports_only_current_reviews(copies, monkeypatch, change):
    now = 10
    monkeypatch.setattr(transfer, "monotonic", lambda: now)
    mac, z13 = copies.mac.transfers, copies.z13.transfers
    item = await z13.send(_MAC, _ENTRY)
    assert await copies.direct(mac.pending())
    copies.errors.add("list")
    missed = []
    assert not await copies.direct(mac.pending(unavailable=missed))
    assert missed == [_Z13]
    copies.errors.clear()
    if change == "expired":
        now += transfer._TTL
    elif change == "changed":
        copies.outbound["name"] = "replacement"
    elif change == "taken":
        await copies.direct(mac.take(_Z13, item, _ENTRY))
    else:
        z13.clear()
        assert not await copies.direct(mac.pending())
    copies.errors.add("list")
    missed = []
    assert not await copies.direct(mac.pending(unavailable=missed))
    assert missed == []


async def test_revoke_and_repair(copies):
    mac, z13 = copies.mac.transfers, copies.z13.transfers
    item = await copies.direct(mac.send(_Z13, _ENTRY))
    queued = await z13.send(_MAC, _ENTRY)
    assert await z13.pending() and await copies.direct(mac.pending())
    copies.inbound["digest"] = pairing._digest(_OTHER)
    with pytest.raises(ProviderError):
        await z13.peer(_TOKEN, {"mcp_copy": {"op": "prepare"}})
    assert not await z13.pending()
    await _stale(z13.take(_MAC, item, _ENTRY))
    copies.outbound["token"] = _OTHER
    assert not await copies.direct(mac.pending())
    await _stale(copies.direct(mac.take(_Z13, queued, _ENTRY)))


async def test_availability_close_and_restart(copies):
    mac, z13 = copies.mac.transfers, copies.z13.transfers
    item = await copies.direct(mac.send(_Z13, _ENTRY))
    await z13.send(_MAC, _ENTRY)
    assert await z13.pending()
    copies.ui = False
    with pytest.raises(ProviderError):
        await z13.pending()
    await copies.z13.close()
    await copies.z13.close()
    copies.ui = True
    with pytest.raises(ProviderError):
        await z13.peer(_TOKEN, {"mcp_copy": {"op": "prepare"}})
    with pytest.raises(ProviderError):
        await z13.send(_MAC, _ENTRY)
    await copies.z13.start()
    assert not await z13.pending() and not await copies.direct(mac.pending())
    await _stale(z13.take(_MAC, item, _ENTRY))


async def test_reverse_port_conflict_does_not_hide_compatible_offer(copies, monkeypatch):
    mac, z13 = copies.mac.transfers, copies.z13.transfers
    sender = replace(portable.get_settings(), port=8090)
    receiver = replace(sender, port=8190)
    for module in (config, portable):
        monkeypatch.setattr(module, "get_settings", lambda: receiver if _IS_MAC.get() else sender)
    good = await z13.send(_MAC, _ENTRY)
    expected = [dict(device=_Z13, name="Z13", id=good, entry=_ENTRY)]
    assert await copies.direct(mac.pending()) == expected
    web = dict(_ENTRY, name="web", transport="http", command=None, args=[], env_keys=[],
               url="http://127.0.0.1:8190/mcp")
    conflict = await z13.send(_MAC, web)
    assert await copies.direct(mac.pending()) == expected
    await copies.direct(mac.take(_Z13, good, _ENTRY))
    assert not await copies.direct(mac.pending())
    receiver.port = 8191
    assert await copies.direct(mac.pending()) == [dict(device=_Z13, name="Z13", id=conflict, entry=web)]


@pytest.mark.parametrize("bad", ["nonce", "duplicate", "invalid_duplicate", "item_extra", "id", "permission",
                                 "extra", "oversize"])
async def test_rejects_bad_lists(copies, bad):
    def mutate(message, reply):
        item, = reply["items"]
        if bad == "duplicate":
            reply["items"].append(item)
        elif bad == "invalid_duplicate":
            reply["items"].insert(0, dict(item, entry=None))
        elif bad == "item_extra":
            reply["items"].append(dict(item, id="a" * 32, extra=True))
        elif bad == "permission":
            item["entry"]["allowedTools"] = []
        elif bad == "id":
            item["id"] = "A" * 32
        elif bad == "oversize":
            item["entry"]["name"] = "x" * (transfer._WIRE + 1)
        else:
            reply[bad] = "f" * 32
        return reply

    copies.mutate = mutate
    item = await copies.z13.transfers.send(_MAC, _ENTRY)
    assert not await copies.direct(copies.mac.transfers.pending())
    await _stale(copies.direct(copies.mac.transfers.take(_Z13, item, _ENTRY)))


@pytest.mark.parametrize("failure", ["lost", "wrong_entry", "pin_swap"])
async def test_uncertain_remote_take_is_not_retried(copies, failure):
    mac, z13 = copies.mac.transfers, copies.z13.transfers
    item = await z13.send(_MAC, _ENTRY)
    assert await copies.direct(mac.pending())

    def mutate(message, reply):
        if failure == "pin_swap":
            copies.outbound["sha256"] = "b" * 64
        else:
            reply["entry"]["args"].clear()
        return reply

    copies.mutate = mutate
    if failure == "lost":
        copies.errors.add("take")
    for _ in range(2):
        await _stale(copies.direct(mac.take(_Z13, item, _ENTRY)))
    assert sum(m["op"] == "take" for m in copies.messages) == 1


async def test_lost_push_no_retry_and_offline_pair_does_not_hide_other(copies):
    mac, z13 = copies.mac.transfers, copies.z13.transfers
    copies.errors.add("push")
    with pytest.raises(ProviderError) as error:
        await copies.direct(mac.send(_Z13, _ENTRY))
    assert error.value.__context__ is None and "private-wire-error" not in repr(error.value)
    assert [m["op"] for m in copies.messages] == ["prepare", "push"]
    assert len(await z13.pending()) == 1
    copies.peers[1]["outbound"].insert(0, dict(copies.outbound, id=_ID, token=_OTHER,
                                              endpoint="https://10.0.0.3:8000", sha256="f" * 64))
    item = await z13.send(_MAC, _ENTRY)
    assert await copies.direct(mac.pending()) == [dict(device=_Z13, name="Z13", id=item, entry=_ENTRY)]


async def test_observed_removal_invalidates_old_mailbox(copies):
    mac, z13 = copies.mac.transfers, copies.z13.transfers
    queued = await z13.send(_MAC, _ENTRY)
    assert await copies.direct(mac.pending())
    copies.peers[0]["inbound"].clear()
    assert not await z13.pending()
    copies.peers[0]["inbound"].append(copies.inbound)
    assert not await copies.direct(mac.pending())
    await _stale(copies.direct(mac.take(_Z13, queued, _ENTRY)))


async def test_invalidated_entry_cannot_hide_other_offers(copies, monkeypatch):
    from qwen_proxy.server import eventlog

    mac, z13 = copies.mac.transfers, copies.z13.transfers
    await copies.direct(mac.send(_Z13, dict(_ENTRY, name="now_hidden")))
    good = await copies.direct(mac.send(_Z13, _ENTRY))
    monkeypatch.setattr(eventlog, "_secrets", ("now_hidden",))
    assert await z13.pending() == [dict(device=_MAC, name="Mac", id=good, entry=_ENTRY)]


@pytest.mark.parametrize("arg", ["other.js", "--token"])
async def test_changed_offer_under_existing_id_invalidates_review(copies, arg):
    mac, z13 = copies.mac.transfers, copies.z13.transfers
    item = await z13.send(_MAC, _ENTRY)
    assert await copies.direct(mac.pending())

    def replace(message, reply):
        reply["items"][0]["entry"]["args"].append(arg)
        return reply

    copies.mutate = replace
    assert not await copies.direct(mac.pending())
    copies.mutate = lambda message, reply: reply
    await _stale(copies.direct(mac.take(_Z13, item, _ENTRY)))
    assert all(m["op"] != "take" for m in copies.messages)
