"""Layered secret storage (build spec §0.5, §8).

Credentials never hit disk in plaintext. Primary backend is the OS keyring
(``keyring``); on headless Linux without a Secret Service, we fall back to
``keyrings.cryptfile`` (an encrypted file keyring). In-memory secrets are
always wrapped in ``pydantic.SecretStr`` so they never leak via repr/logs.

Service-name convention (spec §8):
    mailforge.imap.{account_name}
    mailforge.smtp.{account_name}
"""

from __future__ import annotations

import logging
import os
import threading
import time

import keyring
import keyring.backend
import keyring.core
from keyring.errors import KeyringError
from pydantic import SecretStr

log = logging.getLogger(__name__)

_SERVICE_ROOT = "mailforge"
_fallback_configured = False
_installed_fallback: set[int] = set()  # id() of cryptfile fallbacks we installed

# A locked Secret Service (e.g. at boot before the login keyring is unlocked)
# makes keyring calls block forever on an unlock prompt. Bound the wait so
# callers (IMAP listener threads, CLI/UI) fail, back off and retry instead of
# wedging for good. Default 30 s; override with MAILFORGE_KEYRING_TIMEOUT_S.
KEYRING_READ_TIMEOUT_S = 30.0
_TIMEOUT_ENV = "MAILFORGE_KEYRING_TIMEOUT_S"
_bad_env_warned = False


def _timeout_s() -> float:
    """Effective timeout: env override if valid, else KEYRING_READ_TIMEOUT_S."""
    global _bad_env_warned
    raw = os.environ.get(_TIMEOUT_ENV)
    if raw is None or raw == "":
        return KEYRING_READ_TIMEOUT_S
    try:
        v = float(raw)
        if v > 0 and v == v and v != float("inf"):
            return v
    except ValueError:
        pass
    if not _bad_env_warned:
        _bad_env_warned = True
        log.warning("Ignoring invalid %s=%r; using %.0fs", _TIMEOUT_ENV, raw, KEYRING_READ_TIMEOUT_S)
    return KEYRING_READ_TIMEOUT_S


class KeyringTimeout(KeyringError):
    """The credential store did not answer within the timeout."""


class _Call:
    __slots__ = ("done", "value", "exc", "started")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.value: object = None
        self.exc: BaseException | None = None
        self.started = time.monotonic()


# One in-flight call per (op, service, account): a locked keyring leaves the
# worker blocked, and retries must not pile up more threads on the backend.
_inflight: dict[tuple[str, str, str], _Call] = {}
_inflight_lock = threading.Lock()
_warned: set[tuple[str, str]] = set()

# A call blocked on a locked keyring may NEVER return, even after the keyring
# is unlocked (seen 2026-11-02: boot-time reads stayed stuck all night, so two
# IMAP accounts never reconnected). An in-flight call older than the stale
# limit is abandoned and a fresh one started. The limit doubles per
# abandonment (capped) so a keyring that stays locked leaks at most a handful
# of blocked daemon threads per key; any completed call resets it.
KEYRING_STALE_MIN_S = 120.0
KEYRING_STALE_MAX_S = 1800.0
_abandoned: dict[tuple[str, str, str], int] = {}


def _stale_after(key: tuple[str, str, str]) -> float:
    n = _abandoned.get(key, 0)
    return min(KEYRING_STALE_MIN_S * (2 ** min(n, 20)), KEYRING_STALE_MAX_S)


