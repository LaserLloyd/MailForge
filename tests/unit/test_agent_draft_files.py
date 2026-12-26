"""Files on drafts for agents: the ``draft_attach`` permission, its two ops,
the held state, undo, the HTTP routes and the bridge."""

from __future__ import annotations

import base64
import json
import logging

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
        key = agent(store, "bot", {"sales": ["draft_new", "draft_reply", "draft_attach"]})
        for did in (_compose(store, s, key), _reply(store, s, key, mid)):
            data = ok(store, s, key, "draft-attach", "sales", _add(did))["data"]
            assert data["name"] == "notes.txt" and data["size_bytes"] == len(SECRET)
            assert data["held"] is True and "Nothing was sent" in data["next_step"]
            [f] = _files(store, did)
            assert (f.added_by, f.allowed, f.id) == ("agent:bot", False, data["attachment_id"])
            assert f.sha256 == data["sha256"]
            shown = ok(store, s, agent_reader(store), "draft", "sales",
                       {"draft_id": did})["data"]["attachments"]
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
