"""What only the owner does with agent actions: Undo and Undo everything since.

Kept apart from :mod:`mailforge.agents.gate` on purpose: nothing an agent can reach (the gate,
the API, the bridge) may import this module (pinned by
``test_grid_change_is_owner_session_only_static``). Used by the local command line and the
owner's signed-in Settings and reader pages.
"""

from __future__ import annotations

from typing import Any

from . import store as astore
from .ops import IMPLICIT, OpConflict, OpInputError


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