def _run_bounded(op: str, service: str, account: str, fn, *, join: bool, wait: float | None = None):
    """Run ``fn`` on a daemon thread, wait up to the timeout.

    If a call for the same key is already in flight: ``join`` waits on it
    (reads); otherwise (writes, whose value may differ) raise KeyringTimeout.
    """
    timeout = _timeout_s() if wait is None else wait
    key = (op, service, account)
    with _inflight_lock:
        call = _inflight.get(key)
        if call is not None and not call.done.is_set():
            age = time.monotonic() - call.started
            if age > _stale_after(key):
                _abandoned[key] = _abandoned.get(key, 0) + 1
                log.warning(
                    "Credential store call %s for %s/%s stuck for %.0f s; "
                    "abandoning it and trying again",
                    op, service, account, age,
                )
                del _inflight[key]
                call = None
        if call is None:
            call = _Call()
            _inflight[key] = call

            def _work(c: _Call = call) -> None:
                try:
                    c.value = fn()
                except BaseException as e:  # noqa: BLE001 — re-raised in the caller
                    c.exc = e
                finally:
                    with _inflight_lock:
                        if _inflight.get(key) is c:
                            del _inflight[key]
                        _abandoned.pop(key, None)  # the store answered: reset backoff
                    c.done.set()

            threading.Thread(target=_work, name="keyring-" + op, daemon=True).start()
        elif not join:
            raise KeyringTimeout(f"credential store did not answer within {timeout:g} s")
    if not call.done.wait(timeout):
        raise KeyringTimeout(f"credential store did not answer within {timeout:g} s")
    if call.exc is not None:
        raise call.exc
    return call.value


def _get_password_bounded(service: str, account: str, wait: float | None = None) -> str | None:
    try:
        return _run_bounded(
            "get", service, account, lambda: keyring.get_password(service, account), join=True, wait=wait
        )  # type: ignore[return-value]
    except ValueError as e:
        if _is_mac_failure(e):
            raise WrongKeyringPassword(WRONG_PASSWORD_MSG) from None
        raise


class WrongKeyringPassword(KeyringError):
    """The encrypted credential file rejected the supplied password."""


WRONG_PASSWORD_MSG = "wrong password for the credential store"


def _is_mac_failure(exc: BaseException) -> bool:
    return isinstance(exc, ValueError) and "MAC check failed" in str(exc)


def _ensure_backend() -> None:
    """Probe the active keyring; install an encrypted-file fallback if the
    platform backend is unusable (common on headless Linux)."""
    global _fallback_configured
    if _fallback_configured:
        return
    backend = keyring.get_keyring()
    name = backend.__class__.__name__
    if "fail" in name.lower():
        try:
            from keyrings.cryptfile.cryptfile import CryptFileKeyring

            kr = CryptFileKeyring()
            keyring.set_keyring(kr)
            _installed_fallback.add(id(kr))
            log.info("Using encrypted cryptfile keyring fallback.")
        except Exception as e:  # pragma: no cover - environment dependent
            log.warning("No usable keyring backend and cryptfile unavailable: %s", e)
    _fallback_configured = True


def _service(kind: str, account: str) -> str:
    return f"{_SERVICE_ROOT}.{kind}.{account}"


def store_locked(kind: str, account: str) -> bool:
    """True when the last read of this entry got no answer from the credential store (as
    opposed to "there is no such entry")."""
    return (_service(kind, account), account) in _warned


#: A page that lists credentials must open even when the store hangs on an unlock prompt:
#: one short wait, then every entry reads "locked" for a few seconds without asking again.
QUICK_WAIT_S = 1.5
_QUICK_MEMORY_S = 5.0
_quick_locked_at = float("-inf")


def credential_state(kind: str, account: str) -> str:
    """``present``, ``missing`` or ``locked``, answered quickly and without the value."""
    global _quick_locked_at
    if time.monotonic() - _quick_locked_at < _QUICK_MEMORY_S:
        return "locked"
    _ensure_backend()
    service = _service(kind, account)
    try:
        got = _run_bounded("get", service, account, lambda: keyring.get_password(service, account),
                           join=True, wait=QUICK_WAIT_S)
    except KeyringTimeout:
        _quick_locked_at = time.monotonic()
        return "locked"
    except Exception as e:  # noqa: BLE001 - a wrong store password or an unusable backend
        log.debug("credential state unknown for %s/%s: %s", kind, account, type(e).__name__)
        return "locked"
    return "missing" if got is None else "present"


def set_secret(kind: str, account: str, secret: str | SecretStr) -> None:
    _ensure_backend()
    value = secret.get_secret_value() if isinstance(secret, SecretStr) else secret
    service = _service(kind, account)
    try:
        _run_bounded(
            "set", service, account, lambda: keyring.set_password(service, account, value), join=False
        )
    except ValueError as e:
        if _is_mac_failure(e):
            raise WrongKeyringPassword(WRONG_PASSWORD_MSG) from None
        raise


