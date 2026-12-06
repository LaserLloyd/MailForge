"""New / Later / Done: transitions, the IMAP read-flag mapping, migration,
quick picks and Undo."""

from __future__ import annotations

import shutil
from datetime import datetime, timedelta, timezone

import pytest

from mailforge.db.store import open_store
from mailforge.triage import actions as A

from _triage_data import build_store


@pytest.fixture
def mailbox(tmp_path):
    store, ids = build_store(tmp_path / "s.db")
    yield store, ids
    store.close()


def _row(store, mid):
    return store.get_message(mid)


def test_new_mail_is_new_and_opening_moves_it_to_later(mailbox):
    store, ids = mailbox
    assert _row(store, ids["friend"])["triage_state"] == "new"
    store.mark_messages_seen([ids["friend"]], True)
    r = _row(store, ids["friend"])
    assert r["triage_state"] == "later" and r["seen"] == 1 and r["seen_sync_pending"] == 1


def test_state_maps_onto_the_server_read_flag(mailbox):
    store, ids = mailbox
    mid = ids["invoice"]
    store.conn.execute("UPDATE messages SET seen_sync_pending=0 WHERE id=?", (mid,))
    store.set_triage_state([mid], "done")
    r = _row(store, mid)
    assert (r["seen"], r["seen_sync_pending"]) == (1, 1)  # \Seen set at the provider
    store.conn.execute("UPDATE messages SET seen_sync_pending=0 WHERE id=?", (mid,))
    store.set_triage_state([mid], "later")
    assert _row(store, mid)["seen_sync_pending"] == 0  # already \Seen: nothing to push
    store.set_triage_state([mid], "new")
    r = _row(store, mid)
    assert (r["seen"], r["seen_sync_pending"]) == (0, 1)  # \Seen cleared
    with pytest.raises(ValueError):
        store.set_triage_state([mid], "archived")


def test_server_read_flag_adopted_as_later(mailbox):
    store, ids = mailbox
    mid = ids["newsletter"]
    acc = _row(store, mid)["account_id"]
    store.adopt_server_seen(acc, "INBOX", [_row(store, mid)["uid"]])
    assert _row(store, mid)["triage_state"] == "later"


def test_counts_per_state(mailbox):
    store, ids = mailbox
    counts = store.state_counts()
    assert counts == {"new": 6, "later": 2, "done": 0}
    A.apply(store, "done", [ids["friend"]])
    assert store.state_counts() == {"new": 5, "later": 2, "done": 1}


@pytest.mark.parametrize("action,check", [
    ("later", lambda r: r["triage_state"] == "later"),
    ("done", lambda r: r["triage_state"] == "done"),
    ("archive", lambda r: r["archived"] == 1 and r["triage_state"] == "done"),
    ("spam", lambda r: r["screening_status"] == "SPAM" and r["triage_state"] == "done"),
    ("delete", lambda r: r["trashed"] == 1 and r["purged_at"] is None),
])
def test_quick_picks_apply_and_undo_restores_everything(mailbox, action, check):
    store, ids = mailbox
    targets = [ids["spammy"], ids["newsletter"]]
    before = [dict(_row(store, m)) for m in targets]
    tags_before = store.tags_for(targets)
    res = A.apply(store, action, targets)
    assert res.count == 2 and all(check(_row(store, m)) for m in targets)
    assert A.undo(store, res.action_id) == 2
    for m, b in zip(targets, before):
        r = _row(store, m)
        for k in ("seen", "archived", "trashed", "triage_state", "screening_status"):
            assert r[k] == b[k], (action, k)
    assert {k: {t["tag"] for t in v} for k, v in store.tags_for(targets).items()} == \
        {k: {t["tag"] for t in v} for k, v in tags_before.items()}
    assert A.undo(store, res.action_id) == 0  # once only


def test_spam_teaches_the_sender_and_undo_forgets_it(mailbox):
    store, ids = mailbox
    res = A.apply(store, "spam", [ids["spammy"]])
    n = "SELECT COUNT(*) FROM message_screening_feedback WHERE learn_similar=1"
    assert store.conn.execute(n).fetchone()[0] == 1
    A.undo(store, res.action_id)
    assert store.conn.execute(n).fetchone()[0] == 0


def test_delete_is_never_purged_inside_the_undo_window(mailbox):
    store, ids = mailbox
    A.apply(store, "spam", [ids["spammy"]])
    A.apply(store, "delete", [ids["spammy"]])
    assert ids["spammy"] not in store.trash_due_ids(retention_days=60)
    old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    store.conn.execute("UPDATE messages SET trashed_at=? WHERE id=?", (old, ids["spammy"]))
    assert ids["spammy"] in store.trash_due_ids(retention_days=60)


def test_file_queues_a_move_that_undo_cancels(mailbox):
    store, ids = mailbox
    res = A.apply(store, "file", [ids["receipt_coffee"], ids["friend"]])
    assert res.message == "1 filed"
    mv = store.conn.execute("SELECT to_role, status, due_at FROM server_moves").fetchall()
    assert [(m["to_role"], m["status"]) for m in mv] == [("receipts", "pending")]
    assert store.due_server_moves() == []  # waits out the undo window
    A.undo(store, res.action_id)
    assert store.conn.execute("SELECT status FROM server_moves").fetchone()[0] == "cancelled"


def test_migration_on_a_realistic_store_copy(tmp_path):
    """A store written by the previous release (no triage columns) migrates
    locally: unread -> New, recently read -> Later, old read / saved / deleted
    / spam -> Done; the server is never asked to change anything."""
    import sqlite3

    src, ids = build_store(tmp_path / "old.db")
    now = datetime.now(timezone.utc)
    src.conn.execute("UPDATE messages SET received_at=? WHERE id=?",
                     ((now - timedelta(days=90)).isoformat(), ids["tax_form"]))
    src.conn.execute("UPDATE messages SET archived=1, seen=1 WHERE id=?", (ids["friend"],))
    src.conn.execute("UPDATE messages SET screening_status='SPAM' WHERE id=?", (ids["spammy"],))
    src.conn.commit()
    src.close()
    copy = tmp_path / "copy.db"
    shutil.copy(tmp_path / "old.db", copy)
    con = sqlite3.connect(copy)
    con.execute("DROP INDEX IF EXISTS msg_triage_state")
    for col in ("triage_state", "state_at", "preview", "tagged_version", "unsubscribe",
                "found_in_trash", "move_target"):
        con.execute(f"ALTER TABLE messages DROP COLUMN {col}")
    con.execute("DROP TABLE IF EXISTS triage_meta")
    con.execute("UPDATE messages SET seen_sync_pending=0")
    con.commit()
    con.close()
    store = open_store(copy)
    try:
        assert store.triage_meta("states_migrated")  # ran once, on open
        counts = store.state_counts(include_hidden=True)
        st = {m: _row(store, i)["triage_state"] for m, i in ids.items()}
        assert st["receipt_coffee"] == "new"  # unread
        assert st["vendor_noword"] == "done"  # read 40 days ago
        assert st["tax_form"] == "done"  # read 90 days ago
        assert st["friend"] == "done" and st["spammy"] == "done"
        assert sum(counts.values()) == len(ids)
        pending = store.conn.execute(
            "SELECT COUNT(*) FROM messages WHERE seen_sync_pending=1").fetchone()[0]
        assert pending == 0  # nothing pushed to the server by the migration
        store.set_triage_state([ids["receipt_coffee"]], "done")
        store.close()
        store = open_store(copy)  # reopening must not migrate again
        assert _row(store, ids["receipt_coffee"])["triage_state"] == "done"
    finally:
        store.close()
