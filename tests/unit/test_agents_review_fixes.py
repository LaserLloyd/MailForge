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
