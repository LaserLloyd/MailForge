"""Independent security review of the agent API (S4): existence leaks through the
action log, the global lockout, the shared worker, route enumeration without a
key, and malformed ids / bodies."""

from __future__ import annotations

import threading
import time

import pytest
from _agentkit import _registry_and_limits  # noqa: F401  (autouse fixture)
from _agentkit import agent, inbound, settings
from _apikit import api_client, assert_error_shape, bearer

from mailforge.agents import limits as L
from mailforge.agents.keys import KEY_RE
from mailforge.db.store import open_store


@pytest.fixture()
def env(tmp_path):
    s = settings()
    with open_store(tmp_path / "rv.db") as store:
        yield store, s


def _activity(c, key):
    rows = c.get("/api/v1/activity", headers=bearer(key)).json()["data"]["actions"]
    return [{k: v for k, v in r.items() if k not in ("id", "ts")} for r in rows]


# ------------------------------------------------------------------ 1. existence leak
def test_foreign_and_missing_ids_look_the_same_in_answers_and_activity(env):
    store, s = env
    foreign = inbound(store, "support", uid=1)
    key = agent(store, "bot", {"sales": ["read_list", "read_body"]})
    other = agent(store, "bot2", {"sales": ["read_list", "read_body"]})
    c = api_client(store, s)
    pairs = []
    for path in ("/api/v1/messages/{}", "/api/v1/messages/{}/attachments/1", "/api/v1/drafts/{}"):
        pairs.append(path)
    for path in pairs:
        r1 = c.get(path.format(foreign), headers=bearer(key))
        r2 = c.get(path.format(987654), headers=bearer(other))
        assert (r1.status_code, r1.json()["error"]["message"]) == \
               (r2.status_code, r2.json()["error"]["message"]), path
    # bulk call whose first id is foreign
    r1 = c.post(f"/api/v1/messages/{foreign}/state", json={"state": "done"}, headers=bearer(key))
    r2 = c.post("/api/v1/messages/987654/state", json={"state": "done"}, headers=bearer(other))
    assert (r1.status_code, r1.json()) == (r2.status_code, r2.json())
    r1 = c.post(f"/api/v1/messages/{foreign}/trash", json={"ids": [foreign]}, headers=bearer(key))
    r2 = c.post("/api/v1/messages/987654/trash", json={"ids": [987654]}, headers=bearer(other))
    assert (r1.status_code, r1.json()) == (r2.status_code, r2.json())
    mine = _activity(c, key)
    theirs = _activity(c, other)
    assert mine and "support" not in str(mine)
    assert mine == theirs


def test_draft_in_foreign_mailbox_is_not_named(env):
    store, s = env
    mid = inbound(store, "support", uid=2)
    did = store.create_draft(mid, "t", "x@example.test", "Re", "body", "pending")
    key = agent(store, "bot", {"sales": ["read_list", "read_body"]})
    c = api_client(store, s)
    c.get(f"/api/v1/drafts/{did}", headers=bearer(key))
    assert "support" not in str(_activity(c, key))


# ------------------------------------------------------------------ 2. lockout
def test_bad_keys_do_not_lock_out_valid_keys(env):
    store, s = env
    key = agent(store, "bot", {"sales": ["read_list"]})
    c = api_client(store, s)
    kid = KEY_RE.match(key).group(1)
    for i in range(L.BAD_KEY_GLOBAL_PER_MIN + 5):
        c.get("/api/v1/messages", headers=bearer(f"mfk_{i:08d}_" + "B" * 43))
    assert c.get("/api/v1/messages", headers=bearer(key)).status_code == 200
    # bad keys naming a real key id do not lock that agent either
    for _ in range(L.BAD_KEY_PER_ID_PER_MIN + 3):
        c.get("/api/v1/messages", headers=bearer(f"mfk_{kid}_" + "A" * 43))
    assert c.get("/api/v1/messages", headers=bearer(key)).status_code == 200
    # but bad keys are still throttled
    r = c.get("/api/v1/messages", headers=bearer(f"mfk_{kid}_" + "A" * 43))
    assert r.status_code == 429


# ------------------------------------------------------------------ 3. one slow agent
def test_slow_call_of_one_agent_does_not_block_another(env, monkeypatch):
    store, s = env
    inbound(store)
    a = agent(store, "slow", {"sales": ["read_list"]})
    b = agent(store, "fast", {"sales": ["read_list"]})
    c = api_client(store, s)
    from mailforge.api import routes

    real = routes.call
    gate = threading.Event()

    def slow_call(st, se, key, op, *args, **kw):
        if key == a:
            gate.wait(10)
        return real(st, se, key, op, *args, **kw)

    monkeypatch.setattr(routes, "call", slow_call)
    done = {}
    t = threading.Thread(target=lambda: done.setdefault(
        "a", c.get("/api/v1/messages", headers=bearer(a)).status_code))
    t.start()
    time.sleep(0.3)
    t0 = time.monotonic()
    assert c.get("/api/v1/messages", headers=bearer(b)).status_code == 200
    assert time.monotonic() - t0 < 3
    gate.set()
    t.join(10)
    assert done["a"] == 200


# ------------------------------------------------------------------ 4. no key, no information
def test_no_key_means_401_for_everything_under_v1(env):
    store, s = env
    mid = inbound(store)
    c = api_client(store, s)
    for method, path, kw in (
        ("GET", "/api/v1/nonexistent", {}),
        ("GET", "/api/v1/messages?bogus=1", {}),
        ("GET", f"/api/v1/messages/{mid}", {}),
        ("POST", f"/api/v1/messages/{mid}/tags", {"content": b"{not json"}),
        ("GET", "/api/v1/messages/%C2%B2", {}),
    ):
        r = c.request(method, path, **kw)
        assert_error_shape(r, 401, "unauthorized")
    bad = {"Authorization": "Bearer nonsense"}
    assert_error_shape(c.get("/api/v1/messages?bogus=1", headers=bad), 401)


def test_wrong_key_gets_no_422_naming_parameters(env):
    store, s = env
    c = api_client(store, s)
    r = c.get("/api/v1/messages?bogus=1",
              headers=bearer("mfk_aaaaaaaa_" + "b" * 43))
    assert_error_shape(r, 401)
    assert "bogus" not in r.text


# ------------------------------------------------------------------ 5. malformed input
def test_odd_ids_and_bodies_are_clean_errors(env):
    store, s = env
    mid = inbound(store)
    key = agent(store, "bot", {"sales": ["read_list", "read_body", "tag"]})
    c = api_client(store, s)
    for bad in ("%C2%B2", "%D9%A1", "99999999999999999999", "9223372036854775808", "0", "01"):
        r = c.get(f"/api/v1/messages/{bad}", headers=bearer(key))
        assert_error_shape(r, 404, "not_found")
    r = c.get("/api/v1/messages?limit=99999999999999999999999", headers=bearer(key))
    assert r.status_code in (200, 422), r.text
    deep = b"[" * 100000 + b"]" * 100000
    r = c.post(f"/api/v1/messages/{mid}/tags", content=deep,
               headers={**bearer(key), "Content-Type": "application/json"})
    assert_error_shape(r, 422, "invalid_json")
