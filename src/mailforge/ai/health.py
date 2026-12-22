"""Whether the chosen model answered lately: one small process-wide record.

The inbox shows a quiet "AI unavailable, using rules" when the last model call
failed and none has succeeded since. Nothing here sends anything or blocks
anything; it only remembers the outcome of calls that were made anyway.
"""

from __future__ import annotations

import threading
import time

#: A failure older than this is not shown any more (the next call will say).
STALE_AFTER_S = 900.0

_lock = threading.Lock()
_last_ok: float = 0.0
_last_fail: float = 0.0
_last_reason: str = ""
_service_down: bool = False


def note_ok() -> None:
    global _last_ok
    with _lock:
        _last_ok = time.monotonic()


def note_failure(reason: str = "", *, service: bool = True) -> None:
    """``service=False``: the server answered, but with nothing usable for this one request. That
    says something about the mail in it, not about the server."""
    global _last_fail, _last_reason, _service_down
    with _lock:
        _last_fail = time.monotonic()
        _last_reason = reason
        _service_down = service


def reset() -> None:
    global _last_ok, _last_fail, _last_reason
    _reach.clear()
    with _lock:
        _last_ok = _last_fail = 0.0
        _last_reason = ""


def unavailable(now: float | None = None) -> bool:
    """True when the newest outcome is a failure and it is recent."""
    t = time.monotonic() if now is None else now
    with _lock:
        return _last_fail > _last_ok and (t - _last_fail) < STALE_AFTER_S


def service_failed(seconds: float = STALE_AFTER_S) -> bool:
    """True when the newest outcome is the server itself failing, less than ``seconds`` ago."""
    with _lock:
        return _service_down and _last_fail > _last_ok and time.monotonic() - _last_fail < seconds


def last_reason() -> str:
    with _lock:
        return _last_reason


# ------------------------------------------------------------- reachability
#: A plain TCP connect: no request, no key, no mail text. It only says whether the
#: provider's address answers at all, so the header can say so without asking a model.
_REACH_TTL_S = 15.0
_reach: dict[tuple[str, int], tuple[float, bool]] = {}


def tcp_reachable(url: str, timeout: float = 3.0) -> bool:
    """True when ``url``'s host accepts a connection (cached for 15 seconds). Blocking."""
    import socket
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    if not parts.hostname:
        return False
    port = parts.port or (443 if parts.scheme == "https" else 80)
    key = (parts.hostname, port)
    now = time.monotonic()
    with _lock:
        hit = _reach.get(key)
        if hit and now - hit[0] < _REACH_TTL_S:
            return hit[1]
    try:
        with socket.create_connection(key, timeout=timeout):
            ok = True
    except OSError:
        ok = False
    with _lock:
        _reach[key] = (now, ok)
    return ok
