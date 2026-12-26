"""Rate limits per agent, and the bad-key lockout.

Minute windows are counted in memory (per process); day counts come from the
``agent_actions`` table, so they hold across processes and restarts. The owner
may override any default per agent (``mailforge agents limits``).

Bad keys are counted per presented key id (every local client shares the peer
127.0.0.1, so a per-peer lockout would let one broken seat lock out all
agents) and for the whole API; over the limit, that key id (or the whole API)
is throttled for 60 s. Only failing keys are throttled: a valid key is always
verified and passes. The refusal never says whether the key id exists.
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from typing import Any, Callable

from .store import ago_iso

DEFAULTS: dict[str, int] = {
    "requests_per_min": 120,
    "writes_per_min": 30,
    "ids_per_call": 50,
    "day_tag_state": 500,
    "day_trash": 100,
    "day_spam": 100,
    "day_file_move": 100,
    "day_drafts": 20,
    "day_exports": 5,
    "day_notes": 50,
}

#: Day bucket -> (ops counted, count items (message ids) instead of calls).
DAY_BUCKETS: dict[str, tuple[frozenset[str], bool]] = {
    "day_tag_state": (frozenset({"tag", "state", "mark-read", "archive"}), True),
    "day_trash": (frozenset({"trash"}), True),
    "day_spam": (frozenset({"flag", "notspam"}), True),
    "day_file_move": (frozenset({"file", "move"}), True),
    "day_drafts": (frozenset({"propose", "revise", "reply", "compose"}), False),
    "day_exports": (frozenset({"export-taxes"}), False),
    "day_notes": (frozenset({"note-add"}), False),
}

BAD_KEY_PER_ID_PER_MIN = 10
BAD_KEY_GLOBAL_PER_MIN = 100
LOCKOUT_S = 60


class RateLimited(Exception):
    def __init__(self, message: str, retry_after: int) -> None:
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


def effective(overrides: dict[str, int]) -> dict[str, int]:
    return {**DEFAULTS, **{k: int(v) for k, v in overrides.items() if k in DEFAULTS}}


def bucket_for(op: str) -> str | None:
    for name, (ops, _items) in DAY_BUCKETS.items():
        if op in ops:
            return name
    return None


class Limiter:
    """In-memory minute windows and lockouts. ``clock`` is injectable for tests."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._lock = threading.Lock()
        self._calls: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._bad: dict[str, deque[float]] = defaultdict(deque)
        self._bad_all: deque[float] = deque()
        self._locked: dict[str, float] = {}
        self._locked_all = 0.0

    def reset(self) -> None:
        with self._lock:
            self._calls.clear()
            self._bad.clear()
            self._bad_all.clear()
            self._locked.clear()
            self._locked_all = 0.0

    @staticmethod
    def _trim(q: deque[float], now: float, window: float = 60.0) -> None:
        while q and q[0] <= now - window:
            q.popleft()

    def take(self, agent_id: str, kind: str, limit: int, *, count: bool = True) -> None:
        """Count one call of ``kind`` (requests | writes); RateLimited when over.
        ``count=False`` only asks."""
        now = self.clock()
        with self._lock:
            q = self._calls[(agent_id, kind)]
            self._trim(q, now)
            if len(q) >= max(0, int(limit)):
                retry = int(q[0] + 60 - now) + 1 if q else 60
                raise RateLimited(f"rate limit: at most {limit} {kind} per minute", retry)
            if count:
                q.append(now)

    # ---- bad keys
    def check_lockout(self, key_id: str) -> None:
        now = self.clock()
        with self._lock:
            if self._locked_all > now:
                raise RateLimited("too many failed key checks; try again later",
                                  int(self._locked_all - now) + 1)
            until = self._locked.get(key_id or "?", 0.0)
            if until > now:
                raise RateLimited("too many failed key checks; try again later",
                                  int(until - now) + 1)

    def record_bad_key(self, key_id: str) -> None:
        now = self.clock()
        kid = key_id or "?"
        with self._lock:
            q = self._bad[kid]
            self._trim(q, now)
            q.append(now)
            self._trim(self._bad_all, now)
            self._bad_all.append(now)
            if len(q) >= BAD_KEY_PER_ID_PER_MIN:
                self._locked[kid] = now + LOCKOUT_S
                q.clear()
            if len(self._bad_all) >= BAD_KEY_GLOBAL_PER_MIN:
                self._locked_all = now + LOCKOUT_S
                self._bad_all.clear()


LIMITER = Limiter()


def day_used(store: Any, agent_id: str, bucket: str) -> tuple[int, str | None]:
    """Items (or calls) this agent used in the bucket over the last 24 h, and
    the time of the oldest counted row (for Retry-After)."""
    ops, items = DAY_BUCKETS[bucket]
    ph = ",".join("?" * len(ops))
    count_expr = ("SUM(MAX(1, json_array_length(COALESCE(message_ids,'[]'))))"
                  if items else "COUNT(*)")
    row = store.conn.execute(
        f"SELECT {count_expr} AS n, MIN(ts) AS oldest FROM agent_actions "
        f"WHERE agent_id=? AND outcome='ok' AND op IN ({ph}) AND ts>=?",
        (agent_id, *sorted(ops), ago_iso(86400)),
    ).fetchone()
    return int(row["n"] or 0), row["oldest"]