def get_secret(kind: str, account: str, *, wait: float | None = None) -> SecretStr | None:
    """The saved value, or None (missing, or the store did not answer: see :func:`store_locked`).
    ``wait``: seconds to give the store, for an entry that is usually absent."""
    _ensure_backend()
    service = _service(kind, account)
    wkey = (service, account)
    try:
        v = _get_password_bounded(service, account, wait)
    except KeyringTimeout as e:
        if wkey not in _warned:
            _warned.add(wkey)
            log.warning(
                "Credential store locked or unresponsive for %s/%s (%s); "
                "will keep retrying quietly",
                kind, account, e,
            )
        return None
    except KeyringError as e:  # pragma: no cover - environment dependent
        log.error("Keyring read failed for %s/%s: %s", kind, account, e)
        _warned.add(wkey)  # the store said no: "locked", never "no such password"
        return None
    if v is None and _redetect_backend():
        try:
            v = _get_password_bounded(service, account)
        except KeyringError:
            v = None
        if v is not None:
            log.info("Credential store found after re-detecting the keyring backend for %s/%s",
                     kind, account)
    if wkey in _warned:
        _warned.discard(wkey)
        log.info("Credential store reachable again for %s/%s", kind, account)
    return SecretStr(v) if v is not None else None


# keyring decides which backends are viable ONCE per process
# (keyring.backend.get_all_keyring is @once). A service started by the user
# manager before the desktop login has no Secret Service yet, so it caches a
# backend list without it and every later read returns None — even after the
# login keyring is up and unlocked (2026-11-20 boot: all four IMAP listeners
# stayed in backoff until a restart). A miss re-detects the backend, at most
# once per REDETECT_MIN_S.
REDETECT_MIN_S = 30.0
_last_redetect = float("-inf")
_redetect_lock = threading.Lock()


def _auto_detected(backend: object) -> bool:
    """True for the backends keyring's own detection (or our fallback) yields."""
    from keyring.backends import chainer, fail

    return isinstance(backend, (chainer.ChainerBackend, fail.Keyring)) or (
        id(backend) in _installed_fallback
    )


def _redetect_backend() -> bool:
    """Rebuild keyring's viable-backend list and active backend. True if done."""
    global _last_redetect, _fallback_configured
    with _redetect_lock:
        now = time.monotonic()
        if now - _last_redetect < REDETECT_MIN_S:
            return False
        _last_redetect = now
    current = keyring.get_keyring()
    if not _auto_detected(current):
        return False  # a backend someone set on purpose (config, tests): leave it
    before = type(current).__name__

    def _redo() -> None:
        reset = getattr(keyring.backend.get_all_keyring, "reset", None)
        if callable(reset):
            try:
                reset()
            except (AttributeError, KeyError):  # nothing cached yet
                pass
        keyring.core.init_backend()

    try:
        _run_bounded("redetect", "", "", _redo, join=True)
    except Exception as e:  # noqa: BLE001 — a failed probe just means "no change"
        log.debug("keyring backend re-detect failed: %s", e)
        return False
    with _redetect_lock:
        _fallback_configured = False
    _ensure_backend()
    after = type(keyring.get_keyring()).__name__
    if after != before:
        log.info("keyring backend re-detected: %s -> %s", before, after)
    return True


def delete_secret(kind: str, account: str) -> None:
    _ensure_backend()
    service = _service(kind, account)
    try:
        _run_bounded(
            "delete", service, account, lambda: keyring.delete_password(service, account), join=False
        )
    except KeyringTimeout:
        raise
    except KeyringError:
        pass
    except ValueError as e:
        if not _is_mac_failure(e):
            raise
        raise WrongKeyringPassword(WRONG_PASSWORD_MSG) from None


# Convenience wrappers used by mail/* and cli setup-wizard.
def set_imap_secret(account: str, secret: str) -> None:
    set_secret("imap", account, secret)


def get_imap_secret(account: str) -> SecretStr | None:
    return get_secret("imap", account)


def set_smtp_secret(account: str, secret: str) -> None:
    set_secret("smtp", account, secret)


def get_smtp_secret(account: str) -> SecretStr | None:
    return get_secret("smtp", account)
