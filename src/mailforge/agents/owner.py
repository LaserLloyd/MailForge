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


def undoable_since(store: Any, agent_id: str, since_iso: str, max_id: int | None = None) -> list[Any]:
    """The agent's not-yet-undone writes since ``since_iso`` (and with an id up to ``max_id``),
    newest first."""
    sql = ("SELECT * FROM agent_actions WHERE agent_id=? AND outcome='ok' AND undo_ref IS NOT NULL "
           "AND undone_at IS NULL AND op!='undo' AND ts>=?")
    params: list[Any] = [str(agent_id), since_iso]
    if max_id is not None:
        sql += " AND id<=?"
        params.append(int(max_id))
    return store.conn.execute(sql + " ORDER BY id DESC", params).fetchall()


#: Most actions one "Undo everything since" click works through; the rest are counted and
#: left for the next click.
UNDO_SINCE_CAP = 500


def owner_undo_since(store: Any, settings: Any, agent_id: str, since_iso: str, *,
                     max_id: int | None = None, limit: int = UNDO_SINCE_CAP) -> dict[str, Any]:
    """The owner undoes what one agent did since ``since_iso``, newest first.

    ``max_id``: only actions up to this id (what the confirm dialog counted; anything the agent
    does afterwards is not undone). At most ``limit`` actions per run; ``remaining`` says how many
    are left. Each action goes through :func:`owner_undo`, so one the owner (or anyone) changed
    afterwards is refused ("changed since") and left alone; any failure is recorded and counted,
    never reported as done, and never stops the run."""
    from .undo import UndoFailed

    rows = undoable_since(store, agent_id, since_iso, max_id)
    out: dict[str, Any] = {"undone": 0, "left_alone": 0, "failed": 0, "reasons": [],
                           "remaining": max(0, len(rows) - int(limit))}
    for r in rows[: int(limit)]:
        try:
            owner_undo(store, settings, int(r["id"]))
        except UndoFailed as e:
            out["failed"] += 1
            out["reasons"].append(f"#{r['id']}: {e}")
        except (OpConflict, OpInputError, LookupError) as e:
            out["left_alone"] += 1
            out["reasons"].append(f"#{r['id']}: {e}")
        except Exception as e:  # noqa: BLE001 - one bad row must not stop the rest
            out["failed"] += 1
            out["reasons"].append(f"#{r['id']}: {type(e).__name__}: {e}")
        else:
            out["undone"] += 1
    return out
