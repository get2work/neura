"""The dashboard's routes about accounts on paired devices: which computer is the main one, what paired devices may use here, and the
accounts of other devices that this computer uses.

Public API: add_routes.

Only for the dashboard on this computer: no paired device, WireGuard peer or proxy gets here. Reading asks the paired devices for their
status, and only while this computer is the main one. Qwen is asked whose a default login is when the person opens what a device may
use (``confirm``) or saves it, never by a look: the page looks every few seconds. No answer holds a login's fingerprint, an email, an address, a token or a path,
and a sign-in on a device shows its state, never its link or code. The rights themselves are kept by ``nodes.store``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any, TypeVar

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse

from .. import accounts, fallback
from ..account_runtime import DEFAULT_CODE, DEFAULT_WEB, RUNTIMES
from ..accounts import BROWSER, CODE, DEFAULT, Accounts
from ..errors import ConfigError, InvalidRequest, QwenError, TransportError
from ..identity import computer_name
from ..local import devices, pair_store, pairing
from ..nodes import page, places, store
from ..nodes.wire import NodeRevoked, NodeUnavailable, is_account
from ..providers.errors import ProviderError
from ..settings import get_settings
from . import device_rows, paired_qwen, shared_web
from .local_api import _direct_dashboard

__all__ = ["add_routes"]

T = TypeVar("T")
log = logging.getLogger("qwen_proxy.server")

_PATH = "/ui/api/nodes"
_MAX_BODY = 64 * 1024
_FALLBACK, _DEVICES = "QWEN_PROXY_FALLBACK_MODELS", "QWEN_PROXY_ROTATE_BACKUP_DEVICES"
_MODEL, _BACKUP = "qwen4-max", "qwen3.8-max"
_RULE = f"{_MODEL}={_BACKUP}"
_STATUS = ("name", "busy", "servers", "accounts")

_ONE_WAY = "requests go only from the computer on which the other one's pairing code was entered"
_NO_LOGIN = "Neura has not confirmed whose login this is. Sign in to it under Accounts first."
_NO_DEFAULT = "Neura cannot confirm whose login this is now. Open Qwen in its Chrome and sign in there first."
_DEFAULT_NOT_ASKED = "Neura asks Qwen whose login this is when you change what a device may use. Open this again."
_NO_CHROME = "The default account uses an API key and no Chrome here, so it cannot be shared."
_NO_CODE = "Nobody is signed in to Qwen Code on this computer. Choose Log in to Qwen Code on the Overview tab, then open this again."
_CODE_NOT_ASKED = "Neura asks Qwen whose Qwen Code login this is when you change what a device may use. Open this again."
_CODE_PROBLEMS = {
    "failed": "The request to Qwen that asks whose Qwen Code login this is failed. Check this computer's internet connection, wait a "
              "minute and open this again.",
    "silent": "Qwen answered, but did not say whose Qwen Code login this is, so it cannot be shared. Open this again in a minute. If "
              "that does not help, log out of Qwen Code on the Overview tab and log in again.",
    "unsaved": "Neura could not save whose Qwen Code login this is. Check that this computer's disk is not full and that Neura's "
               "settings folder can be written, then open this again.",
}
_CODE_SECONDS = 20.0


def _error(code: str, message: str, status: int = 409) -> ProviderError:
    return ProviderError(code, message, status)


async def _finish(work: Callable[[], T]) -> T:
    """In a thread, and to its end when the page is closed meanwhile: a right that was taken away must be gone."""
    task = asyncio.create_task(asyncio.to_thread(work))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


# ---------------------------------------------------------------------------
# What this computer has to give


def _stamp(app: FastAPI, account: store.Account, login: str | None) -> str | None:
    """Stands for the login the person sees, so that a grant is for that one. The page never gets the fingerprint."""
    if login is None:
        return None
    return hmac.digest(app.state.ui.token.encode(), "\0".join(("nodes", *account, login)).encode(), "sha256").hex()


def _why_no_code() -> str | None:
    """On the event loop, as its login is read there. Nothing is asked."""
    if DEFAULT_CODE.route.auth.load() is None:
        return _NO_CODE
    code = RUNTIMES.shared_code
    return None if code.confirmed else _CODE_PROBLEMS.get(code.problem or "", _CODE_NOT_ASKED)


async def _ask_code() -> None:
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(RUNTIMES.shared_code.confirm(), _CODE_SECONDS)


async def _ask_default(app: FastAPI) -> None:
    await paired_qwen._refresh(app)
    app.state.no_default_login = shared_web._default is None


def _login(account: store.Account, no_code: str | None) -> str | None:
    """The login a person can see now. What is on disk of the default Qwen Code one can be of the login before it."""
    return None if account == (CODE, DEFAULT) and no_code else store.login_of(*account)


def _why_no_login(app: FastAPI, account: store.Account, login: str | None, no_code: str | None) -> str | None:
    if account == (CODE, DEFAULT):
        return no_code or (_CODE_PROBLEMS["unsaved"] if login is None else None)
    if account != (BROWSER, DEFAULT):
        return _NO_LOGIN if login is None else None
    if not get_settings().browser:
        return _NO_CHROME
    # What is on disk can be the login of an earlier run.
    seen = next((row["identity"] for row in shared_web.available() if row["id"] == DEFAULT), None)
    if login is not None and seen == login:
        return None
    unknown = getattr(app.state, "no_default_login", False) or DEFAULT_WEB.switches.logged_in is False
    return _NO_DEFAULT if unknown else _DEFAULT_NOT_ASKED


def _local(app: FastAPI, no_code: str | None) -> list[dict[str, Any]]:
    try:
        known = accounts.load()
    except ConfigError:
        known = Accounts()  # GET /ui/api/accounts says what is wrong with it
    rows = []
    for kind in (BROWSER, CODE):
        for config in (None, *getattr(known, kind)):
            account = (kind, DEFAULT if config is None else config.id)
            login = _login(account, no_code)
            rows.append({"kind": kind, "id": account[1], "label": DEFAULT if config is None else config.label,
                         "enabled": config is None or config.enabled, "stamp": _stamp(app, account, login),
                         "manageable": account != (CODE, DEFAULT), "reason": _why_no_login(app, account, login, no_code)})
    return rows


def _servers() -> list[dict[str, Any]]:
    from ..mcp import config as mcp

    try:
        entries = mcp.load_servers(mcp.config_path(), errors=[])
    except ConfigError:
        return []
    free = store._servers()

    def reason(entry: Any) -> str | None:
        if entry.name in free:
            return None
        if store._is_neura(entry):
            return "This is Neura itself, which cannot be shared as a tool server."
        if entry.disabled:
            return "It is switched off."
        if not pair_store.mcp_name(entry.name):
            return "Its name is too long to be shared: 64 characters at most."
        return "It cannot be used now. Check it under MCP."

    return [{"name": entry.name, "reason": reason(entry)} for entry in entries]


def _named(items: Iterable[store.Account]) -> list[dict[str, str]]:
    return [{"kind": kind, "id": account} for kind, account in items]


def _inbound(pair: Mapping[str, Any], there: set[str]) -> dict[str, Any]:
    name, problem, found = pair["name"], None, None
    try:
        found = store.grants(pair["id"])
    except ProviderError:
        problem = (f"What {name} may use here cannot be read, so it has no access. Remove node-grants.json from the local-pairing "
                   "folder to begin again.")
    given = found or store.Grant(pair["id"])
    return {
        "id": pair["id"], "name": name,
        **{right: {"rev": getattr(given, right).rev, "accounts": _named(getattr(given, right).items),
                   "void": _named(getattr(given, right).void)} for right in ("use", "manage")},
        "tools": {"rev": given.tools.rev, "servers": list(given.tools.items), "void": list(given.tools.void)},
        "reverse": None if name in there else (
            f"{name} can use this computer, but this computer cannot use {name}: {_ONE_WAY}. To use {name} from here, create a pairing "
            f"code on {name} and enter it on this computer."),
        "problem": problem}


# ---------------------------------------------------------------------------
# What other devices have for this one


async def _outbound(device: devices._Device, main: bool) -> dict[str, Any]:
    row: dict[str, Any] = {"id": device.id, "name": device.name, "state": "not_asked", "seen": None, "status": None,
                           "message": f"Make this computer the main one to use {device.name}."}
    if not main:
        return row
    from ..nodes import client

    found = await client.status(device.id)
    state, status = found["state"], found["status"]
    if status is not None and state in ("online", "offline"):
        row["status"] = {**{key: status[key] for key in _STATUS}, "grant": {right: bool(status["grant"][right]) for right in store.RIGHTS}}
    said = {
        "online": None,
        "not_granted": f"{device.name} does not let this computer use an account. Allow it there, on the Accounts page of {device.name}.",
        "offline": f"{device.name} does not answer. Check that it is awake, that Neura runs there and that both are on the same network.",
        "unsupported": f"Neura on {device.name} is too old or of another version for this. Update Neura on both computers.",
        "unpaired": f"{device.name} does not know this computer any more. Create a pairing code on {device.name} and enter it here again.",
        "error": f"{device.name} did not answer as it should. Update Neura on both computers.",
    }
    state = state if state in said else "error"
    return {**row, "state": state, "seen": found["seen"], "message": said[state]}


def _notice(config: store.NodesConfig, readable: bool, inbound: Sequence[Mapping[str, Any]],
            outbound: Sequence[Mapping[str, Any]]) -> dict[str, str] | None:
    def said(code: str, message: str) -> dict[str, str]:
        return {"code": code, "message": message}

    if config.damaged:
        return said("damaged", "The list of remote accounts (nodes.json) cannot be used, so nothing is sent to other devices. Remove it "
                               "from the local-pairing folder to begin again.")
    if not readable:
        return said("roster", "The paired devices cannot be read, so nothing is sent to them. Check them under Devices.")
    if config.main is None:
        return None
    if config.main == store.SELF:
        if outbound:
            return None
        if inbound:
            names = " and ".join(dict.fromkeys(row["name"] for row in inbound))
            return said("wrong_way", f"This computer is the main one, but it cannot use {names} yet: {_ONE_WAY}. Create a pairing code on "
                                     f"{names} and enter it here.")
        return said("no_device", "No other device is paired yet. Create a pairing code on the other device and enter it here.")
    reaches = {row["name"] for row in inbound}
    name = next((row["name"] for row in [*inbound, *outbound] if row["id"] == config.main), None)
    if name is None:
        return said("unpaired", "The device that was chosen as the main one is not paired any more. Choose another one.")
    if name not in reaches:
        return said("wrong_way", f"{name} is the main one, but it cannot use this computer yet: {_ONE_WAY}. Create a pairing code here "
                                 f"and enter it on {name}.")
    return None


def _member(member: store.RemoteMember, groups: set[str], outbound: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    device, problem = outbound.get(member.device), None
    if device is None:
        problem = "Its device is not paired any more, or this computer cannot reach it. Remove it from the list, or pair the device again."
    elif member.group is not None and member.group not in groups:
        problem = f"The group {member.group} does not exist any more."
    elif device["state"] == "not_granted" or device["state"] == "online" and not any(
            row["use"] for row in device["status"]["accounts"] if (row["kind"], row["id"]) == (member.kind, member.account)):
        problem = f"{device['name']} does not let this computer use this account."
    return {"id": member.id, "device": member.device, "kind": member.kind, "account": member.account, "group": member.group,
            "position": member.position, "problem": problem}


# ---------------------------------------------------------------------------
# The switch for the backup model


def _deciding(text: str) -> str | None:
    """The rule of QWEN_PROXY_FALLBACK_MODELS that says what stands in for qwen4-max. ValueError when it cannot be read."""
    fallback.parse_chain(text)
    if "=" not in text:
        return text.strip() or None
    rules = {rule.partition("=")[0].strip().lower(): rule.strip() for rule in text.split(";") if rule.strip()}
    return rules.get(_MODEL) or rules.get("*")


def _ours(rule: str) -> bool:
    return re.sub(r"\s", "", rule).lower() == _RULE


def _fixed_by(key: str) -> str | None:
    """Where ``key`` comes from when that is not the settings file, which the page could not change."""
    return {"flag": "the command line", "env": "the environment", ".env": "a .env file"}.get(get_settings().winning_source(key))


def _backup() -> dict[str, Any]:
    settings = get_settings()
    text, where = settings.fallback_models, _fixed_by(_FALLBACK)
    shown: dict[str, Any] = {"on": False, "can_change": False, "rule": None, "message": None, "models": [],
                             "devices": settings.rotate_backup_devices, "devices_can_change": _fixed_by(_DEVICES) is None}
    try:
        shown["rule"] = _deciding(text)
    except ValueError:
        return {**shown, "message": f"{_FALLBACK} cannot be read. Correct it under Settings first."}
    chain = fallback.parse_chain(text).chain_for(_MODEL)
    shown["on"] = [model.lower() for model in chain[:1]] == [_BACKUP]
    try:
        limits = "rate_limit" in fallback.parse_reasons(settings.fallback_on)
    except ValueError:
        limits = False
    shown["models"] = chain if limits else []
    if where is not None:
        return {**shown, "message": f"{_FALLBACK} comes from {where}, so it can only be changed there."}
    if shown["rule"] is not None and not _ours(shown["rule"]):
        return {**shown, "message": f"Your own rule {shown['rule']!r} in {_FALLBACK} decides this already. Change it under Settings."}
    shown["can_change"] = True
    if not limits:
        shown["message"] = "Backup models are off for limits (rate_limit in QWEN_PROXY_FALLBACK_ON), so this does nothing until they are on."
    return shown


def _set_backup(app: FastAPI, on: bool) -> None:
    from ..settings_store import stored_values
    from .dashboard import _save_settings

    shown = _backup()
    if shown["on"] is on:
        return
    if not shown["can_change"]:
        raise _error("fallback", shown["message"])
    # The file and not the running value: it can have been edited since, and nothing in it may be lost.
    text = stored_values().get(_FALLBACK, "")
    try:
        rule = _deciding(text)
    except ValueError:
        raise _error("fallback", f"{_FALLBACK} cannot be read. Correct it under Settings first.") from None
    if rule is not None and not _ours(rule):
        raise _error("fallback", f"Your own rule {rule!r} in {_FALLBACK} decides this already. Change it under Settings.")
    others = [part for part in text.split(";") if part.strip() and not _ours(part)]
    try:
        _save_settings(app.state.ui, {_FALLBACK: ";".join([*others, _RULE] if on else others) or None})
    except ConfigError as exc:
        raise InvalidRequest(str(exc)) from None
    log.info("dashboard: %s as the backup of %s switched %s", _BACKUP, _MODEL, "on" if on else "off")


def _set_backup_devices(app: FastAPI, on: bool) -> None:
    from .dashboard import _save_settings

    if get_settings().rotate_backup_devices is on:
        return
    if (where := _fixed_by(_DEVICES)) is not None:
        raise _error("fallback", f"{_DEVICES} comes from {where}, so it can only be changed there.")
    try:
        _save_settings(app.state.ui, {_DEVICES: "1" if on else "0"})
    except ConfigError as exc:
        raise InvalidRequest(str(exc)) from None
    log.info("dashboard: backup models on the accounts of other devices switched %s", "on" if on else "off")


# ---------------------------------------------------------------------------
# What a change asks for


def _fields(body: Mapping[str, Any], *names: str) -> list[Any]:
    if body.keys() != set(names):
        raise InvalidRequest("send exactly " + ", ".join(names))
    return [body[name] for name in names]


def _asked(value: Any, what: str) -> list[store.Account]:
    if not isinstance(value, list) or not all(isinstance(row, dict) and row.keys() == {"kind", "id"} for row in value):
        raise InvalidRequest(f"{what} must be a list of accounts, each with kind and id")
    if not all(isinstance(row["id"], str) and is_account(row["kind"], row["id"]) for row in value):
        raise InvalidRequest(f"{what} can only name accounts of this computer")
    return [(row["kind"], row["id"]) for row in value]


def _stamps(value: Any) -> dict[store.Account, str | None]:
    if (not isinstance(value, list) or not all(isinstance(row, dict) and row.keys() == {"kind", "id", "stamp"} for row in value)
            or not all(isinstance(row["kind"], str) and isinstance(row["id"], str) and isinstance(row["stamp"], (str, type(None)))
                       for row in value)):
        raise InvalidRequest("logins must be a list with the kind, id and stamp of each account")
    return {(row["kind"], row["id"]): row["stamp"] for row in value}


async def _grant(app: FastAPI, body: Mapping[str, Any]) -> None:
    device, use, manage, tools, expected, logins, confirm = _fields(body, "device", "use", "manage", "tools", "expected", "logins", "confirm")
    if confirm is not True or not isinstance(device, str):
        raise InvalidRequest("name the device, and confirm")
    if not isinstance(tools, list) or not all(isinstance(name, str) for name in tools):
        raise InvalidRequest("tools must be a list of MCP server names")
    if not isinstance(expected, dict):
        raise InvalidRequest("expected must be the revisions of use, manage and tools")
    use, manage, stamps = _asked(use, "use"), _asked(manage, "manage"), _stamps(logins)
    asked = dict.fromkeys([*use, *manage])
    if any(account not in stamps for account in asked):
        raise InvalidRequest("logins must have a row for each account in use and manage")
    before = await asyncio.to_thread(store.grants, device) or store.Grant(device)
    if (BROWSER, DEFAULT) in asked and (BROWSER, DEFAULT) not in {*before.use.items, *before.manage.items}:
        await _ask_default(app)
    if (CODE, DEFAULT) in asked:
        await _ask_code()
    no_code = _why_no_code()

    def give() -> None:
        now = {account: store.login_of(*account) for account in asked}
        for account in now:
            if not hmac.compare_digest((stamps[account] or "").encode(), (_stamp(app, account, _login(account, no_code)) or "").encode()):
                raise devices.stale()
        for right, names in (("use", use), ("manage", manage)):
            held = getattr(before, right)
            for account in names:
                # A void one whose login nobody can tell now stays void (nodes.store): that is no new grant.
                fresh = account not in held.items and not (account in held.void and now[account] is None)
                if fresh and (reason := _why_no_login(app, account, now[account], no_code)):
                    raise _error("node_grant", reason)
        if use and (new := set(tools) - {*before.tools.items, *before.tools.void}):
            reasons = {row["name"]: row["reason"] for row in _servers()}
            for name in sorted(new):
                if (reason := reasons.get(name, "There is no such MCP server any more.")) is not None:
                    raise _error("node_grant", f"{name[:64]}: {reason}")
        store.set_grant(device, use=use, manage=manage, tools=tools, expected=expected, logins=now)

    await _finish(give)
    log.info("dashboard: what a paired device may use here was changed: %d accounts, %d to manage, %d MCP servers", len(use), len(manage),
             len(tools) if use else 0)


def _set_main(value: Any) -> None:
    if value not in (None, store.SELF):
        data = pair_store.read()
        if value not in [row["id"] for row in [*data["inbound"], *data["outbound"]]]:
            raise _error("local_stale", "That device is not paired any more. Refresh and choose again.")
    with accounts.changing():
        store.set_main(value)


def _set_members(rows: Any) -> None:
    try:
        found = [store.RemoteMember(**row) for row in rows]
        hash(tuple(found))  # a TypeError for what is no text or number
        old = {member.id: member for member in store.config().members}
        moved = {member.group for member in found if member.id not in old or old[member.id].group != member.group}
    except TypeError:
        raise InvalidRequest("each member needs device, kind, account, group and position") from None
    paired = {row["id"] for row in pair_store.read()["outbound"]}
    if any(member.id not in old and member.device not in paired for member in found):
        raise _error("local_stale", "This computer has no pairing that leads to that device. Refresh and try again.")
    try:
        groups = {group.name for group in accounts.load().groups}
    except ConfigError:
        groups = set()
    if moved - groups - {None}:
        raise _error("local_stale", "That group does not exist any more. Refresh and try again.")
    places.replaced(lambda: store.set_members(rows))


async def _manage(body: Mapping[str, Any]) -> None:
    device, *_ = _fields(body, "device", "kind", "action", "account")
    if not store.config().routes:
        raise _error("not_main", "Make this computer the main one before it manages the accounts of other devices.")
    row = next((d for d in await asyncio.to_thread(devices._roster) if d.paired and d.id == device), None)
    if row is None:
        raise _error("local_stale", "That device is not paired any more. Refresh and try again.")
    from ..nodes import client

    try:
        await client.manage(row.id, {key: value for key, value in body.items() if key != "device"})
    except InvalidRequest:
        raise
    except NodeRevoked:
        if body["action"] == "cancel_signin":  # begun there, or the right went with the login: allowing it there would not help
            raise _error("not_granted", f"This computer cannot cancel this sign-in. It can only be cancelled on {row.name}.", 403) from None
        raise _error("not_granted", f"{row.name} does not let this computer manage this account. Allow it there first.", 403) from None
    except NodeUnavailable:
        raise _error("offline", f"{row.name} could not be reached, or cannot do this now. Nothing was changed there.", 503) from None
    except TransportError:
        raise _error("unknown", f"The connection to {row.name} was lost, so it is not known whether this was done. Look at the account's "
                                "state before you try again.", 504) from None
    except QwenError as exc:
        # Its own words, which the device masked (wire.encode_error).
        raise _error("node", f"{row.name} refused this: {exc.message}") from None
    log.info("dashboard: %s sent to a paired device", body["action"])


# ---------------------------------------------------------------------------
# The routes


def add_routes(router: APIRouter, writes: Sequence[Any]) -> None:
    from .dashboard import Forbidden
    from .pair_api import _body as read_body

    async def view(app: FastAPI) -> dict[str, Any]:
        config = await asyncio.to_thread(store.config)
        held = await asyncio.to_thread(page.read)
        readable = True
        try:
            inbound = (await asyncio.to_thread(pair_store.read))["inbound"]
            roster = [device for device in await asyncio.to_thread(devices._roster) if device.paired]
        except ProviderError:
            readable, inbound, roster = False, [], []
        there = {device.name for device in roster}
        outbound = await asyncio.gather(*(_outbound(device, config.routes) for device in roster))
        no_code = _why_no_code()

        def here() -> dict[str, Any]:
            try:
                groups = {group.name for group in accounts.load().groups}
            except ConfigError:
                groups = set()
            devices_there = {row["id"]: row for row in outbound}
            local = _local(app, no_code)
            return {"members": [_member(member, groups, devices_there) for member in config.members], "local": local,
                    "servers": _servers(), "inbound": [_inbound(pair, there) for pair in inbound]}

        name = computer_name()
        return {"name": name if pairing._name(name) else "This computer", "main": config.main,
                "damaged": config.damaged or held.damaged,
                "notice": {"code": "damaged", "message": device_rows.DAMAGED} if held.damaged else _notice(config, readable, inbound, outbound), **await asyncio.to_thread(here), "outbound": list(outbound),
                "fallback": _backup()}

    async def main(app: FastAPI, body: Mapping[str, Any]) -> None:
        [value] = _fields(body, "main")
        if not isinstance(value, (str, type(None))):
            raise InvalidRequest("main must be self, a paired device or null")
        await _finish(lambda: _set_main(value))
        log.info("dashboard: the main computer was changed: %s", "none" if value is None else "this one" if value == store.SELF else "a paired device")

    async def members(app: FastAPI, body: Mapping[str, Any]) -> None:
        [rows] = _fields(body, "members")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise InvalidRequest("members must be a list")
        await _finish(lambda: _set_members(rows))
        log.info("dashboard: accounts of paired devices to use here: %d", len(rows))

    async def backup(app: FastAPI, body: Mapping[str, Any]) -> None:
        name = "devices" if "devices" in body else "on"
        [on] = _fields(body, name)
        if not isinstance(on, bool):
            raise InvalidRequest(f"{name} must be true or false")
        (_set_backup if name == "on" else _set_backup_devices)(app, on)

    async def manage(app: FastAPI, body: Mapping[str, Any]) -> None:
        await _manage(body)

    async def confirm(app: FastAPI, body: Mapping[str, Any]) -> None:
        [device] = _fields(body, "device")
        if device not in [row["id"] for row in (await asyncio.to_thread(pair_store.read))["inbound"]]:
            raise devices.stale()
        await asyncio.gather(_ask_code(), _ask_default(app))

    def endpoint(change: Callable[[FastAPI, Mapping[str, Any]], Awaitable[None]] | None) -> Callable[[Request], Awaitable[JSONResponse]]:
        async def nodes(request: Request) -> JSONResponse:
            if not _direct_dashboard(request):
                raise Forbidden("Accounts on other devices are only shown to, and changed from, this computer.")
            try:
                if change is not None:
                    await change(request.app, await asyncio.wait_for(read_body(request, _MAX_BODY), 15))
                return JSONResponse(await view(request.app))
            except QwenError:
                raise
            except asyncio.TimeoutError:
                raise _error("nodes", "The request took too long. Refresh and try again.", 504) from None
            except Exception as exc:
                log.warning("dashboard: accounts on other devices: %s", type(exc).__name__)
            raise _error("nodes", "Accounts on other devices are not available now. Refresh and try again.", 503) from None
        return nodes

    router.get(_PATH, name="nodes_status")(endpoint(None))
    for name, change in (("main", main), ("members", members), ("grant", _grant), ("fallback", backup)):
        router.put(f"{_PATH}/{name}", name="nodes_" + name, dependencies=writes)(endpoint(change))
    router.post(f"{_PATH}/manage", name="nodes_manage", dependencies=writes)(endpoint(manage))
    router.post(f"{_PATH}/confirm", name="nodes_confirm", dependencies=writes)(endpoint(confirm))
