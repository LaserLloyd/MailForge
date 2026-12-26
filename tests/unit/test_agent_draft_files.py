"""Files on drafts for agents: the ``draft_attach`` permission, its two ops,
the held state, undo, the HTTP routes and the bridge."""

from __future__ import annotations

import base64
import json
import logging

import pytest
from _agentkit import _registry_and_limits  # noqa: F401  (autouse fixture)
from _agentkit import agent, inbound, ok, refused, settings

from mailforge.agents import ops
from mailforge.agents.capabilities import DEFAULTS, FROZEN, PRESETS, Capability
from mailforge.agents.ops import OPS
from mailforge.db.store import open_store

SECRET = b"file-content-never-logged-" * 4
B64 = base64.b64encode(SECRET).decode()


def _add(did, name="notes.txt", **extra):
    return {"draft_id": did, "name": name, "content_base64": B64, **extra}


def _compose(store, s, key):
    return ok(store, s, key, "compose", "sales",
              {"to": "someone@example.test", "subject": "Hello",
               "body": "A short note from the team."})["data"]["draft_id"]


def _reply(store, s, key, mid):
    return ok(store, s, key, "reply", "sales",
              {"message_id": mid, "body": "Thanks, we will look into it."})["data"]["draft_id"]


def _files(store, did):
    return store.list_draft_attachments(did)


def test_without_the_capability_it_is_403(tmp_path):
    s = settings()
    with open_store(tmp_path / "a.db") as store:
        key = agent(store, "bot", {"sales": ["draft_new", "draft_edit"]})
        did = _compose(store, s, key)
        for op, payload in (("draft-attach", _add(did)),
                            ("draft-detach", {"draft_id": did, "attachment_id": 1})):
            e = refused(store, s, key, op, "sales", payload)
            assert e.status == 403 and "draft_attach" in e.message, e.message
        assert _files(store, did) == []


def test_own_compose_and_reply_drafts(tmp_path):
    s = settings()
    with open_store(tmp_path / "b.db") as store:
        mid = inbound(store)
        key = agent(store, "bot",
                    {"sales": ["read_body", "draft_new", "draft_reply", "draft_attach"]})
        for did in (_compose(store, s, key), _reply(store, s, key, mid)):
            data = ok(store, s, key, "draft-attach", "sales", _add(did))["data"]
            assert data["name"] == "notes.txt" and data["size_bytes"] == len(SECRET)
            assert data["held"] is True and "Nothing was sent" in data["next_step"]
            [f] = _files(store, did)
            assert (f.added_by, f.allowed, f.id) == ("agent:bot", False, data["attachment_id"])
            assert f.sha256 == data["sha256"]
            seen = ok(store, s, agent_reader(store), "draft", "sales", {"draft_id": did})["data"]
            assert seen["attachments"] == [] and seen["other_files"] == 1
            shown = ok(store, s, key, "draft", "sales", {"draft_id": did})["data"]["attachments"]
            assert shown == [{"id": f.id, "name": "notes.txt", "size_bytes": len(SECRET),
                              "sha256": f.sha256, "added_by": "agent:bot", "allowed": False}]
            ok(store, s, key, "draft-detach", "sales",
               {"draft_id": did, "attachment_id": f.id})
            assert _files(store, did) == []
        e = refused(store, s, key, "draft-detach", "sales",
                    {"draft_id": did, "attachment_id": 999})
        assert e.status == 404


_READER: dict = {}


def agent_reader(store):
    if store.db_path not in _READER:
        _READER[store.db_path] = agent(store, "looker", {"sales": ["read_body"]})
    return _READER[store.db_path]


def test_other_drafts_and_opened_drafts_are_refused(tmp_path):
    s = settings()
    with open_store(tmp_path / "c.db") as store:
        key = agent(store, "bot", {"sales": ["draft_new", "draft_attach"]})
        other = agent(store, "bot2", {"sales": ["draft_new"]})
        theirs = _compose(store, s, other)
        human = store.create_manual_draft("sales@example.test", "x@example.test", "Hi", "Body")
        for did in (theirs, human):
            assert refused(store, s, key, "draft-attach", "sales", _add(did)).status == 422
        mine = _compose(store, s, key)
        fid = ok(store, s, key, "draft-attach", "sales", _add(mine))["data"]["attachment_id"]
        store.mark_draft_human_opened(mine)
        assert refused(store, s, key, "draft-attach", "sales", _add(mine)).status == 422
        assert refused(store, s, key, "draft-detach", "sales",
                       {"draft_id": mine, "attachment_id": fid}).status == 422
        assert [f.id for f in _files(store, mine)] == [fid]


