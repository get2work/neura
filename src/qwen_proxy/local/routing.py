"""Opt-in placement of one local chat on one already verified device."""

from __future__ import annotations

import re
from dataclasses import dataclass, fields

from fastapi import Request, Response

from ..errors import InvalidRequest
from ..providers.adapter import Turn
from ..providers.errors import ProviderError
from ..server import eventlog
from . import compatibility, results, runtime_options
from .config import Config
from .messages import Prepared, prepare
from .service import LocalService

_HEADERS = ("x-local-device", "x-local-route", "x-local-allow", "x-local-bindings")
_GOALS = ("auto", "generation", "quality", "context", "latency", "throughput", "power")
_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


@dataclass(frozen=True)
class Route:
    goal: str
    allowed: tuple[str, ...]
    bindings: dict[str, str] | None = None


def check_fields(request: Request, body: dict) -> None:
    if "x-qp-local-peer" in request.headers:
        raise InvalidRequest("Device requests cannot be forwarded.")
    extra = body.get("extra_body")
    for key in (*body, *request.query_params, *(extra if isinstance(extra, dict) else ())):
        field = re.sub("[-_ ]", "", key.strip().lower())
        if (field.startswith(("localdevice", "localroute", "localallow", "localbinding", "localrouting", "xlocal"))
                or field in ("device", "deviceid", "route", "routing", "allow", "binding", "bindings", "local")):
            raise InvalidRequest("Select a local device with headers only.")
    for key in request.headers:
        name = key.replace("_", "-")
        if name.startswith(("x-local-", "x-localdevice", "x-localroute", "x-localallow", "x-localbinding")) and (
            key not in _HEADERS or request.method != "POST" or request.scope["path"] != "/v1/chat/completions"
        ):
            raise InvalidRequest("Local routing headers require a local chat completion.")


def selection(request: Request, body: dict, *, text: bool) -> Route | None:
    fields = [request.headers.getlist(key) for key in _HEADERS]
    if not any(fields):
        return None
    if any(key.startswith("x-qwen-") for key in request.headers):
        raise InvalidRequest("Device routing cannot be combined with Qwen headers.")
    model = body.get("model")
    if (text or not isinstance(model, str) or len(model) > 70 or "extra_body" in body
            or not re.fullmatch(r"local/[a-z0-9]+(?:[-.][a-z0-9]+)*", model) or "prompt" in body):
        raise InvalidRequest("Device selection requires an explicit local chat model.")
    device, goal, allow, supplied = fields
    counts = len(device), len(goal), len(allow)
    if counts == (1, 0, 0):
        allowed = (device[0],)
    elif counts == (0, 1, 1) and goal[0] in _GOALS:
        allowed = tuple(value.strip(" ") for value in allow[0].split(","))
    else:
        raise InvalidRequest("Use X-Local-Device, or X-Local-Route with X-Local-Allow.")
    if (len(allowed) > 32 or len(set(allowed)) != len(allowed)
            or any(len(key) > 64 or not _ID.fullmatch(key) or key in ("local", "auto", "self") for key in allowed)):
        raise InvalidRequest("Expected distinct local device IDs.")
    bindings = None
    if supplied:
        bindings = {}
        for pair in supplied[0].split(","):
            key, _, value = pair.strip(" ").partition(":")
            if key in bindings or not re.fullmatch("[a-f0-9]{64}", value):
                raise InvalidRequest("Invalid X-Local-Bindings.")
            bindings[key] = value
        if len(supplied) != 1 or bindings.keys() != set(allowed) - {"here"}:
            raise InvalidRequest("Expected one binding per remote device.")
    return Route(goal[0] if goal else "", allowed, bindings)


def current(service: LocalService, config: Config, route: Route | None = None) -> None:
    # Cancel holds the control lock through rollback but cannot retarget an explicit peer.
    peer = route is not None and not route.goal and "here" not in route.allowed
    locked = service._controls.locked() and not (peer and service._cancelling)
    if eventlog.stopping() or service._closed or locked or service.config is not config:
        raise ProviderError("local_stale", "The local server is changing. Check the settings and retry.", 409)


def _prepare(turn: Turn) -> Prepared:
    # Reject malformed inputs before even polling peers. The hub need not host this model.
    limits = Config(vision=True, structured=True, context=1048576, max_tokens=262144)
    try:
        prepared = prepare(turn, limits, turn.body["model"])
    except (TypeError, ValueError, RecursionError):
        raise InvalidRequest("Invalid local request.") from None
    for key in ("temperature", "top_p", "max_tokens"):
        if turn.body.get(key) is None and (key != "max_tokens" or turn.body.get("max_completion_tokens") is None):
            prepared.payload.pop(key, None)
    if prepared.payload["stream"]:
        prepared.payload["stream_options"] = {"include_usage": prepared.include_usage}
    return prepared


