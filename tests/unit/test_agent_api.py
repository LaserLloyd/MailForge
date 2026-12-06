"""The agent HTTP API (/api/v1): Bearer keys only, no browser or forwarded
requests, loopback only by default, one route per op, a frozen contract, and
one error shape."""

from __future__ import annotations

import json
import logging
from collections import Counter
from pathlib import Path

import pytest
from _agentkit import _registry_and_limits  # noqa: F401  (autouse fixture)
from _agentkit import agent, inbound, settings
from _apikit import BASE, PORT, api_client, assert_error_shape, bearer

from mailforge.agents import store as astore
from mailforge.agents.ops import OP_CAPABILITY, OPS
from mailforge.api import registry
from mailforge.db.store import open_store

SNAPSHOT = Path(__file__).parent / "snapshots" / "api_v1_openapi.json"


@pytest.fixture()
def env(tmp_path):
    s = settings()
    with open_store(tmp_path / "api.db") as store:
        yield store, s


def _tags(store, mid):
    return [r["tag"] for r in store.conn.execute(
        "SELECT tag FROM message_tags WHERE message_id=?", (mid,))]


def _actions(store):
    return store.conn.execute("SELECT COUNT(*) FROM agent_actions").fetchone()[0]


# ------------------------------------------------------------------ authentication
def test_api_rejects_cookie_only(env):
    store, s = env
    mid = inbound(store)
    key = agent(store, "bot", {"sales": ["read_list", "tag"]})
    c = api_client(store, s)
    # The key in any cookie, or a signed-in browser's cookies: refused, nothing done.
    for cookies in ({"Authorization": f"Bearer {key}"}, {"key": key},
                    {"mailforge_pin": "x", "session": "y"}):
        c.cookies.clear()
        for k, v in cookies.items():
            c.cookies.set(k, v)
        r = c.post(f"/api/v1/messages/{mid}/tags", json={"add": ["tax"]})
        err = assert_error_shape(r, 401, "unauthorized")
        assert "Bearer" in err["message"]
        assert r.headers["www-authenticate"].startswith("Bearer")
    c.cookies.clear()
    assert _tags(store, mid) == []
    # Other schemes, or the key in the query string, are not accepted either.
    assert_error_shape(c.get("/api/v1/messages", headers={"Authorization": f"Basic {key}"}), 401)
    assert_error_shape(c.get("/api/v1/messages", headers={"Authorization": key}), 401)
    assert_error_shape(c.get(f"/api/v1/messages?key={key}"), 401)
    assert_error_shape(c.get("/api/v1/messages",
                             headers={"Authorization": "Bearer mfk_aaaaaaaa_" + "b" * 43}), 401)
    # The header works.
    r = c.post(f"/api/v1/messages/{mid}/tags", json={"add": ["tax"]}, headers=bearer(key))
    assert r.status_code == 200 and r.json()["ok"] is True
    assert _tags(store, mid) == ["tax"]