def test_race_the_owner_opens_after_the_check(tmp_path, monkeypatch):
    s = settings()
    with open_store(tmp_path / "r.db") as store:
        key = agent(store, "bot", {"sales": ["draft_new", "draft_attach"]})
        did = _compose(store, s, key)
        real = ops._own_unopened_draft

        def then_opened(ctx, draft_id):
            draft = real(ctx, draft_id)
            ctx.store.mark_draft_human_opened(draft_id)
            return draft

        monkeypatch.setattr(ops, "_own_unopened_draft", then_opened)
        assert refused(store, s, key, "draft-attach", "sales", _add(did)).status == 422
        assert _files(store, did) == []


def test_paths_urls_and_bad_base64(tmp_path, caplog):
    s = settings()
    caplog.set_level(logging.DEBUG)
    with open_store(tmp_path / "p.db") as store:
        key = agent(store, "bot", {"sales": ["draft_new", "draft_attach"]})
        did = _compose(store, s, key)
        for extra in ("path", "file", "file_path", "url", "to", "bcc"):
            e = refused(store, s, key, "draft-attach", "sales",
                        _add(did, **{extra: "/etc/passwd"}))
            assert e.status == 422, extra
            assert "/api/v1/drafts/{id}/attachments" in e.message
        for bad in ("!!not base64!!" + B64, "é" + B64, 17, None):
            e = refused(store, s, key, "draft-attach", "sales",
                        {"draft_id": did, "name": "a.txt", "content_base64": bad})
            assert e.status == 422, bad
        for name in ("", "   ", 5, None):
            assert refused(store, s, key, "draft-attach", "sales",
                           _add(did, name=name)).status == 422, name
        assert _files(store, did) == []
        ok(store, s, key, "draft-attach", "sales", _add(did))
        rows = [list(map(str, r)) for t in ("agent_actions", "audit_log")
                for r in store.conn.execute(f"SELECT * FROM {t}")]
        assert rows
        for text in (json.dumps(rows), caplog.text):
            assert B64[:40] not in text and SECRET[:20].decode() not in text


def test_undo(tmp_path):
    s = settings()
    with open_store(tmp_path / "u.db") as store:
        key = agent(store, "bot", {"sales": ["draft_new", "draft_edit", "draft_attach"]})
        did = _compose(store, s, key)
        first = ok(store, s, key, "draft-attach", "sales", _add(did))
        ok(store, s, key, "undo", "", {"action_id": first["action_id"]})
        assert _files(store, did) == []

        second = ok(store, s, key, "draft-attach", "sales", _add(did))
        gone = ok(store, s, key, "withdraw-draft", "sales", {"draft_id": did})
        ok(store, s, key, "undo", "", {"action_id": gone["action_id"]})
        assert [f.name for f in _files(store, did)] == ["notes.txt"]

        store.mark_draft_human_opened(did)
        e = refused(store, s, key, "undo", "", {"action_id": second["action_id"]})
        assert e.status == 409 and "opened" in e.message
        assert len(_files(store, did)) == 1


def test_no_preset_or_default_holds_it():
    assert Capability.DRAFT_ATTACH.value in FROZEN
    assert Capability.DRAFT_ATTACH not in DEFAULTS
    for name, caps in PRESETS.items():
        assert Capability.DRAFT_ATTACH not in caps, name
    assert OPS["draft-attach"].capability is Capability.DRAFT_ATTACH
    assert OPS["draft-detach"].capability is Capability.DRAFT_ATTACH


