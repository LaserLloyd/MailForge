"""Undo of agent actions: every write capability, the "changed since" refusal,
and failures recorded rather than reported as done."""

from __future__ import annotations

import json

import pytest
from _agentkit import _registry_and_limits  # noqa: F401  (autouse fixture)
from _agentkit import agent, inbound, ok, refused, settings

from mailforge.agents.owner import owner_undo
from mailforge.agents.undo import UndoFailed
from mailforge.db.store import open_store

ALL_WRITES = ["change_state", "archive", "trash", "mark_spam", "tag", "file", "move_folder",
              "draft_reply", "draft_new", "draft_edit", "annotate"]


def _state(store, mid):
    r = store.get_message(mid)
    tags = sorted((t["tag"], t["source"]) for t in store.tags_for([mid])[mid])
    return (r["seen"], r["archived"], r["trashed"], r["triage_state"], r["screening_status"],
            r["screening_source"], r["spam_actor"], r["trashed_by"], tags)


@pytest.mark.parametrize("op,payload", [
    ("mark-read", {"seen": True}),
    ("state", {"state": "done"}),
    ("archive", {}),
    ("trash", {}),
    ("flag", {"label": "POTENTIAL_SPAM"}),
    ("tag", {"add": ["receipt", "tax"]}),
    ("file", {"role": "receipts"}),
    ("move", {"folder": "Projects"}),
])
def test_undo_each_write_capability(tmp_path, op, payload):
    s = settings()
    with open_store(tmp_path / "u.db") as store:
        mid = inbound(store)
        key = agent(store, "bot", {"sales": ALL_WRITES})
        before = _state(store, mid)
        ids = {"id": mid} if op == "flag" else {"ids": [mid]}
        out = ok(store, s, key, op, "sales", {**ids, **payload})
        assert _state(store, mid) != before
        undone = ok(store, s, key, "undo", "", {"action_id": out["action_id"]})
        assert undone["data"]["undone"] == out["action_id"]
        assert _state(store, mid) == before
        # pending server moves are cancelled, none is left to run
        assert store.conn.execute(
            "SELECT COUNT(*) FROM server_moves WHERE status='pending'").fetchone()[0] == 0
        # a second undo is refused
        assert refused(store, s, key, "undo", "", {"action_id": out["action_id"]}).status == 409
        row = store.conn.execute("SELECT undone_by FROM agent_actions WHERE id=?",
                                 (out["action_id"],)).fetchone()
        assert row["undone_by"] == "agent:bot"


def test_undo_drafts_and_notes(tmp_path):
    s = settings()
    with open_store(tmp_path / "ud.db") as store:
        mid = inbound(store)
        key = agent(store, "bot", {"sales": ALL_WRITES})
        made = ok(store, s, key, "reply", "sales", {"message_id": mid, "body": "Thanks, noted."})
        did = made["data"]["draft_id"]
        edit = ok(store, s, key, "edit-draft", "sales", {"draft_id": did, "body": "Thanks, on it."})
        ok(store, s, key, "undo", "", {"action_id": edit["action_id"]})
        assert store.get_draft(did)["body"].startswith("Thanks, noted.")
        ok(store, s, key, "undo", "", {"action_id": made["action_id"]})
        assert store.get_draft(did)["state"] == "REJECTED"
        new = ok(store, s, key, "compose", "sales",
                 {"to": "x@example.test", "subject": "Hi", "body": "Hello there."})
        w = ok(store, s, key, "withdraw-draft", "sales", {"draft_id": new["data"]["draft_id"]})
        ok(store, s, key, "undo", "", {"action_id": w["action_id"]})
        assert store.get_draft(new["data"]["draft_id"])["state"] == "DRAFT"
        note = ok(store, s, key, "note-add", "sales", {"title": "t", "body": "b"})
        ok(store, s, key, "undo", "", {"action_id": note["action_id"]})
        assert store.conn.execute("SELECT COUNT(*) FROM agent_notes").fetchone()[0] == 0


def test_undo_only_own_actions_owner_any(tmp_path):
    s = settings()
    with open_store(tmp_path / "uo.db") as store:
        mid = inbound(store)
        key = agent(store, "bot", {"sales": ALL_WRITES})
        other = agent(store, "bot2", {"sales": ALL_WRITES})
        out = ok(store, s, key, "archive", "sales", {"ids": [mid]})
        assert refused(store, s, other, "undo", "", {"action_id": out["action_id"]}).status == 404
        assert store.get_message(mid)["archived"] == 1
        owner_undo(store, s, out["action_id"])
        assert store.get_message(mid)["archived"] == 0
        last = store.conn.execute("SELECT * FROM agent_actions ORDER BY id DESC LIMIT 1").fetchone()
        assert (last["op"], last["outcome"], last["key_id"]) == ("undo", "ok", None)