@pytest.mark.parametrize("headers", [
    {"Origin": BASE}, {"Origin": "http://evil.example"}, {"Origin": "null"},
    {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"},
    {"Sec-Fetch-Site": "same-origin"},
])
def test_api_rejects_cross_site(env, headers):
    store, s = env
    mid = inbound(store)
    key = agent(store, "bot", {"sales": ["read_list", "tag"]})
    c = api_client(store, s)
    before = _actions(store)
    for method, url, kw in (("GET", "/api/v1/messages", {}),
                            ("POST", f"/api/v1/messages/{mid}/tags", {"json": {"add": ["tax"]}}),
                            ("OPTIONS", f"/api/v1/messages/{mid}/tags",
                             {"headers": {"Access-Control-Request-Method": "POST"}}),
                            ("GET", "/api/v1/no-such-route", {})):
        h = {**bearer(key), **headers, **kw.pop("headers", {})}
        r = c.request(method, url, headers=h, **kw)
        assert_error_shape(r, 403, "browser_refused")
    assert _tags(store, mid) == [] and _actions(store) == before
    # A navigation typed by hand (Sec-Fetch-Site: none) is not a cross-site call.
    r = c.get("/api/v1/messages", headers={**bearer(key), "Sec-Fetch-Site": "none"})
    assert r.status_code == 200


@pytest.mark.parametrize("header", [
    ("Tailscale-User-Login", "someone@example.test"),  # scrub-check: allow (header name)
    ("Tailscale-User-Name", "Someone"),  # scrub-check: allow (header name)
    ("X-Forwarded-For", "198.51.100.9"), ("X-Forwarded-Proto", "https"),
    ("X-Forwarded-Host", "mail.example.lan"), ("Forwarded", "for=198.51.100.9;proto=https"),
    ("X-Real-IP", "198.51.100.9"), ("Via", "1.1 proxy"),
])
def test_api_refuses_serve_headers(env, header):
    store, s = env
    mid = inbound(store)
    key = agent(store, "bot", {"sales": ["read_list", "tag"]})
    c = api_client(store, s)
    h = {**bearer(key), header[0]: header[1]}
    assert_error_shape(c.get("/api/v1/messages", headers=h), 403, "remote_refused")
    assert_error_shape(c.post(f"/api/v1/messages/{mid}/tags", json={"add": ["tax"]}, headers=h),
                       403, "remote_refused")
    assert _tags(store, mid) == []
    s.api.allow_remote = True  # the owner opened it: then the key alone decides
    assert c.get("/api/v1/messages", headers=h).status_code == 200


def test_api_refuses_extra_host(env, monkeypatch):
    """A Serve-shaped request: Host = one of the UI's extra allowed names, peer 127.0.0.1."""
    from mailforge.ui.app import allowed_hosts

    store, s = env
    inbound(store)
    key = agent(store, "bot", {"sales": ["read_list"]})
    monkeypatch.setenv("MAILFORGE_UI_ALLOWED_HOSTS", "mail.example.lan:443")
    assert "mail.example.lan" in allowed_hosts(PORT)  # the UI itself answers that name
    for base in ("https://mail.example.lan", "http://mail.example.lan:443",
                 f"http://127.0.0.1:{PORT + 1}", f"http://0.0.0.0:{PORT}"):
        c = api_client(store, s, base_url=base)
        assert_error_shape(c.get("/api/v1/messages", headers=bearer(key)), 403, "remote_refused")
    # loopback names on the right port pass; another machine with the right Host does not
    assert api_client(store, s, base_url=f"http://localhost:{PORT}").get(
        "/api/v1/messages", headers=bearer(key)).status_code == 200
    assert_error_shape(api_client(store, s, peer="192.0.2.10").get(
        "/api/v1/messages", headers=bearer(key)), 403, "remote_refused")
    s.api.allow_remote = True
    assert api_client(store, s, base_url="https://mail.example.lan").get(
        "/api/v1/messages", headers=bearer(key)).status_code == 200


# ------------------------------------------------------------------ the route table
def test_every_op_has_one_route():
    per_op = Counter(r.op for r in registry.ROUTES if r.op is not None)
    assert set(per_op) == set(OP_CAPABILITY), set(OP_CAPABILITY) ^ set(per_op)
    # One route per op, except the note: about messages (path) or about none (/notes).
    assert {op for op, n in per_op.items() if n != 1} == {"note-add"}, per_op
    assert per_op["note-add"] == 2
    from mailforge import bridge_cli

    assert set(bridge_cli.OPS) <= set(per_op)  # every plugin tool has a target
    seen = set()
    for r in registry.ROUTES:
        assert r.path.startswith("/api/v1/"), r.path
        assert (r.method, r.path) not in seen, r
        seen.add((r.method, r.path))
        assert r.target in registry.TARGETS
        if r.op is None:
            assert r.path == "/api/v1/openapi.json"
            continue
        assert r.capability == OP_CAPABILITY[r.op]
        spec = OPS[r.op]
        assert (r.target == "agent") == (spec.scope == "agent"), r
        if spec.write and r.op != "export-taxes":
            assert r.method in ("POST", "PATCH", "DELETE"), r
        if not spec.write:
            assert r.method == "GET", r
        # nothing reaches agents, keys, grants or settings changes
        assert not any(w in r.path for w in ("/agents", "key", "grant", "/config")), r
        assert not (r.path.startswith("/api/v1/settings") and r.method != "GET"), r
    # the served app holds exactly these routes
    from mailforge.api.routes import build_api_app

    inner = build_api_app().app
    served = {(m, "/api" + rt.path) for rt in inner.routes if hasattr(rt, "methods")
              for m in rt.methods if m != "HEAD"}
    assert served == {(r.method, r.path) for r in registry.ROUTES}


def test_api_contract_snapshot(env):
    """The OpenAPI document is frozen: a change to it is a change to every client.
    Refresh deliberately: python -m mailforge.api.registry > tests/unit/snapshots/api_v1_openapi.json"""
    doc = registry.openapi()
    frozen = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    assert doc == frozen
    assert len(doc["paths"]) == len({r.path for r in registry.ROUTES})
    store, s = env
    key = agent(store, "bot", {"sales": ["read_list"]})
    c = api_client(store, s)
    assert_error_shape(c.get("/api/v1/openapi.json"), 401)
    assert_error_shape(c.get("/api/v1/openapi.json", headers=bearer("mfk_x")), 401)
    r = c.get("/api/v1/openapi.json", headers=bearer(key))
    assert r.status_code == 200 and r.json() == frozen
    text = SNAPSHOT.read_text(encoding="utf-8").lower()
    for word in ("smtp", "transmit", "approve", "/send"):
        assert word not in text, word


# ------------------------------------------------------------------ errors
def test_errors_have_one_shape_and_bulk_is_capped(env):
    store, s = env
    mids = [inbound(store, uid=i) for i in range(1, 53)]
    key = agent(store, "bot", {"sales": ["read_list", "change_state", "mark_spam"]})
    c = api_client(store, s)
    h = bearer(key)
    first, rest = mids[0], mids[1:]
    # 51 ids (the path one + 50): refused whole, nothing changed
    e = assert_error_shape(c.post(f"/api/v1/messages/{first}/state",
                                  json={"state": "done", "ids": rest[:50]}, headers=h), 422)
    assert "50" in e["message"]
    assert store.conn.execute("SELECT COUNT(*) FROM messages WHERE triage_state='done'"
                              ).fetchone()[0] == 0
    r = c.post(f"/api/v1/messages/{first}/state", json={"state": "done", "ids": rest[:49]},
               headers=h)
    assert r.status_code == 200 and len(r.json()["data"]["changed"]) == 50
    assert_error_shape(c.get("/api/v1/nowhere", headers=h), 404, "not_found")
    assert_error_shape(c.put("/api/v1/messages", headers=h), 405, "method_not_allowed")
    assert_error_shape(c.post(f"/api/v1/messages/{first}/state", content=b"{not json",
                              headers={**h, "Content-Type": "application/json"}), 422,
                       "invalid_json")
    assert_error_shape(c.post(f"/api/v1/messages/{first}/state", json=["done"], headers=h), 422)
    assert_error_shape(c.post(f"/api/v1/messages/{first}/state", json={"state": "maybe"},
                              headers=h), 422)
    assert_error_shape(c.post(f"/api/v1/messages/{first}/state", json={"state": "done",
                              "ids": "1,2"}, headers=h), 422)
    assert_error_shape(c.post(f"/api/v1/messages/{first}/spam", json={"ids": [mids[1]]},
                              headers=h), 422)  # a one-message route takes no ids list
    assert_error_shape(c.get("/api/v1/messages?colour=red", headers=h), 422)
    assert_error_shape(c.get("/api/v1/messages?limit=lots", headers=h), 422)
    assert_error_shape(c.get("/api/v1/messages/0", headers=h), 404)
    assert_error_shape(c.get("/api/v1/messages/abc", headers=h), 404)
    big = b'{"state": "done", "pad": "' + b"x" * (1024 * 1024) + b'"}'
    assert_error_shape(c.post(f"/api/v1/messages/{first}/state", content=big,
                              headers={**h, "Content-Type": "application/json"}), 413)
    e = assert_error_shape(c.get(f"/api/v1/messages/{first}", headers=h), 403, "forbidden")
    assert e["capability"] == "read_body"


def test_read_only_key_on_another_mailbox_is_not_found(env):
    store, s = env
    mine = inbound(store, "sales", uid=1)
    theirs = inbound(store, "shop", uid=2)
    key = agent(store, "bot", {"sales": ["read_list", "read_body"]})
    c = api_client(store, s)
    h = bearer(key)
    a = assert_error_shape(c.post(f"/api/v1/messages/{theirs}/tags", json={"add": ["tax"]},
                                  headers=h), 404, "not_found")
    b = assert_error_shape(c.post("/api/v1/messages/999999/tags", json={"add": ["tax"]},
                                  headers=h), 404, "not_found")
    assert a == b  # another mailbox's mail and no mail at all read the same
    assert_error_shape(c.get(f"/api/v1/messages/{theirs}", headers=h), 404)
    assert_error_shape(c.get("/api/v1/messages?mailbox=shop", headers=h), 404)
    e = assert_error_shape(c.post(f"/api/v1/messages/{mine}/tags", json={"add": ["tax"]},
                                  headers=h), 403, "forbidden")
    assert e["capability"] == "tag"
    assert _tags(store, mine) == [] and _tags(store, theirs) == []


def test_trash_needs_its_grant_and_undo_restores(env):
    store, s = env
    mid = inbound(store)
    key = agent(store, "bot", {"sales": ["read_list"]})
    c = api_client(store, s)
    h = bearer(key)
    e = assert_error_shape(c.post(f"/api/v1/messages/{mid}/trash", headers=h), 403, "forbidden")
    assert e["capability"] == "trash" and "trash" in e["message"]
    assert store.get_message(mid)["trashed"] == 0
    astore.grant(store, "bot", "sales", ["trash"], known_mailboxes=["sales"])
    r = c.post(f"/api/v1/messages/{mid}/trash", headers=h)
    assert r.status_code == 200, r.text
    action_id = r.json()["action_id"]
    assert store.get_message(mid)["trashed"] == 1
    assert store.get_message(mid)["trashed_by"] == "agent:bot"
    r = c.post(f"/api/v1/actions/{action_id}/undo", headers=h)
    assert r.status_code == 200, r.text
    assert store.get_message(mid)["trashed"] == 0
    assert_error_shape(c.post(f"/api/v1/actions/{action_id}/undo", headers=h), 409)


def test_rate_limit_answers_429_with_retry_after(env):
    store, s = env
    inbound(store)
    key = agent(store, "bot", {"sales": ["read_list"]})
    astore.set_agent_limit(store, "bot", "requests_per_min", 20)
    c = api_client(store, s)
    codes = [c.get("/api/v1/messages", headers=bearer(key)) for _ in range(25)]
    assert [r.status_code for r in codes] == [200] * 20 + [429] * 5
    last = codes[-1]
    assert_error_shape(last, 429, "rate_limited")
    assert int(last.headers["retry-after"]) >= 1


def test_mailbox_is_resolved_or_asked_for(env):
    store, s = env
    inbound(store, "sales", uid=1)
    inbound(store, "support", uid=2)
    one = agent(store, "one", {"sales": ["read_list"]})
    two = agent(store, "two", {"sales": ["read_list"], "support": ["read_list"]})
    c = api_client(store, s)
    r = c.get("/api/v1/messages", headers=bearer(one))
    assert r.status_code == 200 and r.json()["data"]["mailbox"] == "sales"
    e = assert_error_shape(c.get("/api/v1/messages", headers=bearer(two)), 422)
    assert "sales" in e["message"] and "support" in e["message"]
    r = c.get("/api/v1/messages?mailbox=support", headers=bearer(two))
    assert r.json()["data"]["mailbox"] == "support"
    # site-wide reads take the site
    r = c.get("/api/v1/brief/daily?site=main", headers=bearer(two))
    assert r.status_code == 200, r.text
    e = assert_error_shape(c.get("/api/v1/brief/daily?site=main", headers=bearer(one)), 403)
    assert e["capability"] == "read_list"
    r = c.get("/api/v1/mailboxes", headers=bearer(two))
    data = r.json()["data"]
    assert data["agent_id"] == "two" and data["mailboxes"] == [
        {"name": "sales", "site": "main", "capabilities": ["read_list"]},
        {"name": "support", "site": "main", "capabilities": ["read_list"]}]
    assert "secret" not in json.dumps(data) and two not in json.dumps(data)


def test_site_applies_when_a_mailbox_is_named(env):
    store, s = env
    inbound(store, "sales", uid=1)
    inbound(store, "shop", uid=1)
    key = agent(store, "two", {"sales": ["read_list"], "shop": ["read_list"]})
    c = api_client(store, s)
    r = c.get("/api/v1/messages?mailbox=shop&site=main", headers=bearer(key))
    assert r.status_code in (404, 422), r.text
    r = c.get("/api/v1/messages?mailbox=shop&site=shop", headers=bearer(key))
    assert r.status_code == 200 and r.json()["data"]["mailbox"] == "shop"
    r = c.get("/api/v1/messages?mailbox=sales&site=main", headers=bearer(key))
    assert r.status_code == 200 and r.json()["data"]["mailbox"] == "sales"


def test_draft_routes_never_take_a_recipient(env):
    store, s = env
    mid = inbound(store, sender="customer@example.test")
    key = agent(store, "bot", {"sales": ["read_list", "read_body", "draft_reply", "draft_edit"]})
    c = api_client(store, s)
    h = bearer(key)
    for extra in ({"to": "x@evil.test"}, {"cc": "x@evil.test"}, {"recipient": "x@evil.test"},
                  {"attachments": ["a"]}):
        assert_error_shape(c.post(f"/api/v1/messages/{mid}/reply-draft",
                                  json={"body": "Thanks.", **extra}, headers=h), 422)
    r = c.post(f"/api/v1/messages/{mid}/reply-draft", json={"body": "Thanks, we will call."},
               headers=h)
    assert r.status_code == 200, r.text
    did = r.json()["data"]["draft_id"]
    assert store.get_draft(did)["recipient"] == "customer@example.test"
    assert_error_shape(c.patch(f"/api/v1/drafts/{did}", json={"to": "x@evil.test"}, headers=h),
                       422)
    r = c.patch(f"/api/v1/drafts/{did}", json={"body": "Thanks, we will call you today."},
                headers=h)
    assert r.status_code == 200, r.text
    assert c.get(f"/api/v1/drafts/{did}", headers=h).status_code == 200
    assert c.get("/api/v1/drafts", headers=h).json()["data"]["drafts"][0]["draft_id"] == did
    # compose needs its own capability
    e = assert_error_shape(c.post("/api/v1/drafts", json={"to": "a@example.test", "subject": "Hi",
                                                          "body": "Hello."}, headers=h), 403)
    assert e["capability"] == "draft_new"
    r = c.delete(f"/api/v1/drafts/{did}", headers=h)
    assert r.status_code == 200, r.text
    assert store.get_draft(did)["state"] not in ("PENDING", "DRAFT")


def test_key_never_in_logs(env, caplog):
    from mailforge.api.routes import _redact_server_logs

    store, s = env
    mid = inbound(store)
    key = agent(store, "bot", {"sales": ["read_list", "tag"]})
    secret = key.split("_", 2)[2]
    caplog.set_level(logging.DEBUG)
    c = api_client(store, s)
    c.get("/api/v1/messages", headers=bearer(key))
    c.post(f"/api/v1/messages/{mid}/tags", json={"add": ["tax"]}, headers=bearer(key))
    bad = key[:-1] + ("A" if key[-1] != "A" else "B")
    c.get("/api/v1/messages", headers=bearer(bad))
    c.get(f"/api/v1/messages?key={key}", headers=bearer(key))
    _redact_server_logs()
    # what the web server writes for a request line that carries a key
    logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:5",
                                             "GET", f"/api/v1/messages?key={key}", "1.1", 422)
    logging.getLogger("uvicorn.error").warning("bad request from %s", key)
    assert caplog.records, "nothing was logged: the check would prove nothing"
    # The test's own HTTP client (httpx) logs the URL it requested; that is the
    # caller's log, not MailForge's.
    server = [r for r in caplog.records if not r.name.startswith("httpx")]
    text = "\n".join(r.getMessage() for r in server) + "".join(str(r.args) for r in server)
    assert key not in text and secret not in text and bad not in text
    dump = json.dumps([[tuple(r) for r in store.conn.execute(f"SELECT * FROM {t}")]
                       for t in ("agent_actions", "audit_log", "agent_keys")], default=str)
    assert secret not in dump and bad.split("_", 2)[2] not in dump
