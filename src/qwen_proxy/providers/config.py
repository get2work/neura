"""Local, non-secret provider choices."""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from typing import Any

from ..settings import config_dir
from ..settings_store import _write_atomic
from .errors import ProviderError


@dataclass(frozen=True)
class Choices:
    qwen_concurrency: int = 0  # no further limit over TURNS

    def updated(self, changes: dict[str, Any]) -> Choices:
        if not isinstance(changes, dict) or changes.keys() - {"qwen_concurrency"}:
            raise ProviderError("invalid_settings", "Unknown provider setting.", 400)
        limit = changes.get("qwen_concurrency", self.qwen_concurrency)
        if type(limit) is not int or not 0 <= limit <= 64:
            raise ProviderError("invalid_settings", "qwen_concurrency must be an integer from 0 to 64.", 400)
        return Choices(qwen_concurrency=limit)

    @classmethod
    def load(cls) -> Choices:
        try:
            saved = json.loads((config_dir() / "providers.json").read_text(encoding="utf-8"))
            if not isinstance(saved, dict):
                raise ValueError
            # Older files can contain retired options. Only a dashboard write replaces them.
            defaults = cls()
            return defaults.updated({key: saved[key] for key in asdict(defaults) if key in saved})
        except FileNotFoundError:
            pass
        except (OSError, ValueError, RecursionError, ProviderError):
            logging.getLogger(__name__).warning("Cannot read provider settings; using the default concurrency.")
        return cls()

    def save(self) -> None:
        try:
            _write_atomic(config_dir() / "providers.json", json.dumps(asdict(self), indent=2) + "\n")
        except OSError:
            raise ProviderError("settings_unavailable", "Could not save the provider settings.", 503) from None
