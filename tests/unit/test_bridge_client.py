"""``mailforge bridge`` is an HTTP client of the agent API: key from the
environment or a file (refused with a how-to without one), every op of the
bridge reaches a route, the API's refusals come back in the old JSON shape,
and the client never opens the mail store."""

from __future__ import annotations

import io
import json
import os

import pytest
from _agentkit import _registry_and_limits  # noqa: F401  (autouse fixture)
from _agentkit import agent, inbound, settings
from _apikit import BASE, api_client

from mailforge import bridge_client as bcl
from mailforge import bridge_cli
from mailforge.api import registry
from mailforge.db.store import open_store

# One realistic payload per bridge op (what the OpenClaw plugin sends, minus site).
PAYLOADS: dict[str, dict] = {
    "list": {"limit": 5, "view": "inbox", "unread_only": True},
    "get": {"message_id": 3}, "weekly-summary": {"days": 7},
    "reference-search": {"query": "refund", "limit": 3}, "notes": {"limit": 5, "days": 9},
    "status": {}, "daily-brief": {}, "drafts": {"state": "PENDING", "limit": 5,
                                                  "include_inactive": False},
    "draft": {"draft_id": 4, "history": True}, "attachments": {"message_id": 3},
    "outbox": {"kind": "sent", "limit": 5}, "sent": {"id": 6}, "trash-queue": {"limit": 5},
    "config-summary": {}, "activity": {"limit": 5}, "templates": {}, "template": {"id": 2},
    "references": {}, "reference": {"id": 2, "max_chars": 500},
    "guidance": {"kind": "policy", "max_chars": 500},
    "guidance-history": {"kind": "policy", "id": 1, "version": "v1"},
    "propose": {"message_id": 3}, "revise": {"draft_id": 4, "feedback": "shorter"},
    "compose": {"to": "a@example.test", "subject": "s", "body": "b", "from": "sales",
                "author": "x"},
    "reply": {"message_id": 3, "body": "b", "subject": "s", "author": "x"},
    "edit-draft": {"draft_id": 4, "body": "b", "subject": "s", "author": "x"},
    "withdraw-draft": {"draft_id": 4, "author": "x"},
    "note-add": {"title": "t", "body": "b", "kind": "request", "message_ids": [3, 4]},
    "mark-read": {"ids": [3, 4, 5], "seen": True, "author": "x"},
    "archive": {"ids": [3], "archived": True}, "trash": {"ids": [3, 4], "trashed": False},
    "flag": {"id": 3, "label": "POTENTIAL_SPAM", "note": "n"},
    "template-save": {"name": "n", "body": "b"}, "template-delete": {"id": 2},
    "reference-save": {"filename": "a.md", "text": "t"}, "reference-delete": {"id": 2},
    "reference-reindex": {"id": 2},
    "policy-save": {"text": "t", "expected_sha256": "0" * 64},
    "guidance-refresh": {}, "guidance-revert": {"kind": "policy", "version": "v1"},
}


def test_site_flag_wins_and_a_payload_site_that_differs_is_refused():
    c = bcl.request_for("list", "main", {"site": "main"})
    assert c.query["site"] == "main"
    with pytest.raises(bcl.ClientError) as e:
        bcl.request_for("list", "main", {"site": "shop"})
    assert e.value.code == "invalid_request"


def test_the_bridge_has_exactly_the_40_ops_this_table_knows():
    assert set(PAYLOADS) == set(bridge_cli.OPS) and len(PAYLOADS) == 40


@pytest.mark.parametrize("op", sorted(PAYLOADS))
def test_every_bridge_op_reaches_a_declared_route(op):
    call = bcl.request_for(op, "main", PAYLOADS[op])
    specs = [r for r in registry.ROUTES if r.op == op and r.method == call.method]
    assert any(_matches(r.path, call.path) for r in specs), (op, call)
    spec = next(r for r in specs if _matches(r.path, call.path))
    allowed = {n for n, _t, _d in spec.query}
    assert set(call.query) <= allowed, (op, set(call.query) - allowed)
    body_names = {n for n, _t, _d in spec.body}
    assert set(call.body or {}) <= body_names, (op, set(call.body or {}) - body_names)
    assert "author" not in call.query and "author" not in (call.body or {})
    assert "{" not in call.path


def _matches(template: str, path: str) -> bool:
    import re

    return re.fullmatch(re.sub(r"\{[a-z_]+\}", "[0-9]+", template), path) is not None


