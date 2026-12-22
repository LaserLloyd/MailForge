"""The database, Undo and the audit log when things go wrong."""

from __future__ import annotations

import sqlite3
import threading

import pytest

from mailforge.audit.log import AuditLog, verify_chain
from mailforge.db.store import open_store, register_sites
from mailforge.db.triage_store import UndoRefused
from mailforge.triage import actions as A

from _agentkit import inbound


@pytest.fixture(autouse=True)
def _sites():
    register_sites(["main", "shop"])
    yield
    register_sites(["main", "shop"])


@pytest.fixture
def store(tmp_path):
    with open_store(tmp_path / "s.db") as s:
        yield s


# ------------------------------------------------------------------ connection
def test_one_locked_write_does_not_wedge_the_connection(store):
    mid = inbound(store)
    store.conn.execute("PRAGMA busy_timeout=50")
    with open_store(store.db_path, init=False) as other:
        other.conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError):
            store.mark_messages_seen([mid])
        assert not store.conn.in_transaction
        store.get_message(mid)
        other.set_triage_meta("k", "v")  # commits: the first connection's view is now old
        store.mark_messages_seen([mid])
        assert store.triage_meta("k") == "v" and store.get_message(mid)["seen"] == 1


def test_a_full_disk_leaves_nothing_half_written(store):
    mid = inbound(store)
    pages = store.conn.execute("PRAGMA page_count").fetchone()[0]
    store.conn.execute(f"PRAGMA max_page_count={pages}")
    with pytest.raises(sqlite3.OperationalError):
        store.create_manual_draft("a@example.test", "b@example.test", "s", "x" * 500_000)
    assert not store.conn.in_transaction
    store.conn.execute(f"PRAGMA max_page_count={pages + 500}")
    store.mark_messages_seen([mid])
    assert store.list_manual_drafts() == []


def test_a_site_added_after_the_upgrade_still_starts(tmp_path):
    """An old database (a CHECK on site ids) that this version already upgraded."""
    path = tmp_path / "old.db"
    with open_store(path) as s:
        s.conn.execute("PRAGMA foreign_keys=OFF")
        for t in ("accounts", "drafts"):
            sql = s.conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (t,)).fetchone()[0]
            s.conn.execute(sql.replace(
                "site_id TEXT NOT NULL DEFAULT 'main'",
                "site_id TEXT NOT NULL DEFAULT 'main' CHECK (site_id IN ('main','shop'))",
            ).replace(f"TABLE {t}", f"TABLE {t}_n", 1))
            s.conn.execute(f"DROP TABLE {t}")
            s.conn.execute(f"ALTER TABLE {t}_n RENAME TO {t}")
        s.conn.execute("CREATE TABLE accounts__rebuild (id INTEGER)")  # an earlier failed try
        did = s.create_draft(None, "t", "b@example.test", "s", "kept", "DRAFT", site_id="main")
        s.mark_draft_human_opened(did)
    register_sites(["main", "shop", "third"])
    with open_store(path) as s:
        row = s.get_draft(did)
        assert row["body"] == "kept" and row["human_opened_at"]
        s.create_draft(None, "t", "b@example.test", "s", "new site", "DRAFT", site_id="third")


# ------------------------------------------------------------------ undo
def test_undo_of_spam_brings_the_reply_draft_back(store):
    mid = inbound(store)
    did = store.create_draft(mid, "t", "customer@example.test", "Re", "half written", "DRAFT",
                             {"a": 1})
    other = store.create_draft(mid, "t", "customer@example.test", "Re", "thrown away", "DRAFT")
    store.update_draft_state(other, "REJECTED", expect_states=["DRAFT"])
    res = A.apply(store, "spam", [mid])
    assert store.get_draft(did)["state"] == "REJECTED"
    assert A.undo(store, res.action_id) == 1
    row = store.get_draft(did)
    assert (row["state"], row["body"], row["guardrail_flags"]) == ("DRAFT", "half written", '{"a": 1}')
    assert store.get_draft(other)["state"] == "REJECTED"  # not the one the owner discarded


def test_undo_never_rolls_back_a_later_action(store):
    mid = inbound(store)
    first = A.apply(store, "later", [mid])
    second = A.apply(store, "archive", [mid])
    with pytest.raises(UndoRefused, match="changed again"):
        A.undo(store, first.action_id)
    assert store.get_message(mid)["archived"] == 1
    assert A.undo(store, second.action_id) == 1  # newest first works
    assert A.undo(store, first.action_id) == 1
    assert A.undo(store, first.action_id) == 0  # and only once
    assert store.get_message(mid)["triage_state"] == "new"


def test_undo_after_a_permanent_delete_says_so(store):
    mid = inbound(store)
    res = A.apply(store, "delete", [mid])
    store.purge_messages([mid])
    with pytest.raises(UndoRefused, match="permanently deleted"):
        A.undo(store, res.action_id)


def test_undo_of_a_finished_move_moves_the_mail_back(store):
    mid = inbound(store)
    res = A.apply(store, "file", [mid], role="receipts")
    move = store.conn.execute("SELECT id FROM server_moves").fetchone()["id"]
    store.claim_server_move(move)
    store.record_server_move(move, ok=True, to_folder="Receipts", new_uid=9)
    assert A.undo(store, res.action_id) == 1
    back = store.conn.execute("SELECT * FROM server_moves ORDER BY id DESC").fetchone()
    assert (back["to_role"], back["from_uid"], back["status"]) == ("restore:INBOX", 9, "pending")


# ------------------------------------------------------------------ audit log
def _entries(store, n):
    for i in range(n):
        AuditLog(store).record("user", "approval", detail={"i": i})


def test_deleting_the_newest_audit_rows_is_found_and_stays_found(store):
    _entries(store, 5)
    assert verify_chain(store.db_path) == (True, 5, None)
    store.conn.execute("DELETE FROM audit_log WHERE id>2")
    store.conn.commit()
    assert verify_chain(store.db_path) == (False, 2, 2)
    _entries(store, 4)  # later rows reuse the ids and must not hide the gap
    ok, _n, bad = verify_chain(store.db_path)
    assert not ok and bad == 2


def test_deleting_the_whole_audit_log_is_found(store):
    _entries(store, 3)
    store.conn.execute("DELETE FROM audit_log")
    store.conn.commit()
    assert verify_chain(store.db_path) == (False, 0, 0)


def test_an_audit_log_from_before_the_head_record_still_verifies(store):
    _entries(store, 3)
    store.conn.execute("DROP TABLE audit_head")
    store.conn.commit()
    assert verify_chain(store.db_path) == (True, 3, None)
    with open_store(store.db_path) as s:
        _entries(s, 1)
    assert verify_chain(store.db_path) == (True, 4, None)


def test_verifying_while_others_write_is_not_a_false_alarm(store):
    bad = []

    def write():
        with open_store(store.db_path, init=False) as s:
            _entries(s, 25)

    writers = [threading.Thread(target=write) for _ in range(3)]
    for w in writers:
        w.start()
    while any(w.is_alive() for w in writers):
        if not verify_chain(store.db_path)[0]:
            bad.append(1)
    for w in writers:
        w.join()
    assert not bad and verify_chain(store.db_path) == (True, 75, None)
