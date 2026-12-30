"""Short-lived duplicate suppression for Qwen."""

import hashlib
import json
import math
import threading
import time
from collections import OrderedDict
from collections.abc import Callable

from .errors import ProviderError


class Idempotency:
    """One ledger per app. Claim an explicit Idempotency-Key before dispatch.

    Keys are case-sensitive, 1–255 visible ASCII characters. Agent and project
    names are stripped and case-folded. Only a digest of that tuple and its
    expiry are kept. The body is deliberately ignored: any reuse in that scope
    gets 409, even during a send, after a failure or with a different prompt.
    There is no response replay or release on completion.

    Claims last ``ttl`` seconds from admission (not from the last retry), or
    until the app exits. No protection across workers or after expiry, even for
    a still-running request. At capacity new keys get 503 rather than displacing
    live claims. Expired entries are reclaimed on the next valid claim.
    """

    def __init__(self, *, capacity: int = 4096, ttl: float = 7200.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if type(capacity) is not int or capacity < 1:
            raise ValueError("capacity must be a positive integer")
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("ttl must be finite and positive")
        self._capacity = capacity
        self._ttl = ttl
        self._clock = clock
        self._expires: OrderedDict[bytes, float] = OrderedDict()
        self._lock = threading.Lock()

    def claim(self, key: str, *, body: dict, agent: str, project: str) -> None:
        if not isinstance(key, str) or not 1 <= len(key) <= 255 or not all("!" <= c <= "~" for c in key):
            raise ProviderError("invalid_idempotency_key", "Idempotency-Key must be 1–255 visible ASCII characters.", 400)
        scope = agent.strip().casefold(), project.strip().casefold(), key
        digest = hashlib.sha256(json.dumps(scope).encode()).digest()
        with self._lock:
            now = self._clock()
            while self._expires and next(iter(self._expires.values())) <= now:
                self._expires.popitem(last=False)
            if digest in self._expires:
                raise ProviderError("idempotency_conflict", "This Idempotency-Key has already been claimed.", 409)
            if len(self._expires) >= self._capacity:
                raise ProviderError("idempotency_full", "Too many active Idempotency-Key claims. Try again later.", 503)
            self._expires[digest] = now + self._ttl