def _number(value) -> bool:
    return type(value) in (int, float) and 0 <= value < 1e15


def _metric(data: dict, config: Config, goal: str, prepared: Prepared, latency: float) -> float | None:
    # Not stale can also mean a *proposed* tuning trial. Only use the settings actually loaded.
    loaded = config.updated({"engine": data["engine"], "accelerator": data["accelerator"]})
    settings = results._runtime(loaded)
    key = {"latency": "ttft_ms", "auto": "generation_tps"}.get(goal, results._OBJECTIVES.get(goal))
    for row in data["benchmark"]["results"]:
        if row.get("validated") is not True or row.get("stale") is not False:
            continue
        if (any(row[k] != data[k] for k in ("engine", "version", "accelerator", "revision"))
                or row["repo"] != config.resolve(data["engine"]) or row["context"] != config.context
                or row["quant"] != (config.llama_quant if loaded.engine == "llama" else "")
                or row["workload"] != results._WORKLOAD or row["settings"] != settings):
            continue
        numbers = row["metrics"]
        value = numbers.get(key)
        if not _number(value) or not value:
            continue
        if goal == "context" and (numbers.get("retained") is not True or not prepared.estimated <= value <= config.context):
            continue
        if goal == "quality":
            # Precision of these exact verified weights, not a measured accuracy score.
            bits = re.search(r"(?:^|-)(?:I?Q|BF|F|NVFP)(\d+)", row["quant"], re.I)
            if not bits or int(bits[1]) != value or config.model_file:
                continue
        if goal == "latency":
            return -(latency + value)
        if goal == "auto":
            first = numbers.get("ttft_ms")
            if not _number(first) or not first:
                continue
            # Estimated end-to-end time for the allowed output, not a guaranteed latency.
            output = prepared.payload.get("max_tokens", config.max_tokens)
            return -(latency + first + 1000 * (output - 1) / value)
        return value
    return None


def _score(data: dict, config: Config, goal: str, prepared: Prepared, latency: float) -> tuple | None:
    live = data["telemetry"]
    temperature = live.get("temperature_c")
    free = live.get("ram_available_gb")
    vram = live.get("vram_available_gb")
    if (live.get("pressure") not in (None, "normal", "warning") or live.get("oom")
            or not _number(free) or free < 1
            or data["accelerator"] != "cpu" and vram is not None and (not _number(vram) or not vram)
            or live.get("thermal") not in (None, "normal", "warning")
            or temperature is not None and (not _number(temperature) or temperature >= 95) or not _number(latency)):
        return None
    metric = _metric(data, config, goal, prepared, latency)
    if metric is None:
        return None
    warning = live.get("pressure") == "warning" or live.get("thermal") == "warning" or free < 2
    load = -data["active"] / config.concurrency
    if goal == "quality":
        return metric, not warning, load, -latency
    return not warning, load, metric, -latency


def _identity(data: dict, config: Config, goal: str) -> tuple:
    engine = data["engine"]
    precision = tuple(config.tuning.get(k) for k in ("kv_k", "kv_v", "kv_bits", "kv_dtype"))
    quant = config.llama_quant if engine == "llama" and goal != "quality" else ""
    return (engine, config.resolve(engine), data["revision"], config.model_file, config.preset,
            quant, config.vision, config.projector, precision)


def _verified(data: dict, model: str) -> Config | None:
    if data["state"] != "ready" or data["verified"] is not True or data["model_id"] != model:
        return None
    settings = data["settings"]
    missing = {f.name for f in fields(Config)} - {"url"} - settings.keys()
    # Default both IDs only for pre-inventory peers. Keep their exact settings for the wire recheck.
    if missing and (missing != {"runtime_id", "weights_id"} or "config_stamp" in data):
        return None
    config = Config().updated(settings)
    actual, accelerator = data["engine"], data["accelerator"]
    if (config.mode != "managed" or config.model_id != model or config.engine not in ("auto", actual)
            or accelerator not in ("cpu", "cuda", "rocm", "vulkan", "metal")
            or config.accelerator not in ("auto", accelerator) or data["effective"]["accelerator"] != accelerator
            or data["requested"] != runtime_options.requested(config, actual, accelerator)
            or actual != "llama" and config.quant or not re.fullmatch("[0-9a-f]{40}", data["revision"])
            or config.revision and config.revision != data["revision"]):
        return None
    return config