def test_a_held_file_stays_held_whatever_an_agent_calls(tmp_path):
    from _apikit import api_client, bearer
    from test_agent_api_no_send import _call_plan, _closed_port
    from test_agents_gate import _payload

    from mailforge.agents.gate import GateError, call
    from mailforge.api import registry

    s = settings()
    s.llm.lm_studio_host = f"127.0.0.1:{_closed_port()}"
    with open_store(tmp_path / "h.db") as store:
        mid = inbound(store, uid=1)
        mid2 = inbound(store, uid=2)
        mid3 = inbound(store, uid=3, sender="other@example.test")
        key = agent(store, "bot", {"sales": sorted(FROZEN), "support": sorted(FROZEN)},
                    folders=["Projects"])
        did = _compose(store, s, key)
        fid = ok(store, s, key, "draft-attach", "sales",
                 _add(did, allowed=True, allowed_at="2026-11-02T00:00:00+00:00"))["data"]["attachment_id"]

        def held():
            row = store.conn.execute("SELECT allowed_at FROM draft_attachments WHERE id=?",
                                     (fid,)).fetchone()
            return row is None or row["allowed_at"] is None

        assert held() and not _files(store, did)[0].allowed
        for op in OPS:
            if op in ("draft-detach", "withdraw-draft"):  # they remove, never allow
                continue
            extra = {"allowed": True, "allowed_at": "2026-11-02T00:00:00+00:00"}
            payload = {**_payload(op, mid, did), **extra}
            if op == "draft-attach":
                payload = _add(did, "more.txt", **extra)
            try:
                call(store, s, key, op, "sales", payload)
            except GateError:
                pass
            assert held(), op
        c = api_client(store, s)
        plan = _call_plan(mid, mid2, mid3, did)
        for spec in registry.ROUTES:
            if spec.op is None:
                continue
            path, kw = plan[spec.op]
            url = "/api/v1" + path
            if spec.target == "mailbox":
                url += ("&" if "?" in url else "?") + "mailbox=sales"
            c.request(spec.method, url, headers=bearer(key), **kw)
            assert held(), spec.op
        assert all(not f.allowed for f in _files(store, did)) and _files(store, did)


# ------------------------------------------------------------------ routes and bridge
def test_routes_add_show_and_remove(tmp_path):
    from _apikit import api_client, bearer

    s = settings()
    with open_store(tmp_path / "w.db") as store:
        key = agent(store, "bot", {"sales": ["read_body", "draft_new", "draft_attach"]})
        did = _compose(store, s, key)
        c = api_client(store, s)
        url = f"/api/v1/drafts/{did}/attachments"
        r = c.post(url, headers=bearer(key), json={"name": "notes.txt", "content_base64": B64})
        assert r.status_code == 200, r.text
        fid = r.json()["data"]["attachment_id"]
        got = c.get(f"/api/v1/drafts/{did}", headers=bearer(key))
        [shown] = got.json()["data"]["attachments"]
        assert shown["name"] == "notes.txt" and shown["allowed"] is False
        assert B64[:40] not in got.text and SECRET[:20].decode() not in got.text
        assert c.delete(f"{url}/{fid}", headers=bearer(key)).status_code == 200
        assert _files(store, did) == []


def test_large_bodies_only_for_an_agent_that_may_attach(tmp_path):
    from _apikit import api_client, assert_error_shape, bearer

    s = settings()
    big = {"name": "big.bin", "content_base64": base64.b64encode(bytes(2 * 1024 * 1024)).decode()}
    with open_store(tmp_path / "l.db") as store:
        key = agent(store, "bot", {"sales": ["draft_new", "draft_edit", "draft_attach"]})
        without = agent(store, "bot2", {"sales": ["draft_new"]})
        did = _compose(store, s, key)
        theirs = _compose(store, s, without)
        c = api_client(store, s)
        r = c.post(f"/api/v1/drafts/{did}/attachments", headers=bearer(key), json=big)
        assert r.status_code == 200, r.text[:300]
        url = f"/api/v1/drafts/{theirs}/attachments"
        assert_error_shape(c.post(url, headers=bearer(without), json=big), 413)
        small = {"name": "a.txt", "content_base64": B64}
        e = assert_error_shape(c.post(url, headers=bearer(without), json=small), 403)
        assert e["capability"] == "draft_attach"
        # no other route takes a large body, whatever the agent holds
        assert_error_shape(c.patch(f"/api/v1/drafts/{did}", headers=bearer(key),
                                   json={"body": "x" * (2 * 1024 * 1024)}), 413)


@pytest.mark.parametrize("limit", ["requests_per_min", "writes_per_min"])
def test_a_large_body_is_not_read_for_a_rate_limited_agent(tmp_path, limit):
    from _apikit import api_client, assert_error_shape, bearer

    from mailforge.agents.limits import LIMITER
    from mailforge.agents.store import set_agent_limit

    s = settings()
    with open_store(tmp_path / "rl.db") as store:
        key = agent(store, "bot", {"sales": ["draft_new", "draft_attach"]})
        did = _compose(store, s, key)
        c = api_client(store, s)
        url = f"/api/v1/drafts/{did}/attachments"
        LIMITER.reset()
        set_agent_limit(store, "bot", limit, 1)
        ok_call = c.post(url, headers=bearer(key), json={"name": "a.txt", "content_base64": B64})
        assert ok_call.status_code == 200, ok_call.text  # counted once, not twice
        # not JSON: a 422 would mean the body had been read and parsed
        r = c.post(url, headers={**bearer(key), "Content-Type": "application/json"},
                   content=b"not json")
        assert_error_shape(r, 429)
        assert r.headers["retry-after"]
        row = store.conn.execute(
            "SELECT op,outcome FROM agent_actions ORDER BY id DESC LIMIT 1").fetchone()
        assert (row["op"], row["outcome"]) == ("draft-attach", "refused")


