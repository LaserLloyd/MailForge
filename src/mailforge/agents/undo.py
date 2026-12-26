"""Undo of agent actions.

The owner may undo any agent action; an agent only its own. An undo is
refused (:class:`OpConflict`, "changed since") when the item is no longer in
the state the action left it in: an agent must never roll back a later human
change. A failed undo (mail purged meanwhile, a finished server move that
cannot be reversed) raises :class:`UndoFailed`: the caller records it with
outcome ``error`` and nothing is reported as undone.

``undo_ref`` kinds (``agent_actions.undo_ref``):

* ``ui_action:<id>``      - triage (state, archive, trash, spam mark, tags, file,
  move): restores the snapshot, cancels pending server moves, moves back
  finished ones (the move back checks the Message-ID first, as every move does).
* ``draft_create:<id>``   - withdraws the draft.
* ``draft_edit:<id>``     - puts the previous text back.
* ``draft_withdraw:<id>`` - brings the withdrawn draft back.
* ``note:<id>``           - deletes the note.
* ``draft_attach:<id>``   - removes the added file, until the owner opens the draft.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from ..db.triage_store import MoveInProgress
from . import store as astore
from .capabilities import parse
from .ops import IMPLICIT, OpConflict, OpInputError, _draft_snapshot

log = logging.getLogger(__name__)

#: Snapshot fields compared for "changed since" (``state_at`` and the like are not).
_COMPARED = ("seen", "archived", "trashed", "trashed_at", "triage_state", "screening_status",
             "screening_source", "found_in_trash", "server_deleted_at", "spam_actor",
             "trashed_by", "remind_on")


class UndoFailed(Exception):
    """The undo could not be done; nothing was reported as undone."""


def _comparable(snaps: list[dict[str, Any]]) -> dict[int, Any]:
    out: dict[int, Any] = {}
    for s in snaps:
        tags = sorted(
            (t["tag"], t["source"], int(t["removed"]), round(float(t["confidence"]), 4))
            for t in s.get("tags", [])
        )
        out[int(s["id"])] = ({k: s.get(k) for k in _COMPARED}, tags)
    return out


def _undo_ui_action(store: Any, action: Any, ui_id: int) -> dict[str, Any]:
    ui = store.conn.execute("SELECT * FROM ui_actions WHERE id=?", (ui_id,)).fetchone()
    if ui is None:
        raise UndoFailed("the action's record is gone")
    if ui["undone_at"]:
        raise OpConflict("already undone")
    ids = [int(i) for i in json.loads(ui["message_ids"])]
    for mid in ids:
        row = store.get_message(mid)
        if row is None or row["purged_at"]:
            raise UndoFailed(f"message {mid} was permanently deleted; nothing can bring it back")
    after = json.loads(action["after_json"] or "[]")
    if _comparable(store.snapshot(ids)) != _comparable(after):
        raise OpConflict("changed since: the mail was changed after this action; undo refused")
    done_moves = store.conn.execute(
        "SELECT * FROM server_moves WHERE action_id=? AND status='done'", (ui_id,)
    ).fetchall()
    for mv in done_moves:
        mid = mv["message_id"]
        row = store.get_message(int(mid)) if mid is not None else None
        if row is None or row["uid"] is None or int(row["uid"]) <= 0:
            raise UndoFailed("the server did not report where the message went, so it cannot "
                             "be moved back automatically; move it back in your mail app")
    try:
        restored = store.undo_action(ui_id)
    except MoveInProgress as e:
        raise OpConflict(f"changed since: {e}") from None
    # A move can finish between the read above and the cancel inside undo_action:
    # take the finished ones again so none is left where the undo did not put it.
    done_moves = store.conn.execute(
        "SELECT * FROM server_moves WHERE action_id=? AND status='done'", (ui_id,)
    ).fetchall()
    moved_back = 0
    for mv in done_moves:
        if store.queue_server_move(int(mv["message_id"]), f"restore:{mv['from_folder']}",
                                   delay_s=0, reason="undo",
                                   undo_of_action=int(action["id"])) is not None:
            moved_back += 1
    return {"restored": restored, "moves_cancelled_or_reversed": len(done_moves),
            "moves_back_queued": moved_back}


def _undo_draft(store: Any, kind: str, did: int, action: Any) -> dict[str, Any]:
    draft = store.get_draft(did)
    if draft is None:
        raise UndoFailed("the draft is gone")
    if draft["human_opened_at"] or int(draft["human_edited"] or 0):
        raise OpConflict("changed since: the owner has opened this draft; undo refused")
    after = json.loads(action["after_json"] or "{}")
    current = _draft_snapshot(store, did)
    if current != after:
        raise OpConflict("changed since: the draft was changed after this action; undo refused")
    if kind == "draft_create":
        flags = json.loads(draft["guardrail_flags"] or "{}") or {}
        flags["withdrawn_by"] = "undo"
        if not store.update_draft_state(did, "REJECTED", expect_states=[current["state"]],
                                        expect_unopened=True, guardrail_flags=flags):
            raise OpConflict("changed since: the draft moved on; undo refused")
        store.revoke_send_authorizations([did])
        return {"draft_id": did, "state": "REJECTED"}
    before = json.loads(action["before_json"] or "{}")
    fields: dict[str, Any] = {"body": before.get("body", ""), "subject": before.get("subject", "")}
    try:
        flags = json.loads(before.get("guardrail_flags") or "{}")
    except ValueError:
        flags = {}
    if isinstance(flags, dict):
        fields["guardrail_flags"] = flags
    if not store.update_draft_state(did, before["state"], expect_states=[current["state"]],
                                    expect_body=current["body"], expect_unopened=True, **fields):
        raise OpConflict("changed since: the draft moved on; undo refused")
    store.revoke_send_authorizations([did])
    return {"draft_id": did, "state": before["state"]}


def _undo_note(store: Any, nid: int, action: Any) -> dict[str, Any]:
    row = store.conn.execute("SELECT title, body FROM agent_notes WHERE id=?", (nid,)).fetchone()
    if row is None:
        raise UndoFailed("the note is gone")
    after = json.loads(action["after_json"] or "{}")
    if row["title"] != after.get("title") or row["body"] != after.get("body"):
        raise OpConflict("changed since: the note was changed; undo refused")
    store.conn.execute("DELETE FROM agent_notes WHERE id=?", (nid,))
    store.conn.commit()
    return {"note_id": nid, "deleted": True}


def _undo_attach(store: Any, fid: int, action: Any) -> dict[str, Any]:
    row = store.conn.execute("SELECT draft_id, sha256 FROM draft_attachments WHERE id=?",
                             (fid,)).fetchone()
    if row is None or int(row["draft_id"]) != int(action["draft_id"] or 0):
        raise UndoFailed("the file is gone")
    if str(row["sha256"]) != json.loads(action["after_json"] or "{}").get("sha256"):
        raise OpConflict("changed since: the file is not the one that was added; undo refused")
    did = int(row["draft_id"])
    if not store.remove_draft_attachment(did, fid, by=f"agent:{action['agent_id']}"):
        raise OpConflict("changed since: the owner has opened this draft; undo refused")
    return {"draft_id": did, "attachment_id": fid, "removed": True}


#: How far back stopping an agent reaches: the delay of a move (20 s) and a slow worker.
QUEUED_WITHIN_S = 60


def cancel_queued(store: Any, agent_id: str, settings: Any = None) -> int:
    """Undo what this agent filed in the last seconds and the mail server has not moved yet
    (its key was revoked, or it was switched off). Mail changed since is left alone."""
    n = 0
    since = (datetime.now(timezone.utc) - timedelta(seconds=QUEUED_WITHIN_S)).isoformat()
    for r in store.conn.execute(
        "SELECT a.id FROM agent_actions a JOIN server_moves v ON a.undo_ref='ui_action:'||v.action_id "
        "WHERE a.agent_id=? AND a.outcome='ok' AND a.undone_at IS NULL AND v.status='pending' "
        "AND a.ts>=? GROUP BY a.id ORDER BY a.id DESC", (str(agent_id), since)).fetchall():
        try:
            undo_action(store, settings, int(r["id"]), by="owner")
            n += 1
        except (LookupError, OpConflict, OpInputError, UndoFailed, sqlite3.Error) as e:
            log.info("queued move of agent %s kept: %s", agent_id, e)
    return n


def undo_action(store: Any, settings: Any, action_id: int, *, by: str,
                agent_id: str | None = None) -> dict[str, Any]:
    """Undo one agent action. ``agent_id`` set = an agent asking (only its own
    actions; any other answers as not found). ``by`` is who asked
    (``owner`` or ``agent:<id>``). Marks the action undone on success."""
    action = astore.get_action(store, action_id)
    if action is None or (agent_id is not None and action["agent_id"] != agent_id):
        raise LookupError("action not found")
    if action["outcome"] != "ok" or not action["undo_ref"]:
        raise OpInputError("this action cannot be undone here")
    if action["undone_at"]:
        raise OpConflict("already undone")
    if agent_id is not None and action["capability"] and action["capability"] != IMPLICIT:
        # An agent whose grant was revoked can no longer undo what it did with it.
        if not astore.has_grant(store, agent_id, str(action["mailbox"] or ""),
                                parse(str(action["capability"]))):
            raise PermissionError(str(action["capability"]))
    kind, _, ref = str(action["undo_ref"]).partition(":")
    ref_id = int(ref)
    if kind == "ui_action":
        result = _undo_ui_action(store, action, ref_id)
    elif kind in ("draft_create", "draft_edit", "draft_withdraw"):
        result = _undo_draft(store, kind, ref_id, action)
    elif kind == "note":
        result = _undo_note(store, ref_id, action)
    elif kind == "draft_attach":
        result = _undo_attach(store, ref_id, action)
    else:  # pragma: no cover - only the kinds above are ever written
        raise OpInputError("this action cannot be undone here")
    store.conn.execute(
        "UPDATE agent_actions SET undone_at=?, undone_by=? WHERE id=? AND undone_at IS NULL",
        (astore.now_iso(), str(by)[:80], int(action_id)),
    )
    store.conn.commit()
    return {"undone": int(action_id), **result}