def _fits(data: dict, config: Config, prepared: Prepared, goal: str) -> bool:
    actual = data["engine"]
    required = compatibility.minimum(actual, config, tools=prepared.uses_tools, structured=prepared.structured)
    output = prepared.payload.get("max_tokens", config.max_tokens)
    vision = any(part["type"] == "image_url" for message in prepared.payload["messages"]
                 if isinstance(message["content"], list) for part in message["content"])
    effective = data["effective"]
    context = effective["context"]
    slots = effective.get("concurrency", config.concurrency)
    if (not compatibility.meets(actual, data["version"], required)
            or context != config.context or slots != config.concurrency
            or prepared.uses_tools and not config.tools or prepared.structured and not config.structured
            or vision and not config.vision
            or type(context) is not int or prepared.estimated + output > context
            or output > config.max_tokens or type(slots) is not int
            or type(data["active"]) is not int or not 0 <= data["active"] <= slots
            or type(data["queued"]) is not int or data["queued"] < 0 or data["benchmark"]["busy"] is not False
            or (goal or not config.queue_timeout) and (data["active"] >= slots or data["queued"])):
        return False
    return True


def _choose(rows: list[dict], route: Route, prepared: Prepared) -> dict:
    ranked = []
    identities = set()
    for key in route.allowed:
        matches = [row for row in rows if row.get("id") == key]
        if len(matches) != 1:
            raise InvalidRequest("Unknown or ambiguous local device.")
        row = matches[0]
        # An offline pairing has no confirmed scopes and cannot be a candidate.
        if route.goal and row.get("paired") is True and row.get("online") is False:
            continue
        if row.get("allow_inference") is not True or route.goal and row.get("allow_automatic") is not True:
            raise ProviderError("forbidden", "This device is not authorized for this operation.", 403)
        if row.get("online") is not True or row.get("error"):
            continue
        data = row["snapshot"]
        config = _verified(data, prepared.payload["model"])
        if not config:
            continue
        identities.add(_identity(data, config, route.goal))
        if not _fits(data, config, prepared, route.goal):
            continue
        if not route.goal:
            return row
        score = _score(data, config, route.goal, prepared, row["latency_ms"])
        if score is not None:
            ranked.append((score, row))
    if len(identities) > 1:
        raise InvalidRequest("The allowed devices have different model builds. Select one explicitly.")
    if ranked:
        best = max(score for score, _ in ranked)
        winners = [row for score, row in ranked if score == best]
        if len(winners) == 1:
            return winners[0]
    raise ProviderError("local_device", "No unambiguous verified device has capacity and the required evidence.", 503)


async def _dispatch(route: Route, service: LocalService, config: Config, prepared: Prepared) -> Response | str:
    from . import devices

    current(service, config, route)
    rows = []
    if "here" in route.allowed:
        here = await service.snapshot()
        rows.append({"id": "here", "snapshot": here, "allow_inference": True, "allow_automatic": True,
                     "online": True, "latency_ms": 0})
    if any(key != "here" for key in route.allowed):
        current(service, config, route)
        if route.bindings is None:
            rows.extend(await devices.overview())
        else:
            remote = await devices.overview(bindings=route.bindings)
            if {row["id"]: row.get("binding") for row in remote} != route.bindings:
                raise devices.stale()
            rows.extend(remote)
    current(service, config, route)
    try:
        chosen = _choose(rows, route, prepared)
    except (ValueError, KeyError, AttributeError, TypeError, RecursionError, OverflowError):
        raise ProviderError("local_device", "Invalid device status.", 503) from None
    if chosen["id"] == "here":
        return "here"
    model = prepared.payload["model"]
    eventlog.note(backend="local", model=model, model_used=model, stream=prepared.payload["stream"])
    return await devices.infer(chosen["id"], prepared.payload, automatic=bool(route.goal), expected=chosen)


async def dispatch(turn: Turn, route: Route, service: LocalService, config: Config) -> Response | None:
    from .adapter import _connected

    current(service, config, route)
    worker = service._worker
    prepared = _prepare(turn)
    try:
        result = await _connected(turn.request.receive, _dispatch(route, service, config, prepared))
    except (InvalidRequest, ProviderError):
        raise
    except Exception:
        raise ProviderError("local_device", "Device routing failed.", 502, uncertain=True) from None
    if result is None:
        raise ProviderError("local_disconnect", "The client disconnected.", 499, uncertain=True)
    if result == "here":
        current(service, config)
        if worker is not service._worker or config.model_id != turn.body["model"]:
            raise ProviderError("local_stale", "The local model changed during routing.", 409)
        return None
    return result