def test_undo_refuses_when_changed_since(tmp_path):
    s = settings()
    with open_store(tmp_path / "uc.db") as store:
        m1 = inbound(store, uid=1)
        m2 = inbound(store, uid=2)
        key = agent(store, "bot", {"sales": ALL_WRITES})
        out = ok(store, s, key, "state", "sales", {"ids": [m1, m2], "state": "done"})
        store.set_triage_state([m2], "later")  # the person changed one of them
        e = refused(store, s, key, "undo", "", {"action_id": out["action_id"]})
        assert e.status == 409 and "changed since" in e.message
        assert store.get_message(m1)["triage_state"] == "done"  # nothing rolled back
        assert store.get_message(m2)["triage_state"] == "later"
        # draft: the owner opened it
        mid = inbound(store, uid=3)
        made = ok(store, s, key, "reply", "sales", {"message_id": mid, "body": "Thanks, noted."})
        store.mark_draft_human_opened(made["data"]["draft_id"])
        assert refused(store, s, key, "undo", "", {"action_id": made["action_id"]}).status == 409
        # a tag the person removed after the agent added it
        tagged = ok(store, s, key, "tag", "sales", {"ids": [m1], "add": ["travel"]})
        store.set_user_tag(m1, "travel", False, remember_sender=False)
        assert refused(store, s, key, "undo", "", {"action_id": tagged["action_id"]}).status == 409
        row = store.conn.execute("SELECT undone_at FROM agent_actions WHERE id=?",
                                 (out["action_id"],)).fetchone()
        assert row["undone_at"] is None


def test_undo_failure_recorded(tmp_path):
    s = settings()
    with open_store(tmp_path / "uf.db") as store:
        mid = inbound(store)
        key = agent(store, "bot", {"sales": ALL_WRITES})
        out = ok(store, s, key, "file", "sales", {"ids": [mid], "role": "receipts"})
        mv = store.conn.execute("SELECT id FROM server_moves").fetchone()
        # the move ran at the provider, and the server gave no new UID
        assert store.claim_server_move(int(mv["id"]))
        store.record_server_move(int(mv["id"]), ok=True, to_folder="Receipts", new_uid=None)
        e = refused(store, s, key, "undo", "", {"action_id": out["action_id"]})
        assert e.status == 409 and e.code == "undo_failed"
        assert store.get_message(mid)["archived"] == 1  # nothing half-undone
        fail = store.conn.execute(
            "SELECT * FROM agent_actions WHERE op='undo' ORDER BY id DESC").fetchone()
        assert fail["outcome"] == "error" and "moved back" in fail["reason"]
        assert json.loads(fail["after_json"]) == {"undo_of": out["action_id"]}
        assert store.conn.execute("SELECT undone_at FROM agent_actions WHERE id=?",
                                  (out["action_id"],)).fetchone()["undone_at"] is None
        # owner path: purged meanwhile
        mid2 = inbound(store, uid=2)
        out2 = ok(store, s, key, "trash", "sales", {"ids": [mid2]})
        store.purge_messages([mid2])
        with pytest.raises(UndoFailed):
            owner_undo(store, s, out2["action_id"])
        last = store.conn.execute("SELECT * FROM agent_actions ORDER BY id DESC LIMIT 1").fetchone()
        assert (last["op"], last["outcome"]) == ("undo", "error")
        chained = [json.loads(r["detail_json"]) for r in store.conn.execute(
            "SELECT detail_json FROM audit_log WHERE event='agent_action'")]
        assert sum(1 for d in chained if d.get("op") == "undo" and d["outcome"] == "error") == 2


def test_finished_move_is_moved_back_on_undo(tmp_path):
    s = settings()
    with open_store(tmp_path / "um.db") as store:
        mid = inbound(store)
        key = agent(store, "bot", {"sales": ALL_WRITES})
        out = ok(store, s, key, "move", "sales", {"ids": [mid], "folder": "Projects"})
        mv = store.conn.execute("SELECT id FROM server_moves").fetchone()
        assert store.claim_server_move(int(mv["id"]))
        store.record_server_move(int(mv["id"]), ok=True, to_folder="Projects", new_uid=77)
        ok(store, s, key, "undo", "", {"action_id": out["action_id"]})
        back = store.conn.execute(
            "SELECT to_role, from_folder, from_uid, status FROM server_moves ORDER BY id DESC"
        ).fetchone()
        assert tuple(back) == ("restore:INBOX", "Projects", 77, "pending")
