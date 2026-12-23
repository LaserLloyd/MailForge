"""Agent keys: ``mfk_<key id>_<secret>``.

The key id (8 characters, shown in lists and logs) finds the row; the whole
key is stored only as its SHA-256 (the secret has 256 bits of entropy, so no
slow hash is needed) and compared with :func:`hmac.compare_digest`. A key is
shown once, when issued. Rotate = a new key, the old one valid for a grace
window (default 10 minutes, 0 allowed). Revoke = refused at once. A disabled
agent's keys are all refused (its grants are kept).
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import string
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from .store import AgentError, get_agent, now_iso

PREFIX = "mfk_"
KEY_ID_LEN = 8
_KEY_ID_ALPHABET = string.ascii_lowercase + string.digits
KEY_RE = re.compile(r"^mfk_([a-z0-9]{8})_([A-Za-z0-9_-]{43})$")
DEFAULT_GRACE_S = 600


class KeyRefused(Exception):
    """Generic refusal: never says whether the key id exists."""

    def __init__(self, key_id: str = "") -> None:
        super().__init__("invalid or revoked agent key")
        self.key_id = key_id


@dataclass(frozen=True)
class Identity:
    agent_id: str
    key_id: str
    display_name: str


def _sha(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def presented_key_id(key: str) -> str:
    """The key id part of a presented key (for lockout counting), or ''."""
    m = KEY_RE.match(str(key or "").strip())
    return m.group(1) if m else ""


def issue_key(store: Any, agent_id: str, *, expires_at: str | None = None) -> tuple[str, str]:
    """A new key for ``agent_id``. Returns ``(key, key_id)``; only the hash is kept."""
    if get_agent(store, agent_id) is None:
        raise AgentError(f"no agent {agent_id}")
    for _ in range(10):
        key_id = "".join(secrets.choice(_KEY_ID_ALPHABET) for _ in range(KEY_ID_LEN))
        if store.conn.execute("SELECT 1 FROM agent_keys WHERE key_id=?", (key_id,)).fetchone() is None:
            break
    else:  # pragma: no cover - 36**8 ids
        raise RuntimeError("could not find a free key id")
    key = f"{PREFIX}{key_id}_{secrets.token_urlsafe(32)}"
    assert KEY_RE.match(key)
    store.conn.execute(
        "INSERT INTO agent_keys(agent_id,key_id,secret_sha256,created_at,expires_at) "
        "VALUES(?,?,?,?,?)",
        (str(agent_id), key_id, _sha(key), now_iso(), expires_at),
    )
    store.conn.commit()
    return key, key_id


def rotate_key(store: Any, agent_id: str, *, grace_s: int = DEFAULT_GRACE_S) -> tuple[str, str]:
    """Issue a new key; every older live key stays valid ``grace_s`` seconds more."""
    if grace_s < 0:
        raise AgentError("grace must be 0 or more seconds")
    until = (datetime.now(timezone.utc) + timedelta(seconds=int(grace_s))).isoformat()
    key, key_id = issue_key(store, agent_id)
    store.conn.execute(
        "UPDATE agent_keys SET grace_until=CASE WHEN grace_until IS NULL OR grace_until>? "
        "THEN ? ELSE grace_until END WHERE agent_id=? AND key_id!=? AND revoked_at IS NULL",
        (until, until, str(agent_id), key_id),
    )
    store.conn.commit()
    return key, key_id


def revoke_key(store: Any, agent_id: str, key_id: str | None = None) -> int:
    """Revoke one key, or every live key of the agent."""
    sql = "UPDATE agent_keys SET revoked_at=? WHERE agent_id=? AND revoked_at IS NULL"
    params: list[Any] = [now_iso(), str(agent_id)]
    if key_id:
        sql += " AND key_id=?"
        params.append(key_id)
    cur = store.conn.execute(sql, params)
    store.conn.commit()
    if not any(key_working(k) for k in list_keys(store, agent_id)):
        from .undo import cancel_queued

        cancel_queued(store, agent_id)
    return int(cur.rowcount)


def list_keys(store: Any, agent_id: str) -> list[dict[str, Any]]:
    """Key ids and dates only: never the hash."""
    return [
        {k: r[k] for k in ("key_id", "created_at", "expires_at", "revoked_at", "grace_until",
                           "last_used_at", "last_used_peer")}
        for r in store.conn.execute(
            "SELECT * FROM agent_keys WHERE agent_id=? ORDER BY id", (str(agent_id),))
    ]


def key_state(k: dict[str, Any], now: str | None = None) -> str:
    """``revoked``, ``expired``, ``ended`` (its rotation grace window passed), ``old`` (replaced but
    still working until ``grace_until``) or ``in_use``. Same rules as :func:`verify_key`."""
    now = now or now_iso()
    if k.get("revoked_at"):
        return "revoked"
    if k.get("expires_at") and k["expires_at"] <= now:
        return "expired"
    if k.get("grace_until"):
        return "ended" if k["grace_until"] <= now else "old"
    return "in_use"


def key_working(k: dict[str, Any], now: str | None = None) -> bool:
    return key_state(k, now) in ("in_use", "old")


def verify_key(store: Any, presented: str, *, peer: str = "") -> Identity:
    """The identity behind a presented key, or :class:`KeyRefused`."""
    key = str(presented or "").strip()
    m = KEY_RE.match(key)
    if not m:
        raise KeyRefused("")
    key_id = m.group(1)
    row = store.conn.execute("SELECT * FROM agent_keys WHERE key_id=?", (key_id,)).fetchone()
    # Compare even when the row is missing, so timing does not tell ids apart.
    stored = row["secret_sha256"] if row is not None else "0" * 64
    if not hmac.compare_digest(_sha(key), stored) or row is None:
        raise KeyRefused(key_id)
    now = now_iso()
    if row["revoked_at"] or (row["expires_at"] and row["expires_at"] <= now) \
            or (row["grace_until"] and row["grace_until"] <= now):
        raise KeyRefused(key_id)
    agent = get_agent(store, row["agent_id"])
    if agent is None or agent["disabled_at"]:
        raise KeyRefused(key_id)
    store.conn.execute(
        "UPDATE agent_keys SET last_used_at=?, last_used_peer=? WHERE id=?",
        (now, str(peer or "")[:80], int(row["id"])),
    )
    store.conn.commit()
    return Identity(str(row["agent_id"]), key_id, str(agent["display_name"]))