def test_bulk_ids_spread_over_path_and_body_and_compose_from_is_the_mailbox():
    c = bcl.request_for("mark-read", "main", {"ids": [3, 4, 5], "seen": False})
    assert (c.method, c.path, c.body) == ("POST", "/api/v1/messages/3/seen",
                                         {"seen": False, "ids": [4, 5]})
    assert c.query == {"site": "main"}
    c = bcl.request_for("compose", "main", {"to": "a@example.test", "subject": "s", "body": "b",
                                            "from": "support"})
    assert c.query == {"mailbox": "support", "site": "main"} and "from" not in c.body
    n = bcl.request_for("note-add", "main", {"title": "t"})
    assert (n.method, n.path) == ("POST", "/api/v1/notes")
    n = bcl.request_for("note-add", "main", {"title": "t", "message_ids": [7, 8]})
    assert n.path == "/api/v1/messages/7/note" and n.body == {"title": "t", "ids": [8]}
    # activity and other own-identity calls carry no site
    assert bcl.request_for("activity", "main", {"limit": 3}).query == {"limit": "3"}


def test_bad_input_is_refused_before_any_call():
    for op, payload in (("get", {}), ("get", {"message_id": "3"}), ("get", {"message_id": 0}),
                        ("mark-read", {"ids": "3"}), ("mark-read", {})):
        with pytest.raises(bcl.ClientError):
            bcl.request_for(op, "main", payload)


# ------------------------------------------------------------------ key and address
def test_no_key_refuses_with_how_to_make_one(monkeypatch, capsys):
    monkeypatch.delenv(bcl.KEY_ENV, raising=False)
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
    assert bridge_cli.run_bridge("status", "main", None, "http://127.0.0.1:9") == 2
    out = json.loads(capsys.readouterr().out)
    assert out["error"]["code"] == "no_key"
    assert "ask the owner" in out["error"]["message"] and "--preset" not in out["error"]["message"]


def test_key_file_rules(tmp_path):
    key = "mfk_" + "a" * 8 + "_" + "b" * 43
    f = tmp_path / "k"
    f.write_text(key + "\n", encoding="utf-8")
    f.chmod(0o600)
    assert bcl.read_key(str(f)) == key
    if os.name != "nt":  # Windows has no such mode bits
        f.chmod(0o644)
        with pytest.raises(bcl.ClientError, match="readable by everyone"):
            bcl.read_key(str(f))
        f.chmod(0o600)
    f.write_text("not-a-key", encoding="utf-8")
    with pytest.raises(bcl.ClientError) as e:
        bcl.read_key(str(f))
    assert e.value.code == "bad_key" and "not-a-key" not in e.value.message
    with pytest.raises(bcl.ClientError) as e:
        bcl.read_key(str(tmp_path / "missing"))
    assert e.value.code == "no_key"
    assert bcl.read_key(None, {bcl.KEY_ENV: key}) == key
    # a given file wins over the environment, even when the file is bad
    with pytest.raises(bcl.ClientError):
        bcl.read_key(str(f), {bcl.KEY_ENV: key})


def test_address_rules(monkeypatch):
    assert bcl.base_url("http://127.0.0.1:8123/") == "http://127.0.0.1:8123"
    assert bcl.base_url(None, {"MAILFORGE_UI_PORT": "8123"}) == "http://127.0.0.1:8123"
    assert bcl.base_url(None, {bcl.URL_ENV: "https://mail.example.lan"}) == "https://mail.example.lan"
    for bad in ("http://mail.example.lan:80", "ftp://127.0.0.1", "http://u:p@127.0.0.1:1",
                "http://127.0.0.1:1/api", "http://127.0.0.1:1/?k=v"):
        with pytest.raises(bcl.ClientError):
            bcl.base_url(bad)


def test_pinned_port_in_config_is_used_by_service_and_client(tmp_path, monkeypatch):
    monkeypatch.setenv("MAILFORGE_HOME", str(tmp_path))
    monkeypatch.delenv("MAILFORGE_UI_PORT", raising=False)
    from mailforge import paths
    from mailforge.config import Settings, configured_ui_port
    from mailforge.ui.app import persistent_port

    assert configured_ui_port() is None
    cfg = paths.config_file()
    cfg.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setitem(Settings.model_config, "toml_file", str(cfg))
    cfg.write_text("[ui]\nport = 48123\n", encoding="utf-8")
    assert configured_ui_port() == 48123 and persistent_port() == 48123
    # the port file (what DisPatch's Emails tab reads) follows the pin
    assert paths.private_file("ui_port").read_text(encoding="utf-8").strip() == "48123"
    assert bcl.base_url(None, {}) == "http://127.0.0.1:48123"
    monkeypatch.setenv("MAILFORGE_UI_PORT", "48200")  # the environment still wins
    assert persistent_port() == 48200
    cfg.write_text("[ui]\nport = 70000\n", encoding="utf-8")  # out of range: ignored, not a crash
    monkeypatch.delenv("MAILFORGE_UI_PORT")
    assert configured_ui_port() is None


