"""The dashboard's routes about the accounts, their sign-ins and groups, and the estimated use of the web chat models.

Public API: add_routes, start_sign_in, page_body, joined.

Reading starts no Chrome and asks Qwen nothing: what the running accounts know, accounts.json, the login files and sends.db. The
accounts of other computers are rows like the others (``device_rows``), with ``node-…`` ids, and only the dashboard on this computer
changes them: what is done here to one of them counts here, but for its sign-in, which its own computer runs. A sign-in is waited
for by ``signin``, never by a request; ``removing`` takes an account out. Changes go through ``account_changes`` and
``nodes.places``, as the command line's do, in a thread: they wait for a lock. A caller that may not use the added accounts
(``app._trusted_caller``) sees the default one only and one sentence, the same whether there are others. No email, token, title or
path is in an answer.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import weakref
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, FastAPI, Request

from .. import account_changes, accounts, rotation
from ..account_runtime import DEFAULT_CODE, DEFAULT_WEB, RUNTIMES
from ..accounts import BROWSER, CODE, DEFAULT, Accounts, Group
from ..contracts import ChatBackend
from ..errors import AccountConflict, AccountForbidden, ConfigError, InvalidRequest, QwenError
from ..local import pair_store
from ..nodes import page, places, store
from ..providers.errors import ProviderError
from ..rotation import NO_GROUP
from ..signin import SIGNINS, SignIn
from ..terminal import product, program
from . import device_rows, eventlog, removing

__all__ = ["add_routes", "start_sign_in", "page_body", "joined"]

log = logging.getLogger("qwen_proxy.server")

MAX_MOVES = 20
_NOT_SHOWN = "added accounts and groups are only shown to, and changed from, this computer or a trusted WireGuard peer"
_NOT_HERE = "accounts of other computers are only changed from the dashboard on this computer"
_TAKEN = "Another account already has this name."
_PATH = re.compile(r"""[A-Za-z]:[\\/]|\\\\|(?:^|[\s'"(])~?/\w""")
_GROUP_FIELDS = (BROWSER, CODE, "projects", "other_projects")
_asked_by: weakref.WeakKeyDictionary[SignIn, str] = weakref.WeakKeyDictionary()  # the paired device that asked for it


def _utc(epoch: float | None) -> str | None:
    return None if epoch is None else datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(iso: Any) -> float | None:
    """Of a time as the other records keep it: ISO with an offset; Qwen's own words are none."""
    try:
        moment = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return None
    return moment.timestamp() if moment.tzinfo is not None else None


def _plain(exc: ConfigError, asked: Iterable[str] = ()) -> str:
    """A problem with accounts.json for an answer and the log, without a path or an address the file holds. ``asked``: the
    request's own words, which may be named to whoever sent them."""
    text = str(exc).replace(str(accounts.accounts_path()), "accounts.json")
    rest = text
    for word in asked:
        rest = rest.replace(repr(word), "").replace(repr(word[:40]), "")
    return f"accounts.json has a problem; `{program()} accounts list` says which" if "@" in rest or _PATH.search(rest) else text


# ---------------------------------------------------------------------------
# GET /ui/api/accounts


def _read() -> tuple[Accounts, str | None, dict[str, tuple[bool, bool]], set[str]]:
    """accounts.json, what is wrong with it, for each Qwen Code account whether it is logged in and verified, and the accounts
    whose profile or login the proxy may delete."""
    from ..code.auth import CodeAuth

    try:
        known = accounts.load()
    except ConfigError as exc:
        return Accounts(), _plain(exc), {}, set()
    logins = {c.id: (CodeAuth(path=c.path).load() is not None, accounts.verified(c.id)) for c in known.code}
    return known, None, logins, {a.id for a in known if account_changes.keep_reason(a) is None}


def _row(kind: str, model: str | None = None, since: float | None = None, until: float | None = None) -> dict[str, Any]:
    return {"kind": kind, "model": model, "since": _utc(since), "until": _utc(until)}


def _web_limits(web: Any) -> list[dict[str, Any]]:
    found = [_row(*limit) for limit in web.usage.limits()]
    shown = web.captcha.snapshot()
    if shown["pending"]:
        found.append(_row("captcha", since=shown["since"]))
    if shown.get("blocked"):
        found.append(_row("block", since=shown["blocked"]["since"], until=shown["blocked"]["until"]))
    return found


def _code_limits(route: Any, left: float | None) -> list[dict[str, Any]]:
    from ..code.router import current_reserve

    found, state = [], route.state
    if state.exhausted():
        found.append(_row("code_quota", until=state.exhausted_until))
    elif left is not None and left <= current_reserve():
        found.append(_row("reserve", until=_epoch((route.web.usage.parts.get("agent") or {}).get("resets_at"))))
    if state.cooling():
        found.append(_row("code_rate", until=state.cooldown_until))
    return found


def _running(web: Any, transport: Any) -> bool | None:
    """Whether the account's Chrome runs, as far as it is known without asking it."""
    from .moving import not_running

    page, process = getattr(transport, "_page", None), getattr(transport, "_proc", None)
    if page is not None and not page.closed or process is not None and process.poll() is None:
        return True
    return False if not_running(web.id or DEFAULT) else None


def _browser(web: Any, transport: Any) -> dict[str, Any]:
    return {"running": _running(web, transport), "signed_in": web.switches.logged_in, "login_problem": web.switches.login_problem,
            "limits": _web_limits(web)}


def _code(route: Any) -> dict[str, Any]:
    from ..code.router import fresh_pct

    left = fresh_pct(route.web.usage)
    return {"weekly_left_pct": left, "limits": _code_limits(route, left)}


def _signin(account_id: str) -> dict[str, Any] | None:
    found = SIGNINS.get(account_id)
    return None if found is None else {
        "state": found.state, "reason": found.reason, "message": found.message, "since": _utc(found.since), "until": _utc(found.until),
        "url": found.url, "code": found.code, **({"asked_by": _asked_by[found]} if found in _asked_by else {})}


def _actions(known: Accounts, kind: str, account: Any, signin: Mapping[str, Any] | None) -> list[str]:
    found = ["signin"] if account is None else ["toggle", "rename", "remove", "signin"]
    if signin is not None and signin["state"] in ("opening", "waiting"):
        found.append("signin_cancel")
    if kind == BROWSER and account is not None and account.enabled and all(code.browser != account.id for code in known.code):
        found.append("code_add")
    return found


def _accounts_body(known: Accounts, error: str | None, logins: Mapping[str, tuple[bool, bool]], deletable: Collection[str],
                   default: ChatBackend | None, *, trusted: bool = True) -> dict[str, Any]:
    from ..chat_log import CHATS
    from ..settings import get_settings

    rules = rotation.current_rules(get_settings())
    groups = {(kind, i): g.name for g in known.groups for kind in (BROWSER, CODE) for i in getattr(g, kind)}
    chats = Counter(record.account for record in CHATS.current()) if known.browser else {}  # as last read

    def row(kind: str, account: Any, **more: Any) -> dict[str, Any]:
        whose = {"id": DEFAULT, "label": DEFAULT, "default": True, "enabled": True} if account is None else {
            "id": account.id, "label": account.label, "default": False, "enabled": account.enabled}
        if account is not None:
            more |= {"signin": _signin(account.id), "deletable": account.id in deletable}
        return {**whose, "group": groups.get((kind, whose["id"])), "device": None,
                "actions": _actions(known, kind, account, more["signin"]) if trusted else [], **more}

    browser = [row(BROWSER, None, **_browser(DEFAULT_WEB, getattr(default, "transport", None)),
                   signin=_signin(DEFAULT) if trusted else None)]
    for account in known.browser:
        web = RUNTIMES._web.get(account.id)  # one that no request used yet is not made for this
        browser.append(row(BROWSER, account, chats=chats.get(account.id, 0), **({"running": None, "signed_in": None, "login_problem": None, "limits": []}
                                                if web is None else _browser(web, web.client().transport if web.started else None))))
    code = [row(CODE, None, logged_in=DEFAULT_CODE.route.auth.load() is not None, verified=None, linked_browser=DEFAULT,
                signin=None, **_code(DEFAULT_CODE.route))]
    for account in known.code:
        runtime, (logged_in, verified) = RUNTIMES.running_code(account), logins[account.id]
        if runtime is not None:
            logged_in = runtime.route.auth.load() is not None  # it can hold a login the disk did not take
            verified = verified if runtime._confirmed is None else runtime._confirmed
        code.append(row(CODE, account, logged_in=logged_in, verified=verified, linked_browser=account.browser,
                        **({"weekly_left_pct": None, "limits": []} if runtime is None else _code(runtime.route))))
    return {
        "configured": error is not None or bool(known) or bool(known.groups), "error": error,
        "rotation": {"on": rules.on, "captcha": rules.captcha, "order": rules.order, "return": rules.go_back,
                     "events": [event for event in rotation.EVENTS if event in rules.events]},
        "browser": browser, "code": code,
        "groups": [{"name": g.name, "browser": list(g.browser), "code": list(g.code), "projects": list(g.projects),
                    "other_projects": g.other_projects} for g in known.groups],
        "moves": _moves(),
    }


def _moves() -> list[dict[str, Any]]:
    """The latest moves of the requests that are over."""
    from ..usage import model_key

    found = []
    for summary in eventlog.REQUESTS.recent():
        began = _epoch(summary.t)
        for move in summary.moves:
            said = [*(["a backup model answers"] if move.get("backup") else []), *filter(None, [move.get("project")])]
            at = None if began is None else began + timedelta(milliseconds=move.get("ms") or 0).total_seconds()
            found.append((at or 0.0, {
                "time": _utc(at), "request_id": summary.id, "model": model_key(summary.model) or None,
                "route": move.get("route") or "web",
                "from": move["from"], "to": move["to"], "reason": move["event"], "note": "; ".join(said) or None}))
    return [move for _, move in sorted(found, key=lambda item: item[0], reverse=True)][:MAX_MOVES]


def _estimates() -> dict[str, Any]:
    from ..send_log import SENDS

    found = SENDS.estimates()
    try:
        ids = {DEFAULT, *(account.id for account in accounts.load())}
    except ConfigError:
        return found
    return {**found, "rows": [*(row for row in found["rows"] if row["account"] in ids), *device_rows.estimates()]}  # the others were removed


async def _shown(current: ChatBackend | None, *, actions: bool) -> dict[str, Any]:
    from ..chat_log import CHATS

    state = await asyncio.to_thread(_read)
    if state[0].browser:
        with contextlib.suppress(OSError):  # counts only; a change of accounts may already be saved
            await CHATS.ready()
    view = await device_rows.view(state[0])
    titles = view.draft.titles(view.names)
    view.draft.names.update(titles)
    named = replace(view, names={device: titles.get(device, name) for device, name in view.names.items()})
    body = device_rows.fill(_accounts_body(*state, current), named, actions=actions)
    for row in [row for kind in places.KINDS for row in body[kind] if _far(row["id"])]:
        device = row["device"]
        if view.devices[device["id"]]["state"] == "checking" and device["state"] == "offline":
            device |= {"state": "checking", "note": f"Neura is asking {device['name']}. Its answer shows here soon."}
        device["name"] = view.names.get(device["id"], device["name"])  # the number is for the card
    return body


async def page_body(app: FastAPI) -> dict[str, Any]:
    """GET /ui/api/accounts as the dashboard on this computer gets it."""
    return await _shown(app.state.current_backend(), actions=True)


# ---------------------------------------------------------------------------
# The accounts of other computers


def _far(account_id: str) -> bool:
    return account_id.startswith("node-")


def _paired() -> dict[str, dict[str, Any]]:
    try:
        return {row["id"]: row for row in pair_store.read()["outbound"]}
    except ProviderError:
        return {}


def _remember(draft: places.Draft) -> None:
    """What the computers of the accounts are called here, and by which certificate one is known after a new pairing."""
    if draft.seats:
        pairs = _paired()
        draft.names.update(draft.titles({device: row["name"] for device, row in pairs.items()}))
        draft.pins.update({seat.device: pairs[seat.device]["sha256"].lower() for seat in draft.seats.values() if seat.device in pairs})


async def joined(app: FastAPI, device: str, named: Sequence[tuple[str, str]], *, asked: bool = True) -> list[str]:
    """The accounts (kind, id) of a paired device become the last spares here; returns their ids. ``asked``: the person chose that
    computer just now. Without it an account that was removed here stays away. Those that were in ``nodes.json`` while nothing was
    sent there stay off. After a new pairing with the same computer its accounts have their place again (``Draft.renew``)."""
    from ..nodes import client

    def join() -> list[str]:
        pairs, found = {row["id"]: row for row in pair_store.read()["outbound"]}, []
        if device not in pairs:
            raise AccountConflict("that computer is not paired any more, so nothing was added")

        def edit(draft: places.Draft) -> None:
            found.clear()
            draft.renew(device, pairs[device]["sha256"].lower(), pairs)
            for kind, account in named:
                made = draft.join(device, kind, account, asked=asked)
                if made is None:
                    continue
                found.append(made)
                if (row := client.row_of(device, kind, account)) is not None:
                    draft.names[made] = row.label
            _remember(draft)

        places.change(edit)
        return found

    await client.status(device)  # what its accounts are called there
    found = await asyncio.to_thread(join)
    log.info("dashboard: %d accounts of another computer are used here now", len(found))
    return found


def _not_taken(label: Any, draft: places.Draft) -> None:
    """The names of the accounts of other computers, for a new name of one of this computer."""
    from ..nodes import client
    from .dashboard import FieldErrors

    if not isinstance(label, str):
        return
    titles = draft.titles({device: row["name"] for device, row in _paired().items()})
    rows = {i: client.row_of(seat.device, seat.kind, seat.account) for i, seat in draft.seats.items()}
    names = [device_rows._label(draft, seat, titles.get(seat.device, ""), draft.names.get(i, seat.account) if rows[i] is None else rows[i].label)
             for i, seat in draft.seats.items()]
    if label.casefold() in [name.casefold() for name in names]:
        raise FieldErrors({"label": _TAKEN})


_NO_ANSWER = {BROWSER: "the web chat", CODE: "Qwen Code"}


def _saying(edit: Callable[[places.Draft], None], said: list[str]) -> Callable[[places.Draft], None]:
    """``edit``, and into ``said`` which groups it took their last account from. A group that was edited itself has its own notes."""
    def run(draft: places.Draft) -> None:
        before, idle = draft.known, draft.idle()
        had = {(seat.where, seat.kind) for seat in draft.seats.values()}
        edit(draft)
        _remember(draft)
        said[:] = [f"group {name} has no account that is on for {_NO_ANSWER[kind]} now, so its projects get no answer there"
                   for name, kind in sorted((draft.idle() - idle) & had) if draft.known.group(name) == before.group(name)]

    return run


def _alias(label: str, taken: Collection[str]) -> str:
    from .dashboard import FieldErrors

    folded = label.casefold()
    if not accounts._LABEL.fullmatch(label) or folded == DEFAULT or accounts.is_account_id(folded) or _far(folded):
        raise FieldErrors({"label": "A name has 1 to 40 letters, digits, spaces, dots, dashes or underscores, and starts with a letter or "
                                    "digit."})
    if folded in taken:
        raise FieldErrors({"label": _TAKEN})
    return label


# ---------------------------------------------------------------------------
# What a change asks for


def _group_of(name: str, body: Mapping[str, Any]) -> Group:
    from .dashboard import FieldErrors

    problems = {key: "not a field of a group" for key in body if key not in _GROUP_FIELDS}
    for field in _GROUP_FIELDS:
        # All of them: a list left out would empty it.
        if field not in body:
            problems[field] = f"{field} is missing"
        elif field == "other_projects":
            if not isinstance(body[field], bool):
                problems[field] = f"{field} must be true or false"
        elif not isinstance(body[field], list) or not all(isinstance(item, str) for item in body[field]):
            problems[field] = f"{field} must be a list of text"
    if problems:
        raise FieldErrors(problems)
    lists = {field: tuple(dict.fromkeys(item.strip() for item in body[field])) for field in (BROWSER, CODE, "projects")}
    return Group(name.strip(), **lists, other_projects=body["other_projects"])


def _account_fields(body: Mapping[str, Any]) -> dict[str, Any]:
    from .dashboard import FieldErrors

    kinds = {"label": (str, "text"), "enabled": (bool, "true or false"), "take_over": (bool, "true or false")}
    problems = {key: "only label and enabled (and take_over) can be changed here" for key in body if key not in kinds}
    problems |= {key: f"{key} must be {words}" for key, (kind, words) in kinds.items()
                 if key in body and not isinstance(body[key], kind)}
    if problems:
        raise FieldErrors(problems)
    if not body:
        raise InvalidRequest("nothing to change: send label, enabled or take_over")
    return {key: value.strip() if isinstance(value, str) else value for key, value in body.items()}


def _new_account(body: Mapping[str, Any]) -> dict[str, Any]:
    from .dashboard import FieldErrors

    kind = body.get("kind")
    if kind not in (BROWSER, CODE):
        raise FieldErrors({"kind": f"kind must be {BROWSER} or {CODE}"})
    fields = ("kind", "label", "take_over", *((BROWSER,) if kind == CODE else ()))
    problems = {key: f"not a field of a new {kind} account" for key in body if key not in fields}
    if not isinstance(body.get("label"), str) or not body["label"].strip():
        problems["label"] = "give the account a name"
    if not isinstance(body.get(BROWSER), (str, type(None))):
        problems.setdefault(BROWSER, "browser must be the id of a browser account, or null")
    if not isinstance(body.get("take_over", False), bool):
        problems["take_over"] = "take_over must be true or false"
    if problems:
        raise FieldErrors(problems)
    return {"label": body["label"].strip(), "take_over": body.get("take_over", False), **({"link": body.get(BROWSER)} if kind == CODE else {})}


def _what_goes(body: Mapping[str, Any], kind: str) -> dict[str, bool]:
    from .dashboard import FieldErrors

    delete = "delete_profile" if kind == BROWSER else "delete_credentials"
    fields = (delete, "forget_chats") if kind == BROWSER else (delete,)
    problems = {key: f"a {kind} account has no {key}" for key in body if key not in fields}
    problems |= {key: f"{key} must be true or false" for key in fields if not isinstance(body.get(key, False), bool)}
    if problems:
        raise FieldErrors(problems)
    return {"delete": body.get(delete, False), "forget_chats": body.get("forget_chats", False)}


# ---------------------------------------------------------------------------
# Signing in


async def start_sign_in(known: Accounts, account: Any, get_backend: Callable[[], Awaitable[ChatBackend]],
                        current_backend: Callable[[], ChatBackend | None], signed_in: Callable[[Any, ChatBackend], None], *,
                        asked_by: str | None = None) -> SignIn:
    """Start waiting for a sign-in there; ``account`` None: the default one. ``asked_by``: the paired device it is for, when
    nobody at this computer asked."""
    waits = SIGNINS.waits(DEFAULT if account is None else account.id)
    if account is not None and account.kind == CODE:
        found = SIGNINS.code(RUNTIMES._code_of(account, known))
    else:
        web = DEFAULT_WEB if account is None else RUNTIMES.web(account)
        if account is not None and web.leaving:
            raise AccountConflict(f"{web.label} is being removed")
        if account is None:
            backend = await get_backend()
        else:
            web.unread = web.unread or not web.started  # read once somebody signed in
            backend = web.client()
        if getattr(backend.transport, "open_window", None) is None:
            raise AccountConflict("the default account uses an API key and no Chrome (QWEN_BROWSER=0), so there is no sign-in")
        found = SIGNINS.browser(web, backend.transport, default=current_backend, ready=lambda: signed_in(web, backend))
    if asked_by is not None and not waits:
        _asked_by[found] = asked_by
    return found


# ---------------------------------------------------------------------------
# The routes


def add_routes(router: APIRouter, writes: list[Any], get_backend: Callable[[], Awaitable[ChatBackend]],
               current_backend: Callable[[], ChatBackend | None], signed_in: Callable[[Any, ChatBackend], None]) -> None:
    def only_trusted(request: Request) -> None:
        from .app import _trusted_caller

        if not _trusted_caller(request):
            raise AccountForbidden(_NOT_SHOWN)

    def here(request: Request) -> bool:
        from .local_api import _direct_dashboard

        return _direct_dashboard(request)

    def only_here(request: Request) -> None:
        if not here(request):
            raise AccountForbidden(_NOT_HERE)

    async def body(request: Request) -> dict[str, Any]:
        return await _shown(current_backend(), actions=here(request))

    @contextlib.contextmanager
    def refusals(asked: Iterable[str]) -> Iterator[None]:
        try:
            yield
        except ConfigError as exc:  # not Refused: no such account or group any more, a lock, a file that cannot be used
            refusal = (InvalidRequest if isinstance(exc, account_changes.Refused) else AccountConflict)(_plain(exc, asked))
            refusal.logged = _plain(exc)  # whoever typed an address may read it again, the log may not
            raise refusal from None
        except OSError as exc:
            raise QwenError(f"accounts.json cannot be written ({type(exc).__name__}); nothing was changed") from None

    async def told(request: Request, before: Accounts, after: Accounts, more: Iterable[str] = ()) -> dict[str, Any]:
        result = await body(request)
        lists = {group["name"]: {kind: tuple(group[kind]) for kind in places.KINDS} for group in result["groups"]}  # with those of other computers
        said = [*more, *account_changes.notes(before, after, [replace(g, **lists.get(g.name, {})) for g in after.groups if g not in before.groups])]
        notice = " ".join(f"{text[:1].upper()}{text[1:]}." for text in said)
        return {**result, **({"notice": notice} if notice else {})}

    async def changed(request: Request, edit: Callable[[places.Draft], None], what: str, asked: Iterable[str],
                      more: Callable[[], list[str]] = list) -> dict[str, Any]:
        left: list[str] = []
        with refusals(asked):
            before, after = await asyncio.to_thread(places.change, _saying(edit, left))
        log.info("dashboard: %s", what)
        return await told(request, before, after, [*more(), *left])

    def kept_from(request: Request, draft: places.Draft, name: str, wanted: Mapping[str, Iterable[str]]) -> None:
        """A phone may order a group, but which accounts of other computers are in it is decided here."""
        for kind, ids in wanted.items():
            if {i for i in draft.line(name, kind) if _far(i)} != {i for i in ids if _far(i)}:
                only_here(request)

    def new_home(before: Accounts, draft: places.Draft) -> None:
        """The first group takes the requests that were in none, from the accounts of other computers too."""
        if account_changes.home_group(before) is None:
            draft.gather()

    async def named(account_id: str) -> tuple[Accounts, Any]:
        """The accounts, and the added one with this id."""
        with refusals((account_id,)):
            known = await asyncio.to_thread(accounts.load)
            account = next((a for a in known if a.id == account_id), None)
            if account is None:
                raise account_changes.Missing(f"no account {account_id!r} ({program()} accounts list)")
        return known, account

    async def sign_in(known: Accounts, account: Any) -> None:
        await start_sign_in(known, account, get_backend, current_backend, signed_in)

    @router.get("/ui/api/accounts")
    async def accounts_list(request: Request) -> dict[str, Any]:
        from .app import _trusted_caller

        if _trusted_caller(request, reads=True):
            return await body(request)
        return {**_accounts_body(Accounts(), None, {}, (), current_backend(), trusted=False), "error": _NOT_SHOWN, "moves": []}

    @router.post("/ui/api/accounts", dependencies=writes)
    async def account_add(request: Request) -> dict[str, Any]:
        from .app import _json_body
        from .dashboard import FieldErrors

        only_trusted(request)
        asked = await _json_body(request)
        fields = _new_account(asked)
        add = account_changes.add_browser if asked["kind"] == BROWSER else account_changes.add_code

        def made() -> tuple[Accounts, Accounts, Any]:
            _not_taken(fields["label"], places.look(accounts.load()))
            before, after, account = add(**fields)
            if fields["take_over"] and account_changes.home_group(before) is None:
                places.change(lambda draft: new_home(before, draft))
            return before, after, account

        with refusals(()):
            try:
                before, after, account = await asyncio.to_thread(made)
            except account_changes.Missing:
                raise FieldErrors({BROWSER: "there is no such browser account any more"}) from None
            except account_changes.Refused as exc:  # what is new in the file is the name
                said = _plain(exc, (fields["label"],)).removeprefix(f"{asked['kind']} account {fields['label'][:40]!r}: ")
                raise FieldErrors({"label": said.replace("a label has", "a name has").replace("has this label", "has this name")}) from None
        log.info("dashboard: %s account %s added", account.kind, account.id)
        await sign_in(after, account)
        return {**await told(request, before, after), "added": account.id}

    async def far_login(request: Request, account_id: str, action: str) -> dict[str, Any]:
        """Its own computer opens the window, and ends it."""
        from .nodes_api import _manage

        only_here(request)
        with refusals((account_id,)):
            seat = (await asyncio.to_thread(lambda: places.look(accounts.load()))).need(account_id)
        if not seat.on or not (await asyncio.to_thread(store.config)).routes:
            raise AccountConflict("this account is switched off here. Switch it on first")
        await _manage({"device": seat.device, "kind": seat.kind, "account": seat.account, "action": action})
        return await body(request)

    @router.post("/ui/api/accounts/{account_id}/login", dependencies=writes)
    async def account_login(account_id: str, request: Request) -> dict[str, Any]:
        only_trusted(request)
        if _far(account_id):
            return await far_login(request, account_id, "signin")
        await sign_in(*(Accounts(), None) if account_id == DEFAULT else await named(account_id))
        return await body(request)

    @router.post("/ui/api/accounts/{account_id}/login/cancel", dependencies=writes)
    async def account_login_cancel(account_id: str, request: Request) -> dict[str, Any]:
        only_trusted(request)
        if _far(account_id):
            return await far_login(request, account_id, "cancel_signin")
        if account_id != DEFAULT:
            await named(account_id)
        await SIGNINS.cancel(account_id)
        return await body(request)

    async def far_delete(request: Request, account_id: str, asked: Mapping[str, Any]) -> dict[str, Any]:
        from . import link_api

        only_here(request)
        if asked:
            raise InvalidRequest("its login is on another computer, so nothing of it can be deleted here")
        left, said = [], []

        def remove(draft: places.Draft) -> None:
            device = draft.need(account_id).device
            draft.remove(account_id)
            left[:] = device, not draft.of_device(device)

        with refusals((account_id,)):
            before, after = await asyncio.to_thread(places.change, _saying(remove, said))
        log.info("dashboard: account %s of another computer is not used here any more", account_id)
        device, was_last = left
        if was_last:
            await asyncio.to_thread(lambda: page.drop_links(*(row.id for row in page.links() if row.device == device and row.state == "missing")))
            await link_api.leave(request.app, device)
        return await told(request, before, after, said)

    @router.delete("/ui/api/accounts/{account_id}", dependencies=writes)
    async def account_delete(account_id: str, request: Request) -> dict[str, Any]:
        from .app import _json_body

        only_trusted(request)
        asked = await _json_body(request) if await request.body() else {}
        if account_id == DEFAULT:
            raise InvalidRequest("the default account cannot be removed")
        if _far(account_id):
            return await far_delete(request, account_id, asked)
        _, account = await named(account_id)
        what = _what_goes(asked, account.kind)
        with refusals((account_id,)):
            before, after, said = await removing.remove(account_id, **what)
        log.info("dashboard: %s account %s removed", account.kind, account_id)
        return await told(request, before, after, said)

    @router.put("/ui/api/accounts/groups/{name}", dependencies=writes)
    async def group_put(name: str, request: Request) -> dict[str, Any]:
        from .app import _json_body

        only_trusted(request)
        group = _group_of(name, await _json_body(request))
        lists = {kind: getattr(group, kind) for kind in places.KINDS}
        mine = replace(group, **{kind: tuple(i for i in ids if not _far(i)) for kind, ids in lists.items()})

        def edit(draft: places.Draft) -> None:
            old = draft.known.group(group.name)
            kept_from(request, draft, old.name if old else group.name, lists)
            draft.local(lambda known: account_changes.with_group(known, mine))
            for kind, ids in lists.items():
                draft.order(old.name if old else group.name, kind, ids)

        return await changed(request, edit, f"account group {group.name!r} saved",
                             (group.name, *group.browser, *group.code, *group.projects))

    @router.put("/ui/api/accounts/loose", dependencies=writes)
    async def loose_put(request: Request) -> dict[str, Any]:
        from .app import _json_body

        only_trusted(request)
        only_here(request)
        asked = await _json_body(request)
        if asked.keys() != set(places.KINDS) or not all(isinstance(ids, list) and all(isinstance(i, str) for i in ids) for ids in asked.values()):
            raise InvalidRequest("send browser and code, each a list of account ids")

        def edit(draft: places.Draft) -> None:
            for kind, ids in asked.items():
                for account_id in filter(_far, ids):
                    draft.need(account_id)
                if sorted(ids) != sorted(draft.line(NO_GROUP, kind)):
                    raise AccountConflict("the accounts for requests in no group changed meanwhile, so the order was not saved")
                draft.order(NO_GROUP, kind, ids)

        return await changed(request, edit, "the order for requests in no group saved", ())

    @router.delete("/ui/api/accounts/groups/{name}", dependencies=writes)
    async def group_delete(name: str, request: Request) -> dict[str, Any]:
        only_trusted(request)
        said: list[str] = []

        def edit(draft: places.Draft) -> None:
            group = account_changes.group_named(draft.known, name)
            far = [i for kind in places.KINDS for i in draft.line(group.name, kind) if _far(i)]
            if far:
                only_here(request)
            draft.local(lambda known: account_changes.without_group(known, name))
            home = next((draft.group_of(i) for i in far), None)
            what = "1 account of another computer" if len(far) == 1 else f"{len(far)} accounts of other computers"
            said[:] = [] if not far else [f"{what} {'is' if len(far) == 1 else 'are'} in group {home} now" if home else
                                          f"{what} {'is' if len(far) == 1 else 'are'} in no group now, so nothing goes there"]

        return await changed(request, edit, f"account group {name!r} removed", (name,), lambda: said)

    async def far_patch(request: Request, account_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        only_here(request)
        taken: set[str] = set()
        if "label" in fields:
            shown = await body(request)
            taken = {DEFAULT, *(row["label"].casefold() for kind in places.KINDS for row in shown[kind] if row["id"] != account_id)}

        def edit(draft: places.Draft) -> None:
            draft.need(account_id)
            if "label" in fields:
                draft.aliases[account_id] = _alias(fields["label"], taken)
            if "take_over" in fields:
                draft.take_over(account_id, fields["take_over"])
            if "enabled" in fields:
                draft.switch(account_id, fields["enabled"])

        return await changed(request, edit, f"account {account_id} of another computer changed ({', '.join(sorted(fields))})", (account_id,))

    @router.patch("/ui/api/accounts/{account_id}", dependencies=writes)
    async def account_patch(account_id: str, request: Request) -> dict[str, Any]:
        from .app import _json_body

        only_trusted(request)
        fields = _account_fields(await _json_body(request))
        if account_id == DEFAULT:
            raise InvalidRequest("the default account cannot be renamed or switched off")
        if _far(account_id):
            return await far_patch(request, account_id, fields)
        take_over = fields.pop("take_over", None)

        def edit(draft: places.Draft) -> None:
            before = draft.known
            _not_taken(fields.get("label"), draft)
            draft.local(edited)
            if take_over:
                new_home(before, draft)

        def edited(known: Accounts) -> Accounts:
            known = account_changes.edited(known, account_id, **fields)
            if take_over is None:
                return known
            return account_changes.taking_over(known, account_id) if take_over else replace(
                known, groups=tuple(g.without(account_id) for g in known.groups))

        def chrome_stays() -> list[str]:
            web = RUNTIMES._web.get(account_id)
            open_ = web is not None and web.started and fields.get("enabled") is False
            return [f"it gets no new requests from now on; its Chrome stays open until {product()} stops"] if open_ else []

        return await changed(request, edit, f"account {account_id} changed ({', '.join(sorted([*fields, *(['group'] if take_over is not None else [])]))})",
                             (account_id, str(fields.get("label"))), chrome_stays)

    @router.get("/ui/api/usage/estimate")
    async def usage_estimate(request: Request) -> dict[str, Any]:
        from .app import _trusted_caller

        try:
            found = await asyncio.to_thread(_estimates)
        except ConfigError:
            raise QwenError(f"the record of sends cannot be read; `{program()} usage history` says why") from None
        rows = found["rows"]
        if not _trusted_caller(request, reads=True):
            rows = [row for row in rows if row["account"] == DEFAULT]
        return {**found, "since": _utc(found["since"]),
                "rows": [{**row, "period_start": _utc(row["period_start"])} for row in rows]}
