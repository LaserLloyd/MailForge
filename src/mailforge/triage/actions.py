"""Quick picks: one-tap actions on one or many rows, each undoable.

Every action snapshots the rows first (``ui_actions``), so Undo puts them back
exactly, cancels any server move the action queued and drops the spam rule it
taught. Nothing here sends mail, and Delete only moves mail to MailForge's
Trash (permanent deletion stays with the Trash holding period).

=========  =====================================================================
later      Seen, keep for later (state Later; read flag set on the server)
done       Handled (state Done; read flag set on the server)
new        Back to New (read flag cleared on the server)
archive    Save: out of the inbox into Saved, kept (state Done)
spam       Spam: out of the inbox into Spam and learn the sender (state Done)
notspam    Not spam: back to the inbox, learn the sender is fine (state Later)
delete     To MailForge's Trash (kept for the holding period; state Done)
file       File a Receipt/Payment into its mailbox folder (queued server move)
restore    "Found in Trash": bring it back (queued server move out of Trash)
leave      "Found in Trash": leave it where it is (hidden from review)
=========  =====================================================================
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

ACTIONS: dict[str, tuple[str, str, str]] = {
    # key: (label, icon, hint)
    "later": ("Later", "schedule", "Seen; keep it in Later"),
    "done": ("Done", "check", "Handled; move it out of New"),
    "new": ("Mark new", "fiber_new", "Put it back in New"),
    "archive": ("Save", "inventory_2", "Keep it in Saved, out of the inbox"),
    "spam": ("Spam", "report", "Move to Spam and learn this sender"),
    "notspam": ("Not spam", "verified", "Back to the inbox; learn this sender is fine"),
    "delete": ("Delete", "delete", "Move to Trash (kept for the holding period)"),
    "file": ("File", "folder", "File into Receipts or Payments"),
    "restore": ("Restore", "restore_from_trash", "Bring it back from Trash"),
    "leave": ("Leave", "block", "Leave it in Trash"),
}
#: Picks a person may put on every row (Settings -> Tags and quick picks).
CONFIGURABLE = ("later", "done", "archive", "spam", "delete", "file")
UNDO_SECONDS = 12
MOVE_DELAY_S = 20.0  # > UNDO_SECONDS: an Undo cancels the move before it runs


@dataclass
class ActionResult:
    action_id: int
    count: int
    message: str


def _ids(ids: Iterable[int]) -> list[int]:
    return sorted({int(i) for i in ids})


def file_role(store: Any, message_id: int) -> str:
    """``receipts`` / ``payments`` for a message tagged that way, else ''."""
    tags = {t["tag"] for t in store.tags_for([int(message_id)]).get(int(message_id), [])}
    if "receipt" in tags:
        return "receipts"
    if "payment" in tags:
        return "payments"
    return ""


def apply(store: Any, action: str, message_ids: Iterable[int], *, role: str = "") -> ActionResult:
    """Run one quick pick. Returns the action id to pass to :func:`undo`."""
    if action not in ACTIONS:
        raise ValueError(f"unknown action {action!r}")
    ids = _ids(message_ids)
    if not ids:
        return ActionResult(0, 0, "Nothing selected")
    before = store.snapshot(ids)
    action_id = store.record_action(action, ids, before)
    n = len(ids)
    if action in {"later", "done", "new"}:
        store.set_triage_state(ids, action)
        msg = {"later": f"{n} moved to Later", "done": f"{n} marked Done",
               "new": f"{n} back in New"}[action]
    elif action == "archive":
        store.set_messages_archived(ids, True)
        msg = f"{n} saved"
    elif action == "spam":
        for mid in ids:
            store.record_screening_feedback(mid, "SPAM", learn_similar=True,
                                            note="quick pick")
        store.set_triage_state(ids, "done")
        msg = f"{n} moved to Spam; the senders are learned"
    elif action == "notspam":
        for mid in ids:
            store.record_screening_feedback(mid, "CONTENT", learn_similar=True,
                                            note="quick pick")
        store.conn.execute(
            f"UPDATE messages SET trashed=0, trashed_at=NULL, trashed_by=NULL, archived=0 "
            f"WHERE id IN ({','.join('?' * n)})", ids)
        store.set_triage_state(ids, "later")
        msg = f"{n} back in the inbox"
    elif action == "delete":
        # A date left from an earlier stay in Trash (Not spam, Save and Restore do
        # not all clear it) must not count: the holding period starts now.
        store.conn.execute(
            f"UPDATE messages SET trashed_at=NULL, trashed_by=NULL WHERE trashed=0 "
            f"AND id IN ({','.join('?' * n)})", ids)
        store.set_messages_trashed(ids, True)
        msg = f"{n} moved to Trash"
    elif action == "file":
        filed = 0
        for mid in ids:
            r = role or file_role(store, mid)
            if not r:
                continue
            store.set_messages_archived([mid], True)
            if store.queue_server_move(mid, r, delay_s=MOVE_DELAY_S, reason=f"file:{r}",
                                       action_id=action_id) is not None:
                filed += 1
        msg = f"{filed} filed" if filed else "Nothing to file (no Receipt or Payment tag)"
    elif action == "restore":
        for mid in ids:
            r = role or file_role(store, mid) or "inbox"
            store.conn.execute(
                "UPDATE messages SET found_in_trash=0, server_deleted_at=NULL, triage_state=?, "
                "archived=? WHERE id=?",
                ("done" if r != "inbox" else "later", 1 if r != "inbox" else 0, mid),
            )
            store.queue_server_move(mid, r, delay_s=MOVE_DELAY_S, reason=f"restore:{r}",
                                    action_id=action_id)
        store.conn.commit()
        msg = f"{n} restored"
    else:  # leave
        store.conn.execute(
            f"UPDATE messages SET found_in_trash=2 WHERE id IN ({','.join('?' * n)}) "
            "AND found_in_trash=1", ids)
        store.conn.commit()
        msg = f"{n} left in Trash"
    store.conn.commit()
    store.finish_action(action_id, ids)
    return ActionResult(action_id, n, msg)


def remind(store: Any, message_ids: Iterable[int], day: str) -> ActionResult:
    """Later, until ``day`` (YYYY-MM-DD). Undoable like every quick pick."""
    from datetime import date

    when = date.fromisoformat(str(day))
    ids = _ids(message_ids)
    if not ids:
        return ActionResult(0, 0, "Nothing selected")
    before = store.snapshot(ids)
    n = store.set_reminder(ids, when.isoformat())  # raises when the mail cannot be put away
    action_id = store.record_action("remind", ids, before)
    store.finish_action(action_id, ids)
    return ActionResult(action_id, n, f"{n} back on {when.strftime('%a')} {when.day} {when.strftime('%b')}")


def undo(store: Any, action_id: int) -> int:
    """Raises ``MoveInProgress`` while a move of the action runs at the provider
    (the caller says so and keeps the Undo bar)."""
    return int(store.undo_action(int(action_id)))


def picks(configured: Iterable[str] | None) -> list[str]:
    out = [p for p in (configured or ()) if p in CONFIGURABLE]
    return list(dict.fromkeys(out)) or ["later", "done", "archive", "spam", "delete"]
