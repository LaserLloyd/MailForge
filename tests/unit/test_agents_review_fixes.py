"""Fixes from the independent security review of the agents core (S3)."""

from __future__ import annotations

import json

import pytest
from _agentkit import _registry_and_limits  # noqa: F401  (autouse fixture)
from _agentkit import agent, inbound, ok, refused, settings

from mailforge.db.store import open_store


# ---------------------------------------------------------------- M1
def test_m1_agent_restores_only_its_own_trash(tmp_path):
    s = settings()
    with open_store(tmp_path / "m1.db") as store:
        owner_bin = inbound(store, uid=1)
        screener = inbound(store, uid=2)
        mine = inbound(store, uid=3)
        key = agent(store, "bot", {"sales": ["trash"]})
        store.set_messages_trashed([owner_bin], True)  # the owner's bin
        store.set_messages_trashed([screener], True, actor="screener")
        ok(store, s, key, "trash", "sales", {"ids": [mine]})
        out = ok(store, s, key, "trash", "sales",
                 {"ids": [owner_bin, screener, mine], "trashed": False})
        assert out["data"]["changed"] == [mine]
        assert {r["id"] for r in out["data"]["refused"]} == {owner_bin, screener}
        assert store.get_message(owner_bin)["trashed"] == 1
        assert store.get_message(screener)["trashed"] == 1
        assert store.get_message(mine)["trashed"] == 0


# ---------------------------------------------------------------- M2
def _file_move(store, s, key, mid):
    out = ok(store, s, key, "file", "sales", {"ids": [mid], "role": "receipts"})
    mv = store.conn.execute("SELECT id FROM server_moves ORDER BY id DESC").fetchone()
    return out["action_id"], int(mv["id"])


def test_m2_undo_cancels_before_claim_and_late_finish_changes_nothing(tmp_path):
    s = settings()
    with open_store(tmp_path / "m2a.db") as store:
        mid = inbound(store)
        key = agent(store, "bot", {"sales": ["file"]})
        aid, move = _file_move(store, s, key, mid)
        ok(store, s, key, "undo", "", {"action_id": aid})
        assert store.claim_server_move(move) is False  # cancelled: the worker skips it
        store.record_server_move(move, ok=True, to_folder="Receipts", new_uid=9)
        row = store.get_message(mid)
        assert row["folder"] == "INBOX"
        st = store.conn.execute("SELECT status FROM server_moves WHERE id=?", (move,)).fetchone()
        assert st["status"] == "cancelled"


def test_m2_undo_refused_while_move_is_running(tmp_path):
    s = settings()
    with open_store(tmp_path / "m2b.db") as store:
        mid = inbound(store)
        key = agent(store, "bot", {"sales": ["file"]})
        aid, move = _file_move(store, s, key, mid)
        assert store.claim_server_move(move) is True
        e = refused(store, s, key, "undo", "", {"action_id": aid})
        assert e.status == 409
        store.record_server_move(move, ok=True, to_folder="Receipts", new_uid=9)
        assert store.get_message(mid)["folder"] == "Receipts"
        assert store.conn.execute("SELECT undone_at FROM agent_actions WHERE id=?",
                                  (aid,)).fetchone()["undone_at"] is None


def test_m2_failed_move_back_is_recorded_as_error(tmp_path):
    s = settings()
    with open_store(tmp_path / "m2c.db") as store:
        mid = inbound(store)
        key = agent(store, "bot", {"sales": ["file"]})
        aid, move = _file_move(store, s, key, mid)
        assert store.claim_server_move(move)
        store.record_server_move(move, ok=True, to_folder="Receipts", new_uid=9)
        ok(store, s, key, "undo", "", {"action_id": aid})
        back = int(store.conn.execute("SELECT id FROM server_moves ORDER BY id DESC"
                                      ).fetchone()["id"])
        assert back != move
        for _ in range(5):
            assert store.claim_server_move(back)
            store.record_server_move(back, ok=False, error="IMAPError: down")
        st = store.conn.execute("SELECT status FROM server_moves WHERE id=?", (back,)).fetchone()
        assert st["status"] == "failed"
        last = store.conn.execute("SELECT * FROM agent_actions WHERE op='undo' "
                                  "ORDER BY id DESC").fetchone()
        assert last["outcome"] == "error" and "move back" in last["reason"]
        assert json.loads(last["after_json"])["undo_of"] == aid
