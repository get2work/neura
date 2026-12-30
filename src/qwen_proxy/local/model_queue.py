"""Resolve extra offline comparison models from the service's fresh inventory."""

from __future__ import annotations

import re

from ..providers.errors import ProviderError
from . import compatibility, library, planning, runtime_options, weights
from .config import Config

_FIELDS = {"mode", "engine", "preset", "alias", "model", "revision", "quant", "model_file", "projector",
           "vision", "weights_id"}
_STALE = "A comparison model changed or is unavailable. Refresh the model library."


def _check(condition, message: str = _STALE) -> None:
    if not condition:
        raise ProviderError("local_benchmark", message, 409)


def _files(config: Config, row: dict) -> None:
    files = row.get("files")
    _check(isinstance(files, list) and 0 < len(files) <= 8192 and all(weights._safe_name(name) for name in files))
    _check(len({name.lower() for name in files}) == len(files))
    if config.engine != "llama":
        # MLX may report e.g. '4bit' in inventory, but quant in Config is GGUF-only.
        _check(not config.quant and not config.model_file and not config.vision and row.get("projector") == "")
        if row.get("quant") != "":
            _check(config.engine == "mlx" and config.weights_id
                   and row.get("quant") in ("2bit", "3bit", "4bit", "5bit", "6bit", "8bit"))
        _check(weights._python(dict.fromkeys(files), config.engine) == files)
        return
    _check(config.quant and config.quant == row.get("quant") and config.model_file == files[0])
    _check(row.get("projector") == (config.projector if config.vision else ""))
    _check(all(name.lower().endswith(".gguf") for name in files))
    main = files[:-1] if config.vision else files
    if config.weights_id:
        # Existing folders can contain unlabelled GGUFs that the downloader cannot select.
        _check(main and weights._ordered(main.copy()) == main)
        _check(not any(weights._DRAFT.search(part) for part in main[0].split("/")))
        _check(not config.vision or files[-1].split("/")[-1].lower().startswith("mmproj"))
        return
    base, names = weights._gguf(dict.fromkeys(main), config.quant.lower(), config.model_file)
    _check(names == main)
    if config.vision:
        _check(weights._projector(dict.fromkeys(files), base, config.projector) == (files[-1], config.projector))


def _selection(config: Config, row: dict, remote: bool) -> Config:
    source = row.get("source")
    _check(source in ("managed", "folder", "huggingface"))
    _check(not remote or source == "managed", "Remote comparisons require Neura-managed weights.")
    _check(row.get("complete") is True and row.get("usable") is True)
    _check(type(row.get("bytes")) is int and 0 < row["bytes"] <= 512 * 1024**3)
    settings = row.get("settings")
    _check(isinstance(settings, dict) and settings.keys() == _FIELDS)
    _check(settings["mode"] == "managed" and settings["engine"] == row.get("engine") == config.engine,
           "Choose installed models for the active engine.")
    _check(settings["weights_id"] == ("" if source == "managed" else row["id"]))
    _check(settings["model"] and settings["model"] == row.get("repo"))
    _check(settings["revision"] and settings["revision"] == row.get("revision"))
    selected = config.updated(settings)
    model = compatibility.model_key(selected)
    _check(selected.preset == model)
    _check(not planning._repository(selected, config.engine, model)[1], "Unsupported comparison model format.")
    runtime_options.check(selected, config.engine, config.accelerator)
    try:
        _files(selected, row)
    except weights.WeightError:
        raise ProviderError("local_benchmark", _STALE, 409) from None
    if selected.weights_id:
        _check(library.matches(selected, row))
    return selected


def _same(left: Config, right: Config) -> bool:
    # A second location, alias or projector doesn't change the main weights.
    return (left.resolve(left.engine).lower() == right.model.lower()
            and (not left.revision or left.revision == right.revision)
            and (left.engine != "llama" or left.llama_quant.lower() == right.quant.lower()
                 and (not left.model_file or left.model_file == right.model_file)))


def resolve(config: Config, rows: list[dict], model_ids: list[str], *, remote: bool = False) -> list[Config]:
    """Return extras only. The coordinator checks weights.cached and starts Managed offline."""
    if (not isinstance(model_ids, list) or len(model_ids) > 3 or type(remote) is not bool
            or not all(isinstance(key, str) and re.fullmatch("[0-9a-f]{32}", key) for key in model_ids)
            or len(set(model_ids)) != len(model_ids)):
        raise ProviderError("local_benchmark", "Choose up to three distinct installed model IDs.", 400)
    _check(config.mode == "managed" and config.engine != "auto" and config.accelerator != "auto"
           and not config.memory_override, "Use a resolved managed engine without memory override.")
    _check(not remote or not (config.runtime_id or config.weights_id), "Remote comparisons require managed installations.")
    if not model_ids:
        return []
    _check(isinstance(rows, list) and len(rows) <= 2 * weights._MAX_SELECTIONS)
    extras = []
    for key in model_ids:
        matches = [row for row in rows if isinstance(row, dict) and row.get("id") == key]
        _check(len(matches) == 1)
        selected = _selection(config, matches[0], remote)
        _check(key != config.weights_id and not any(_same(other, selected) for other in [config, *extras]),
               "Choose different weights from the active model and each other.")
        extras.append(selected)
    return extras