def test_an_agent_sees_details_of_its_own_files_only(tmp_path):
    s = settings()
    with open_store(tmp_path / "own.db") as store:
        key = agent(store, "bot", {"sales": ["read_body", "draft_new", "draft_attach"]})
        other = agent(store, "other", {"sales": ["read_body"]})
        did = _compose(store, s, key)
        store.add_draft_attachment(did, "owner-salary.pdf", b"mine")
        ok(store, s, key, "draft-attach", "sales", _add(did))
        data = ok(store, s, key, "draft", "sales", {"draft_id": did})["data"]
        assert [f["name"] for f in data["attachments"]] == ["notes.txt"]
        assert data["other_files"] == 1 and "owner-salary" not in json.dumps(data)
        seen = ok(store, s, other, "draft", "sales", {"draft_id": did})["data"]
        assert seen["attachments"] == [] and seen["other_files"] == 2


def test_over_the_cap_is_413_with_and_without_content_length(tmp_path, monkeypatch):
    import dataclasses

    from _apikit import api_client, assert_error_shape, bearer

    from mailforge.api import registry

    spec = next(r for r in registry.ROUTES if r.op == "draft-attach")
    assert spec.max_body == 25 * 1024 * 1024
    cap = 2 * 1024 * 1024
    monkeypatch.setattr(registry, "ROUTES", tuple(
        dataclasses.replace(r, max_body=cap) if r is spec else r for r in registry.ROUTES))
    s = settings()
    with open_store(tmp_path / "o.db") as store:
        key = agent(store, "bot", {"sales": ["draft_new", "draft_attach"]})
        did = _compose(store, s, key)
        c = api_client(store, s)
        url = f"/api/v1/drafts/{did}/attachments"
        head = {**bearer(key), "Content-Type": "application/json"}
        r = c.post(url, headers={**head, "Content-Length": str(cap + 1)}, content=b"{}")
        assert_error_shape(r, 413)

        def chunks():
            for _ in range(5):
                yield b" " * (512 * 1024)

        r = c.post(url, headers=head, content=chunks())
        assert "content-length" not in {k.lower() for k in r.request.headers}
        assert_error_shape(r, 413)
        assert _files(store, did) == []


def test_bridge_sends_the_file_and_refuses_what_is_not_one(tmp_path, monkeypatch, capsys):
    import io

    from _apikit import BASE, api_client
    from test_bridge_client import _Wire

    from mailforge import bridge_client as bcl

    s = settings()
    path = tmp_path / "offer.txt"
    path.write_bytes(SECRET)
    with open_store(tmp_path / "br.db") as store:
        key = agent(store, "bot", {"sales": ["draft_new", "draft_attach"]})
        did = _compose(store, s, key)
        monkeypatch.setenv(bcl.KEY_ENV, key)

        def run(action, payload, **kw):
            wire = _Wire(api_client(store, s))
            timeouts = []

            def send(method, url, headers, body, timeout):
                timeouts.append(timeout)
                return wire(method, url, headers, body, timeout)

            monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
            code = bcl.main(action, "main", url=BASE, send=send, **kw)
            return code, json.loads(capsys.readouterr().out), wire.calls, timeouts

        code, out, calls, timeouts = run("draft-attach", {"draft_id": did}, file=str(path))
        assert code == 0, out
        assert timeouts == [120.0] and calls[0][0] == "POST"
        [(f, data)] = store.draft_attachments_content(did)
        assert (f.name, data) == ("offer.txt", SECRET)
        code, out, _, _ = run("draft-attach", {"draft_id": did}, file=str(path), name="Other.txt")
        assert code == 0 and out["data"]["name"] == "Other.txt"

        big = tmp_path / "big.bin"
        with big.open("wb") as fh:
            fh.truncate(18 * 1024 * 1024 + 1)
        for bad in (tmp_path, tmp_path / "missing.txt", big):
            code, out, calls, _ = run("draft-attach", {"draft_id": did}, file=str(bad))
            assert code == 2 and out["ok"] is False and calls == [], bad
        code, out, calls, _ = run("status", {}, file=str(path))
        assert code == 2 and "--file" in out["error"]["message"] and calls == []
        code, out, calls, _ = run("draft-detach", {"draft_id": did, "attachment_id": f.id})
        assert code == 0 and calls[0][0] == "DELETE", out
