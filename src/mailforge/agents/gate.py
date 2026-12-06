"""The one door for agent calls: ``call(store, settings, key, op, mailbox, payload)``.

In order: the data directory is private; the presented key is checked
(always verified; a failing key over the bad-key limit gets 429; disabled
agents and revoked/expired keys are refused alike); the op exists; per-minute limits; the mailbox is one the
agent holds a grant on (otherwise "not found", so a mailbox's existence does
not leak); the op's capability is granted there (otherwise refused, naming
the capability); every message/draft id named is in that mailbox (otherwise
"not found"); the day limit for writes. Then the op runs, and exactly one
``agent_actions`` row is written for the call, whatever its outcome. Writes
are also appended to the hash-chained ``audit_log`` (``actor=agent:<id>``,
``event=agent_action``), so ``mailforge audit-verify`` covers them.

Nothing here (or anywhere an agent can reach) sends mail.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any

from ..bridge_cli import BridgeInputError
from . import store as astore
from .capabilities import Capability
from .keys import KeyRefused, presented_key_id, verify_key
from .limits import LIMITER, RateLimited, bucket_for, day_used, effective
from .undo import UndoFailed
from .ops import (
    IMPLICIT, OPS, Ctx, OpConflict, OpInputError, draft_in_mailbox, ids_of, message_in_mailbox,
)

log = logging.getLogger(__name__)
_DATADIR_CHECKED: set[str] = set()


@dataclass
class GateError(Exception):
    status: int
    code: str
    message: str
    retry_after: int | None = None
    capability: str | None = None

    def __str__(self) -> str:
        return self.message

    def as_json(self) -> dict[str, Any]:
        err: dict[str, Any] = {"code": self.code, "status": self.status, "message": self.message}
        if self.capability:
            err["capability"] = self.capability
        if self.retry_after:
            err["retry_after"] = self.retry_after
        return {"ok": False, "error": err}


def _not_found(what: str = "not found") -> GateError:
    return GateError(404, "not_found", what)


def _check_data_dir(store: Any) -> None:
    """The folder holding the database this call opened must be private (0700,
    files 0600). Checked on the store's own path, never on a default location,
    once per folder per process."""
    from ..security.datadir import DataDirError, ensure_db_folder_private

    db_path = getattr(store, "db_path", None)
    if db_path is None:
        return
    folder = str(db_path.parent)
    if folder in _DATADIR_CHECKED:
        return
    try:
        ensure_db_folder_private(db_path.parent)
    except DataDirError as e:
        raise GateError(500, "unsafe_data_dir", str(e)) from None
    _DATADIR_CHECKED.add(folder)


def authenticate(store: Any, key: str, *, peer: str = "") -> Any:
    """Verify the presented key (always, even during a lockout, so a flood of
    bad keys can never lock out a valid one). Only failures are throttled:
    a failing key that is over the limit gets 429, otherwise 401; both read
    the same whether or not the key id exists."""
    kid = presented_key_id(key)
    try:
        return verify_key(store, key, peer=peer)
    except KeyRefused:
        pass
    try:
        LIMITER.check_lockout(kid)
    except RateLimited as e:
        log.warning("agent key refused: lockout (key id %s)", kid or "?")
        raise GateError(429, "locked_out", str(e), retry_after=e.retry_after) from None
    LIMITER.record_bad_key(kid)
    log.warning("agent key refused (key id %s)", kid or "?")
    raise GateError(401, "unauthorized", "invalid, revoked or disabled agent key")


def _account(settings: Any, mailbox: str) -> Any:
    for a in getattr(settings, "imap_accounts", None) or []:
        if a.name == mailbox:
            return a
    return None


def _site_mailboxes(settings: Any, site: str) -> list[str]:
    return [a.name for a in settings.imap_accounts if a.site_id == site]


def call(
    store: Any, settings: Any, key: str, op: str, mailbox: str, payload: dict[str, Any] | None,
    *, peer: str = "", request_id: str | None = None,
) -> dict[str, Any]:
    """Run one agent op. Returns ``{"ok": True, "data": ..., "action_id": n}``;
    raises :class:`GateError` (with an HTTP-like status) for every refusal."""
    _check_data_dir(store)
    ident = authenticate(store, key, peer=peer)
    agent_id, key_id = ident.agent_id, ident.key_id
    rid = request_id or uuid.uuid4().hex[:16]
    spec = OPS.get(str(op or "").strip().lower())
    row: dict[str, Any] = {"agent_id": agent_id, "key_id": key_id, "op": str(op)[:60],
                           "mailbox": str(mailbox or "")[:120], "request_id": rid}

    def refuse(err: GateError, *, ids: list[int] | None = None, cap: str | None = None) -> None:
        astore.record_action(store, **row, capability=cap, message_ids=ids, outcome="refused",
                             reason=f"{err.status} {err.message}")
        if spec is not None and spec.write:
            _chain(store, agent_id, row["op"], cap, row["mailbox"], ids, "refused", err.message)
        raise err

    if spec is None:
        refuse(GateError(422, "unknown_op", f"unknown op {op!r}"))
    assert spec is not None
    cap = spec.capability.value if spec.capability is not None else IMPLICIT
    row["op"] = spec.name
    payload = dict(payload or {})
    limits = effective(astore.agent_limits(store, agent_id))

    try:
        LIMITER.take(agent_id, "requests", limits["requests_per_min"])
        if spec.write:
            LIMITER.take(agent_id, "writes", limits["writes_per_min"])
    except RateLimited as e:
        refuse(GateError(429, "rate_limited", str(e), retry_after=e.retry_after), cap=cap)

    for bad in spec.forbidden:
        if bad in payload:
            refuse(GateError(422, "invalid_request",
                             f"{bad!r} is not accepted here: the server sets the recipient, "
                             "and agent drafts carry no copies or attachments"), cap=cap)

    ctx_scope: dict[str, Any] = {}
    account = None
    site = ""
    if spec.scope != "agent":
        grants = astore.grants_for(store, agent_id)
        account = _account(settings, mailbox)
        if account is None or str(mailbox) not in grants:
            refuse(_not_found("mailbox not found"), cap=cap)
        assert account is not None and spec.capability is not None
        site = account.site_id
        needed = [mailbox]
        if spec.scope == "site_wide":
            needed = _site_mailboxes(settings, site)
        missing = [m for m in needed if cap not in grants.get(m, {})]
        if missing:
            what = (f"this agent lacks the {cap} capability on mailbox {mailbox}"
                    if missing == [mailbox] else
                    f"{op} covers the whole site, so it needs {cap} on every mailbox of it")
            refuse(GateError(403, "forbidden", what, capability=cap), cap=cap)
        ctx_scope = grants[mailbox].get(cap) or {}

    try:
        ids = ids_of(payload, spec.message_ids, limits["ids_per_call"])
    except OpInputError as e:
        refuse(GateError(422, "invalid_request", str(e)), cap=cap)
    ctx = Ctx(store=store, settings=settings, agent_id=agent_id, key_id=key_id,
              mailbox=str(mailbox or ""), site=site,
              account_username=str(getattr(account, "username", "") or ""), scope=ctx_scope)
    if spec.scope in ("message", "site"):
        for mid in ids:
            if message_in_mailbox(ctx, mid) is None:
                refuse(_not_found("message_id not found"), ids=ids, cap=cap)
        if spec.draft_id and "draft_id" in payload:
            try:
                did = int(payload["draft_id"])
            except (TypeError, ValueError):
                refuse(GateError(422, "invalid_request", "draft_id must be an integer"), cap=cap)
            if draft_in_mailbox(ctx, did) is None:
                refuse(_not_found("draft_id not found"), cap=cap)

    bucket = bucket_for(spec.name)
    if bucket is not None:
        used, oldest = day_used(store, agent_id, bucket)
        wanted = max(1, len(ids)) if bucket not in ("day_drafts", "day_exports") else 1
        if used + wanted > limits[bucket]:
            refuse(GateError(429, "rate_limited",
                             f"daily limit {bucket} reached ({used} of {limits[bucket]} in 24 h)",
                             retry_after=_retry_after(oldest)), ids=ids, cap=cap)

    try:
        data = spec.handler(ctx, payload)
    except PermissionError as e:
        refuse(GateError(403, "forbidden", f"this agent lacks the {e} capability for that target",
                         capability=str(e)), ids=ids, cap=cap)
    except LookupError as e:
        refuse(_not_found(str(e) or "not found"), ids=ids, cap=cap)
    except OpConflict as e:
        refuse(GateError(409, "conflict", str(e)), ids=ids, cap=cap)
    except (OpInputError, BridgeInputError, ValueError) as e:
        refuse(GateError(422, "invalid_request", str(e)), ids=ids, cap=cap)
    except GateError:
        raise
    except UndoFailed as e:
        astore.record_action(store, **row, capability=cap, message_ids=ids, outcome="error",
                             reason=str(e), after={"undo_of": payload.get("action_id")})
        _chain(store, agent_id, spec.name, cap, row["mailbox"], ids, "error", str(e))
        raise GateError(409, "undo_failed", f"undo failed: {e}") from None
    except Exception as e:  # noqa: BLE001 - recorded, then reported without internals
        log.exception("agent op %s failed", spec.name)
        astore.record_action(store, **row, capability=cap, message_ids=ids, outcome="error",
                             reason=f"{type(e).__name__}")
        if spec.write:
            _chain(store, agent_id, spec.name, cap, row["mailbox"], ids, "error", type(e).__name__)
        raise GateError(500, "internal_error", "the operation failed; see the MailForge log") \
            from None

    touched = ctx.message_ids or ids
    action_id = astore.record_action(
        store, **row, capability=cap, message_ids=touched or None, draft_id=ctx.draft_id,
        outcome="ok", before=ctx.before, after=ctx.after, undo_ref=ctx.undo_ref,
    )
    if spec.write:
        _chain(store, agent_id, spec.name, cap, row["mailbox"], touched, "ok", "",
               action_id=action_id)
    return {"ok": True, "data": data, "action_id": action_id}


def _retry_after(oldest: str | None) -> int:
    from datetime import datetime, timedelta, timezone

    if not oldest:
        return 3600
    try:
        when = datetime.fromisoformat(oldest) + timedelta(days=1)
    except ValueError:
        return 3600
    return max(1, int((when - datetime.now(timezone.utc)).total_seconds()) + 1)


def _chain(store: Any, agent_id: str, op: str, cap: str | None, mailbox: str,
           ids: list[int] | None, outcome: str, reason: str, *, action_id: int | None = None) -> None:
    from ..audit.log import AuditLog

    AuditLog(store).record(
        actor=f"agent:{agent_id}", event="agent_action", subject_table="agent_actions",
        subject_id=action_id,
        detail={"op": op, "capability": cap or "", "mailbox": mailbox,
                "message_ids": list(ids or [])[:50], "outcome": outcome, "reason": reason[:200]},
    )


def owner_undo(store: Any, settings: Any, action_id: int) -> dict[str, Any]:
    """The owner undoes any agent action (local CLI; later the UI session).
    The undo is itself recorded, with outcome ``error`` when it fails."""
    from ..audit.log import AuditLog
    from .undo import UndoFailed, undo_action

    action = astore.get_action(store, action_id)
    agent_id = action["agent_id"] if action is not None else None
    base = {"agent_id": agent_id, "key_id": None, "op": "undo", "capability": IMPLICIT,
            "mailbox": action["mailbox"] if action is not None else None,
            "after": {"undo_of": int(action_id), "by": "owner"}}
    try:
        result = undo_action(store, settings, action_id, by="owner")
    except UndoFailed as e:
        astore.record_action(store, **base, outcome="error", reason=str(e))
        AuditLog(store).record(actor="user", event="agent_action", subject_table="agent_actions",
                               subject_id=int(action_id),
                               detail={"op": "undo", "outcome": "error", "reason": str(e)[:200]})
        raise
    except (OpConflict, OpInputError, LookupError) as e:
        astore.record_action(store, **base, outcome="refused", reason=str(e))
        raise
    astore.record_action(store, **base, outcome="ok")
    AuditLog(store).record(actor="user", event="agent_action", subject_table="agent_actions",
                           subject_id=int(action_id), detail={"op": "undo", "outcome": "ok"})
    return result


def undoable_since(store: Any, agent_id: str, since_iso: str) -> list[Any]:
    """The agent's not-yet-undone writes since ``since_iso``, newest first."""
    return store.conn.execute(
        "SELECT * FROM agent_actions WHERE agent_id=? AND outcome='ok' AND undo_ref IS NOT NULL "
        "AND undone_at IS NULL AND op!='undo' AND ts>=? ORDER BY id DESC",
        (str(agent_id), since_iso),
    ).fetchall()


def owner_undo_since(store: Any, settings: Any, agent_id: str, since_iso: str) -> dict[str, Any]:
    """The owner undoes everything one agent did since ``since_iso``, newest first.

    Each action goes through :func:`owner_undo`, so one the owner (or anyone) changed
    afterwards is refused ("changed since") and left alone; a failure is recorded and
    counted, never reported as done. Returns the counts and the reason of every miss."""
    from .undo import UndoFailed

    out: dict[str, Any] = {"undone": 0, "left_alone": 0, "failed": 0, "reasons": []}
    for r in undoable_since(store, agent_id, since_iso):
        try:
            owner_undo(store, settings, int(r["id"]))
        except UndoFailed as e:
            out["failed"] += 1
            out["reasons"].append(f"#{r['id']}: {e}")
        except (OpConflict, OpInputError, LookupError) as e:
            out["left_alone"] += 1
            out["reasons"].append(f"#{r['id']}: {e}")
        else:
            out["undone"] += 1
    return out


__all__ = ["GateError", "authenticate", "call", "owner_undo", "owner_undo_since",
           "undoable_since", "Capability"]
