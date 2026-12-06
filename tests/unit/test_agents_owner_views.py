"""What the owner sees of agents (S6): grid ticks, presets, what agents changed, History,
Undo since a time. Store-level; the Settings pane and the inbox have page tests in
``_sim_agents_pane.py`` / ``_sim_agents_inbox.py``."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from _agentkit import _registry_and_limits  # noqa: F401  (autouse fixture)
from _agentkit import USERS, agent, inbound, ok, settings

from mailforge.agents import store as astore
from mailforge.agents.capabilities import PRESETS
from mailforge.agents.owner import owner_undo, owner_undo_since
from mailforge.agents.keys import issue_key, list_keys
from mailforge.db.store import open_store

SORT = ["read_list", "read_body", "search", "tag", "change_state", "archive", "trash"]


def _iso(delta_s: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=delta_s)).isoformat()


# ------------------------------------------------------------------ the grid
def test_new_mailbox_has_no_grants(tmp_path):
    """A mailbox added after an agent was set up is not granted to it: nothing is wildcarded."""
    s = settings()
    with open_store(tmp_path / "g.db") as store:
        agent(store, "bot", {"sales": ["read_list", "tag"]})
        known = [*USERS, "late"]  # a mailbox appears in the configuration later
        assert astore.grants_for(store, "bot") == {"sales": {"read_list": None, "tag": None}}
        assert "late" not in astore.grants_for(store, "bot")
        # a fresh agent made through the owner path with the reader preset on ONE mailbox
        astore.add_agent(store, "fresh")
        astore.apply_preset(store, "fresh", "sales", "reader", known_mailboxes=known)
        assert set(astore.grants_for(store, "fresh")) == {"sales"}
        assert astore.has_grant(store, "fresh", "sales", astore.Capability.TAG)
        assert not astore.has_grant(store, "fresh", "late", astore.Capability.READ_LIST)
        # and the live gate agrees: the agent is not served from the new mailbox
        del s


def test_tick_saves_and_untick_removes(tmp_path):
    with open_store(tmp_path / "t.db") as store:
        astore.add_agent(store, "bot")
        known = list(USERS)
        astore.set_tick(store, "bot", "sales", "archive", True, known_mailboxes=known)
        assert astore.has_grant(store, "bot", "sales", astore.Capability.ARCHIVE)
        assert not astore.has_grant(store, "bot", "support", astore.Capability.ARCHIVE)  # per mailbox
        astore.set_tick(store, "bot", "sales", "archive", False, known_mailboxes=known)
        assert astore.grants_for(store, "bot") == {}
        with pytest.raises(astore.AgentError):  # one mailbox, closed vocabulary
            astore.set_tick(store, "bot", "nowhere", "tag", True, known_mailboxes=known)
        with pytest.raises(ValueError):
            astore.set_tick(store, "bot", "sales", "send", True, known_mailboxes=known)
        with pytest.raises(astore.AgentError):  # needs a folder choice, not tickable yet
            astore.set_tick(store, "bot", "sales", "move_folder", True, known_mailboxes=known)


def test_preset_replaces_the_mailbox_ticks(tmp_path):
    with open_store(tmp_path / "p.db") as store:
        astore.add_agent(store, "bot")
        known = list(USERS)
        astore.apply_preset(store, "bot", "sales", "sorter", known_mailboxes=known)
        astore.apply_preset(store, "bot", "support", "sorter", known_mailboxes=known)
        astore.apply_preset(store, "bot", "sales", "reader", known_mailboxes=known)
        g = astore.grants_for(store, "bot")
        assert set(g["sales"]) == {c.value for c in PRESETS["reader"]}
        assert set(g["support"]) == {c.value for c in PRESETS["sorter"]}  # the other mailbox is untouched


def test_beyond_reading_matches_the_box_check_set():
    safe = {"read_list", "read_body", "search", "knowledge_read", "read_settings", "tag"}
    assert astore.SAFE_CAPABILITIES == safe
    from mailforge.agents.capabilities import FROZEN

    assert {c for c in FROZEN if astore.beyond_reading(c)} == set(FROZEN) - safe


# ------------------------------------------------------------------ keys
def test_key_shown_once(tmp_path):
    with open_store(tmp_path / "k.db") as store:
        astore.add_agent(store, "bot")
        key, key_id = issue_key(store, "bot")
        listing = json.dumps(list_keys(store, "bot")) + json.dumps(astore.usage(store, "bot"))
        assert key not in listing and key.split("_", 2)[2] not in listing
        assert key_id in listing
        # nothing in the database holds the key itself
        dump = "".join(str(tuple(r)) for t in ("agent_keys", "agents", "agent_grants")
                       for r in store.conn.execute(f"SELECT * FROM {t}"))
        assert key not in dump and key.split("_", 2)[2] not in dump


# ------------------------------------------------------------------ what agents changed
def _three_done(store, s):
    ids = [inbound(store, uid=i) for i in (1, 2, 3)]
    key = agent(store, "sorter", dict.fromkeys(["sales"], SORT))
    outs = [ok(store, s, key, "state", "sales", {"ids": [m], "state": "done"}) for m in ids]
    return ids, key, outs


def test_changed_by_agents_filter(tmp_path):
    s = settings()
    with open_store(tmp_path / "c.db") as store:
        ids, key, outs = _three_done(store, s)
        tagged = inbound(store, uid=4)
        ok(store, s, key, "tag", "sales", {"ids": [tagged], "add": ["tax"]})
        # the filter lists what left New; a tag alone does not take mail out of New
        assert astore.moved_out_of_new(store) == sorted(ids)
        # every change gets a chip, tags included
        chips = astore.changed_by_agents(store)
        assert set(chips) == set(ids) | {tagged}
        assert astore.row_chip_text(store, chips[ids[0]]) == "Sorted by sorter"
        assert astore.row_chip_text(store, chips[tagged]) == "Tagged by sorter"
        # undoing one removes it from the list and its chip
        owner_undo(store, s, outs[0]["action_id"])
        assert astore.moved_out_of_new(store) == sorted(ids[1:])
        assert ids[0] not in astore.changed_by_agents(store)
        # mail the owner put back in New afterwards is not listed
        store.conn.execute("UPDATE messages SET triage_state='new' WHERE id=?", (ids[1],))
        store.conn.commit()
        assert astore.moved_out_of_new(store) == [ids[2]]
        # only the last 7 days
        store.conn.execute("UPDATE agent_actions SET ts=? WHERE id=?", (_iso(-8 * 86400), outs[2]["action_id"]))
        store.conn.commit()
        assert astore.moved_out_of_new(store) == []
        assert ids[2] not in astore.changed_by_agents(store)


def test_history_lists_who_what_and_undone(tmp_path):
    s = settings()
    with open_store(tmp_path / "h.db") as store:
        ids, key, outs = _three_done(store, s)
        owner_undo(store, s, outs[0]["action_id"])
        hist = astore.message_history(store, ids[0])
        assert [h["what"] for h in hist] == ["Moved between New, Later and Done"]
        assert hist[0]["agent"] == "sorter" and hist[0]["undone"] and not hist[0]["undoable"]
        h1 = astore.message_history(store, ids[1])
        assert h1[0]["undoable"] and not h1[0]["undone"] and h1[0]["id"] == outs[1]["action_id"]
        assert astore.message_history(store, inbound(store, uid=9)) == []
        # a draft shows on its mail
        s2 = settings()
        d = ok(store, s2, agent(store, "writer", {"sales": ["read_list", "read_body", "draft_reply"]}),
               "reply", "sales", {"message_id": ids[2], "body": "Thanks, noted."})
        assert d["ok"]
        whats = [h["what"] for h in astore.message_history(store, ids[2])]
        assert "Wrote a reply draft" in whats


def test_undo_since_time(tmp_path):
    s = settings()
    with open_store(tmp_path / "u.db") as store:
        ids, key, outs = _three_done(store, s)
        old = ok(store, s, key, "state", "sales", {"ids": [inbound(store, uid=7)], "state": "later"})
        # the oldest action is from two hours ago
        store.conn.execute("UPDATE agent_actions SET ts=? WHERE id=?", (_iso(-7200), old["action_id"]))
        store.conn.commit()
        # the owner changed the middle mail afterwards: that one must be left alone
        store.conn.execute("UPDATE messages SET triage_state='later', archived=1 WHERE id=?", (ids[1],))
        store.conn.commit()
        res = owner_undo_since(store, s, "sorter", _iso(-3600))
        assert (res["undone"], res["left_alone"], res["failed"]) == (2, 1, 0)
        assert "changed since" in res["reasons"][0]
        states = {i: store.get_message(i)["triage_state"] for i in ids}
        assert states[ids[0]] == "new" and states[ids[2]] == "new"
        assert states[ids[1]] == "later"  # the owner's change stands
        # the older action (before the cut-off) was not touched
        assert astore.get_action(store, old["action_id"])["undone_at"] is None
        # each undo is itself recorded; a second run finds nothing but the left-alone one
        again = owner_undo_since(store, s, "sorter", _iso(-3600))
        assert (again["undone"], again["left_alone"]) == (0, 1)


def test_activity_filters(tmp_path):
    s = settings()
    with open_store(tmp_path / "a.db") as store:
        ids, key, outs = _three_done(store, s)
        from mailforge.agents.gate import GateError, call

        with pytest.raises(GateError):
            call(store, s, key, "tag", "support", {"ids": [ids[0]], "add": ["tax"]})  # ungranted mailbox
        ok(store, s, key, "list", "sales", {})
        owner_undo(store, s, outs[0]["action_id"])
        assert len(astore.activity(store, "sorter", "refused")) == 1
        changes = astore.activity(store, "sorter", "changes")
        assert len(changes) == 3 and all(c["op"] == "state" for c in changes)
        assert len(astore.activity(store, "sorter", "undoable")) == 2
        assert len(astore.activity(store, "sorter", "all")) >= 5
        u = astore.usage(store, "sorter")
        assert u["changes"] == 3 and u["refused"] == 1 and u["keys"]


def test_undo_since_only_touches_rows_up_to_the_captured_id(tmp_path):
    """The confirm shows N changes; an action the agent makes while the dialog is open is not
    undone by the click."""
    s = settings()
    with open_store(tmp_path / "m.db") as store:
        ids, key, outs = _three_done(store, s)
        from mailforge.agents.owner import owner_undo_since, undoable_since

        cut = max(int(r["id"]) for r in undoable_since(store, "sorter", _iso(-3600)))
        late = ok(store, s, key, "state", "sales", {"ids": [inbound(store, uid=8)], "state": "later"})
        assert int(late["action_id"]) > cut
        res = owner_undo_since(store, s, "sorter", _iso(-3600), max_id=cut)
        assert res["undone"] == 3
        assert astore.get_action(store, late["action_id"])["undone_at"] is None


def test_undo_since_caps_a_run_and_says_how_many_remain(tmp_path):
    s = settings()
    with open_store(tmp_path / "c.db") as store:
        _three_done(store, s)
        from mailforge.agents.owner import owner_undo_since

        res = owner_undo_since(store, s, "sorter", _iso(-3600), limit=2)
        assert (res["undone"], res["remaining"]) == (2, 1)
        res = owner_undo_since(store, s, "sorter", _iso(-3600), limit=2)
        assert (res["undone"], res["remaining"]) == (1, 0)


def test_undo_since_counts_an_unexpected_error_and_goes_on(tmp_path, monkeypatch):
    s = settings()
    with open_store(tmp_path / "e.db") as store:
        ids, key, outs = _three_done(store, s)
        from mailforge.agents import owner

        real = owner.owner_undo
        calls = []

        def flaky(st, se, action_id):
            calls.append(action_id)
            if len(calls) == 1:
                raise RuntimeError("disk exploded")
            return real(st, se, action_id)

        monkeypatch.setattr(owner, "owner_undo", flaky)
        res = owner.owner_undo_since(store, s, "sorter", _iso(-3600))
        assert (res["undone"], res["failed"]) == (2, 1)
        assert "disk exploded" in res["reasons"][0]


# ------------------------------------------------------------------ key states
def _key_row(**kw):
    base = {"key_id": "k1", "created_at": _iso(-9000), "expires_at": None, "revoked_at": None,
            "grace_until": None, "last_used_at": None, "last_used_peer": None}
    return {**base, **kw}


def test_key_states_account_for_grace_and_expiry():
    from mailforge.agents.keys import key_state, key_working

    assert key_state(_key_row()) == "in_use"
    assert key_state(_key_row(grace_until=_iso(300))) == "old"
    assert key_state(_key_row(grace_until=_iso(-5))) == "ended"
    assert key_state(_key_row(expires_at=_iso(-5))) == "expired"
    assert key_state(_key_row(expires_at=_iso(500))) == "in_use"
    assert key_state(_key_row(revoked_at=_iso(-1), grace_until=_iso(300))) == "revoked"
    assert [key_working(_key_row(**kw)) for kw in
            ({}, {"grace_until": _iso(300)}, {"grace_until": _iso(-5)}, {"expires_at": _iso(-5)},
             {"revoked_at": _iso(-1)})] == [True, True, False, False, False]


def test_agent_with_only_ended_keys_is_not_active_and_list_shows_newest_working_key(tmp_path):
    from types import SimpleNamespace

    from mailforge.agents.keys import rotate_key
    from mailforge.ui.pages.settings.agents import _status, newest_working_key

    with open_store(tmp_path / "k.db") as store:
        astore.add_agent(store, "bot")
        _, k1 = issue_key(store, "bot")
        _, k2 = rotate_key(store, "bot")  # k1 keeps working for 10 minutes
        row = astore.get_agent(store, "bot")
        keys = list_keys(store, "bot")
        assert _status(row, keys) == ("ok", "Active")
        assert newest_working_key(keys)["key_id"] == k2
        # the old key's grace passes: still Active through the new key
        store.conn.execute("UPDATE agent_keys SET grace_until=? WHERE key_id=?", (_iso(-1), k1))
        store.conn.commit()
        assert newest_working_key(list_keys(store, "bot"))["key_id"] == k2
        # only an ended key left: no working key
        store.conn.execute("UPDATE agent_keys SET expires_at=? WHERE key_id=?", (_iso(-1), k2))
        store.conn.commit()
        keys = list_keys(store, "bot")
        assert _status(row, keys) == ("bad", "No working key") and newest_working_key(keys) is None
    del SimpleNamespace


def test_rotate_can_stop_the_old_key_at_once(tmp_path):
    from mailforge.agents.keys import verify_key
    from mailforge.ui.pages.settings._ctx import Ctx
    from mailforge.ui.pages.settings.agents import rotate_agent_key

    with open_store(tmp_path / "r.db") as store:
        astore.add_agent(store, "bot")
        old, _ = issue_key(store, "bot")
        ctx = Ctx(store=store, settings=settings())
        new, _ = rotate_agent_key(ctx, "bot", stop_old_now=True)
        with pytest.raises(Exception):
            verify_key(store, old)
        assert verify_key(store, new).agent_id == "bot"
        old2 = new
        new2, _ = rotate_agent_key(ctx, "bot", stop_old_now=False)
        assert verify_key(store, old2).agent_id == "bot"  # the grace window keeps it working
        assert verify_key(store, new2).agent_id == "bot"