# ------------------------------------------------------------------ against the real API
class _Wire:
    """The client's transport, wired to the API's test client (no socket needed)."""

    def __init__(self, client):
        self.client = client
        self.calls: list[tuple[str, str]] = []

    def __call__(self, method, url, headers, body, timeout):
        assert url.startswith(BASE)
        self.calls.append((method, url[len(BASE):]))
        r = self.client.request(method, url[len(BASE):], headers=headers, content=body)
        return r.status_code, dict(r.headers), r.content


@pytest.fixture()
def world(tmp_path):
    s = settings()
    with open_store(tmp_path / "b.db") as store:
        yield store, s


def _run(world, key, action, payload, site="main", capsys=None, monkeypatch=None):
    store, s = world
    wire = _Wire(api_client(store, s))
    monkeypatch.setenv(bcl.KEY_ENV, key)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    code = bcl.main(action, site, url=BASE, send=wire)
    return code, json.loads(capsys.readouterr().out), wire


def test_bridge_cli_uses_http(world, capsys, monkeypatch):
    store, s = world
    mid = inbound(store, "sales", uid=1)
    key = agent(store, "reader", {"sales": ["read_list", "read_body"]})
    # a read works, as the agent, through the API
    code, out, wire = _run(world, key, "get", {"message_id": mid}, capsys=capsys,
                           monkeypatch=monkeypatch)
    assert code == 0 and out["ok"] is True and out["data"]["id"] == mid
    assert wire.calls == [("GET", f"/api/v1/messages/{mid}?site=main")]
    # the agent's activity log has the call: the bridge is a client, not a back door
    assert store.conn.execute("SELECT COUNT(*) FROM agent_actions WHERE agent_id='reader'"
                              ).fetchone()[0] == 1
    # a write without the capability is refused by the API, in the old JSON shape
    code, out, _ = _run(world, key, "mark-read", {"ids": [mid]}, capsys=capsys,
                        monkeypatch=monkeypatch)
    assert code == 2 and out["ok"] is False and out["error"]["code"] == "forbidden"
    assert out["error"]["capability"] == "change_state"
    # a bad key is 401 -> exit 2, and the key never appears in the output
    bad = "mfk_" + "z" * 8 + "_" + "y" * 43
    code, out, _ = _run(world, bad, "status", {}, capsys=capsys, monkeypatch=monkeypatch)
    assert code == 2 and out["error"]["code"] == "unauthorized"
    assert bad not in json.dumps(out)


def test_site_binds_item_routes_and_a_foreign_site_reads_as_not_found(world, capsys, monkeypatch):
    store, s = world
    sales = inbound(store, "sales", uid=1)
    shop = inbound(store, "shop", uid=1)
    key = agent(store, "reader", {"sales": ["read_body"], "shop": ["read_body"]})
    code, out, _ = _run(world, key, "get", {"message_id": sales}, site="main", capsys=capsys,
                        monkeypatch=monkeypatch)
    assert code == 0
    code, out, _ = _run(world, key, "get", {"message_id": shop}, site="main", capsys=capsys,
                        monkeypatch=monkeypatch)
    assert code == 2 and out["error"]["code"] == "not_found"
    code, out, _ = _run(world, key, "get", {"message_id": shop}, site="shop", capsys=capsys,
                        monkeypatch=monkeypatch)
    assert code == 0 and out["data"]["site_id"] == "shop"


def test_several_mailboxes_on_a_site_ask_for_the_mailbox(world, capsys, monkeypatch):
    store, s = world
    inbound(store, "sales", uid=1)
    inbound(store, "support", uid=1)
    key = agent(store, "reader", {"sales": ["read_list"], "support": ["read_list"]})
    code, out, _ = _run(world, key, "list", {}, capsys=capsys, monkeypatch=monkeypatch)
    assert code == 2 and "mailbox" in out["error"]["message"]
    code, out, _ = _run(world, key, "list", {"mailbox": "support"}, capsys=capsys,
                        monkeypatch=monkeypatch)
    assert code == 0 and out["data"]["mailbox"] == "support"


def test_an_unreachable_mailforge_is_a_clear_exit_1(capsys, monkeypatch):
    key = "mfk_" + "a" * 8 + "_" + "b" * 43
    monkeypatch.setenv(bcl.KEY_ENV, key)
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
    assert bcl.main("status", "main", url="http://127.0.0.1:9") == 1
    out = json.loads(capsys.readouterr().out)
    assert out["error"]["code"] == "unreachable" and key not in json.dumps(out)


def test_the_client_has_no_send_and_no_store():
    text = open(bcl.__file__, encoding="utf-8").read().lower()
    for word in ("open_store", "smtp", "keyring", "transmit_and_record", "mail.outbox"):
        assert word not in text, word
