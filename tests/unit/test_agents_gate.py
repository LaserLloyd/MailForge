"""The agent gate: keys, grants per mailbox and capability, not-found for
anything outside the agent's mailboxes, rate limits, the bad-key lockout, the
action log and the hash chain, and the draft rules."""

from __future__ import annotations

import os
import json
import logging

import pytest
from _agentkit import agent, inbound, ok, refused, settings  # noqa: F401
from _agentkit import _registry_and_limits  # noqa: F401  (autouse fixture)

from mailforge.agents import store as astore
from mailforge.agents.capabilities import FROZEN, Capability
from mailforge.agents.gate import GateError, call
from mailforge.agents.keys import KEY_RE, issue_key, revoke_key, rotate_key
from mailforge.agents.limits import LIMITER
from mailforge.agents.ops import OP_CAPABILITY, OPS
from mailforge.db.store import open_store

ALL = sorted(FROZEN)


# ------------------------------------------------------------------ keys
def test_key_issue_rotate_revoke(tmp_path):
    s = settings()
    with open_store(tmp_path / "k.db") as store:
        inbound(store)
        key = agent(store, "bot", {"sales": ["read_list"]})
        m = KEY_RE.match(key)
        assert m and key.startswith("mfk_")
        rows = store.conn.execute("SELECT * FROM agent_keys").fetchall()
        assert len(rows) == 1
        # only a hash is stored, never the key or the secret part
        dump = "\n".join(str(tuple(r)) for r in rows)
        assert key not in dump and m.group(2) not in dump
        assert len(rows[0]["secret_sha256"]) == 64
        ok(store, s, key, "list", "sales")

        new, _ = rotate_key(store, "bot", grace_s=600)
        ok(store, s, key, "list", "sales")  # old key: inside the grace window
        ok(store, s, new, "list", "sales")
        store.conn.execute("UPDATE agent_keys SET grace_until='2000-01-01T00:00:00+00:00' "
                           "WHERE grace_until IS NOT NULL")
        store.conn.commit()
        assert refused(store, s, key, "list", "sales").status == 401  # grace over
        ok(store, s, new, "list", "sales")

        newer, _ = rotate_key(store, "bot", grace_s=0)
        assert refused(store, s, new, "list", "sales").status == 401  # grace 0 = at once
        ok(store, s, newer, "list", "sales")
        revoke_key(store, "bot")
        assert refused(store, s, newer, "list", "sales").status == 401

        again, _ = issue_key(store, "bot")
        astore.set_disabled(store, "bot", True)
        assert refused(store, s, again, "list", "sales").status == 401
        astore.set_disabled(store, "bot", False)
        ok(store, s, again, "list", "sales")
        # a tampered secret with a real key id is refused like an unknown id
        tampered = again[:-1] + ("A" if again[-1] != "A" else "B")
        e = refused(store, s, tampered, "list", "sales")
        assert e.status == 401 and e.message == refused(store, s, "mfk_zzzzzzzz_" + "x" * 43,
                                                         "list", "sales").message


def _payload(op: str, mid: int, did: int | None) -> dict:
    base = {"ids": [mid], "id": mid, "message_id": mid, "message_ids": [mid]}
    extra = {
        "state": {"state": "later"}, "tag": {"add": ["receipt"]}, "file": {"role": "receipts"},
        "move": {"folder": "Projects"}, "flag": {"label": "POTENTIAL_SPAM"},
        "reply": {"body": "Thanks, we will look into it."},
        "compose": {"to": "someone@example.test", "subject": "Hello",
                    "body": "A short note from the team."},
        "export-taxes": {"year": 2026}, "search": {"q": "Hello"},
        "attachment": {"attachment_id": 999999},
        "note-add": {"title": "seen", "body": "a note", "message_ids": [mid]},
        "draft-attach": {"name": "notes.txt", "content_base64": "aGVsbG8="},
        "draft-detach": {"attachment_id": 999999},
    }.get(op, {})
    if did is not None and OPS[op].draft_id:
        base["draft_id"] = did
    return {**base, **extra}


SKIP_MATRIX = {"propose", "revise", "reference-search", "status"}  # need a model server


@pytest.mark.parametrize("op", sorted(o for o in OPS if OP_CAPABILITY[o] != "implicit"
                                      and o not in SKIP_MATRIX))
def test_grant_matrix_enforced(tmp_path, op):
    """Each capability x (granted mailbox, ungranted mailbox, granted mailbox
    without that capability)."""
    s = settings()
    cap = OP_CAPABILITY[op]
    with open_store(tmp_path / "g.db") as store:
        mine = inbound(store, "sales", uid=1)
        theirs = inbound(store, "shop", uid=2)
        alt = {c.value for c in OPS[op].also}  # an op that two capabilities open (style) needs both missing
        others = [c for c in ALL if c != cap and c not in alt]
        key = agent(store, "bot", {"sales": [cap], "support": [cap], "shop": others},
                    folders=["Projects"] if cap == "move_folder" else None)
        # The capability is missing on "shop": refused, naming the capability.
        e = refused(store, s, key, op, "shop", _payload(op, theirs, None))
        assert e.status == 403 and e.capability == cap
        # A mailbox with no grant at all answers as if it did not exist.
        key2 = agent(store, "bot2", {"sales": [cap]},
                     folders=["Projects"] if cap == "move_folder" else None)
        assert refused(store, s, key2, op, "shop", _payload(op, theirs, None)).status == 404
        # Granted: the gate lets it through (the op itself may still refuse its input).
        did = None
        if OPS[op].draft_id:
            did = store.create_draft(mine, "tsales1", "customer@example.test", "Re: S", "b",
                                     "PENDING", {"agent_written": True})
            store.conn.execute("UPDATE drafts SET author='agent:bot' WHERE id=?", (did,))
            store.conn.commit()
        try:
            out = call(store, s, key, op, "sales", _payload(op, mine, did))
            assert out["ok"]
        except GateError as err:
            assert err.status in (404, 409, 422), (op, err.status, err.message)
            assert err.code != "forbidden"
        rows = store.conn.execute("SELECT outcome FROM agent_actions WHERE op=? ORDER BY id",
                                  (op,)).fetchall()
        assert [r["outcome"] for r in rows][:2] == ["refused", "refused"]


def test_site_wide_ops_need_every_mailbox_of_the_site(tmp_path):
    s = settings()
    with open_store(tmp_path / "w.db") as store:
        inbound(store)
        key = agent(store, "bot", {"sales": ["read_list"]})
        e = refused(store, s, key, "daily-brief", "sales")
        assert e.status == 403 and "every mailbox" in e.message
        astore.grant(store, "bot", "support", ["read_list"], known_mailboxes=["support"])
        assert ok(store, s, key, "daily-brief", "sales")["data"]["site_id"] == "main"


def test_ungranted_message_is_not_found(tmp_path):
    s = settings()
    with open_store(tmp_path / "n.db") as store:
        mine = inbound(store, "sales", uid=1)
        sibling = inbound(store, "support", uid=2)  # same site, other mailbox
        foreign = inbound(store, "shop", uid=3)
        key = agent(store, "bot", {"sales": ALL, "shop": []})
        for mid in (sibling, foreign, 999999):
            for op, payload in (("get", {"message_id": mid}), ("tag", {"ids": [mid], "add": ["tax"]}),
                                ("trash", {"ids": [mine, mid]}), ("attachments", {"message_id": mid})):
                e = refused(store, s, key, op, "sales", payload)
                assert e.status == 404, (op, mid)
                assert "not found" in e.message
        assert store.get_message(mine)["trashed"] == 0  # all-or-nothing
        listed = ok(store, s, key, "list", "sales")["data"]["messages"]
        assert [m["id"] for m in listed] == [mine]
        # search never shows another mailbox, even when asked by name
        store.index_message(mine)
        store.index_message(sibling)
        found = ok(store, s, key, "search", "sales", {"q": "account:support hello"})["data"]
        assert sibling not in [m["id"] for m in found["messages"]]


def test_rate_limits(tmp_path):
    s = settings()
    with open_store(tmp_path / "r.db") as store:
        mids = [inbound(store, uid=i) for i in range(1, 8)]
        key = agent(store, "bot", {"sales": ["read_list", "change_state", "tag"]})
        astore.set_agent_limit(store, "bot", "requests_per_min", 5)
        for _ in range(5):
            ok(store, s, key, "list", "sales")
        e = refused(store, s, key, "list", "sales")
        assert e.status == 429 and e.retry_after and e.retry_after >= 1
        LIMITER.reset()
        astore.set_agent_limit(store, "bot", "requests_per_min", 1000)
        # ids per call
        astore.set_agent_limit(store, "bot", "ids_per_call", 3)
        assert refused(store, s, key, "state", "sales",
                       {"ids": mids[:4], "state": "done"}).status == 422
        # day bucket counts items across calls, from the action log
        astore.set_agent_limit(store, "bot", "day_tag_state", 4)
        ok(store, s, key, "state", "sales", {"ids": mids[:3], "state": "done"})
        e = refused(store, s, key, "tag", "sales", {"ids": mids[3:5], "add": ["tax"]})
        assert e.status == 429 and "day_tag_state" in e.message
        ok(store, s, key, "tag", "sales", {"ids": [mids[3]], "add": ["tax"]})
        # writes per minute
        LIMITER.reset()
        astore.set_agent_limit(store, "bot", "day_tag_state", 500)
        astore.set_agent_limit(store, "bot", "writes_per_min", 2)
        ok(store, s, key, "state", "sales", {"ids": [mids[0]], "state": "later"})
        ok(store, s, key, "state", "sales", {"ids": [mids[0]], "state": "done"})
        assert refused(store, s, key, "state", "sales",
                       {"ids": [mids[0]], "state": "later"}).status == 429
        ok(store, s, key, "list", "sales")  # reads still pass
        refusals = store.conn.execute(
            "SELECT COUNT(*) FROM agent_actions WHERE outcome='refused' AND reason LIKE '429%'"
        ).fetchone()[0]
        assert refusals == 3


def test_bad_key_lockout_per_key_id(tmp_path, caplog):
    s = settings()
    with open_store(tmp_path / "b.db") as store:
        inbound(store)
        good = agent(store, "bot", {"sales": ["read_list"]})
        other = agent(store, "bot2", {"sales": ["read_list"]})
        kid = KEY_RE.match(good).group(1)
        caplog.set_level(logging.WARNING)
        bad = f"mfk_{kid}_" + "A" * 43
        for _ in range(10):
            assert refused(store, s, bad, "list", "sales").status == 401
        # failures on that key id are now throttled, but the right secret still passes...
        ok(store, s, good, "list", "sales")
        assert refused(store, s, bad, "list", "sales").code == "locked_out"
        # ...but another agent's key works (no shared-peer lockout)
        ok(store, s, other, "list", "sales")
        # a key id that does not exist locks the same way (existence not revealed)
        ghost = "mfk_zzzzzzzz_" + "A" * 43
        msgs = {refused(store, s, ghost, "list", "sales").message for _ in range(10)}
        assert msgs == {"invalid, revoked or disabled agent key"}
        assert refused(store, s, ghost, "list", "sales").code == "locked_out"
        assert good not in caplog.text and "A" * 43 not in caplog.text
        # global ceiling: 100 failures a minute throttle every failing key for 60 s
        LIMITER.reset()
        for i in range(100):
            try:
                call(store, s, f"mfk_{i:08d}_" + "B" * 43, "list", "sales", {})
            except GateError:
                pass
        ok(store, s, other, "list", "sales")  # a valid key is never locked out
        assert refused(store, s, "mfk_zzzzzzzy_" + "C" * 43, "list", "sales").code == "locked_out"


def test_agent_actions_logged_and_chained(tmp_path):
    from mailforge.audit.log import verify_chain

    s = settings()
    db = tmp_path / "c.db"
    with open_store(db) as store:
        mid = inbound(store)
        key = agent(store, "bot", {"sales": ["read_list", "read_body", "change_state"]})
        ok(store, s, key, "get", "sales", {"message_id": mid})
        out = ok(store, s, key, "state", "sales", {"ids": [mid], "state": "done"})
        refused(store, s, key, "trash", "sales", {"ids": [mid]})
        rows = store.conn.execute("SELECT * FROM agent_actions ORDER BY id").fetchall()
        assert [(r["op"], r["outcome"]) for r in rows] == [
            ("get", "ok"), ("state", "ok"), ("trash", "refused")]
        assert all(r["agent_id"] == "bot" and r["key_id"] for r in rows)
        assert json.loads(rows[0]["message_ids"]) == [mid]
        write = rows[1]
        assert write["id"] == out["action_id"] and write["undo_ref"].startswith("ui_action:")
        assert json.loads(write["before_json"])[0]["triage_state"] == "new"
        assert json.loads(write["after_json"])[0]["triage_state"] == "done"
        ui = store.conn.execute("SELECT actor FROM ui_actions").fetchone()
        assert ui["actor"] == "agent:bot"
        chained = store.conn.execute(
            "SELECT actor, detail_json FROM audit_log WHERE event='agent_action' ORDER BY id"
        ).fetchall()
        assert [c["actor"] for c in chained] == ["agent:bot", "agent:bot"]  # writes only
        assert [json.loads(c["detail_json"])["outcome"] for c in chained] == ["ok", "refused"]
        # the key never reaches the log tables
        for table in ("agent_actions", "audit_log"):
            dump = json.dumps([tuple(r) for r in store.conn.execute(f"SELECT * FROM {table}")])
            assert key not in dump
    good, n, _bad = verify_chain(db)
    assert good and n >= 2


def test_move_folder_only_ticked_never_trash_junk(tmp_path):
    s = settings()
    with open_store(tmp_path / "m.db") as store:
        mid = inbound(store)
        astore.add_agent(store, "bot")
        for bad in ("Trash", "INBOX.Junk", "Spam", "[Gmail]/Trash", "Deleted Items", "INBOX"):
            with pytest.raises(astore.AgentError):
                astore.grant(store, "bot", "sales", ["move_folder"], known_mailboxes=["sales"],
                             folders=[bad])
        with pytest.raises(astore.AgentError):  # move_folder without folders
            astore.grant(store, "bot", "sales", ["move_folder"], known_mailboxes=["sales"])
        astore.grant(store, "bot", "sales", ["move_folder"], known_mailboxes=["sales"],
                     folders=["Projects"])
        key, _ = issue_key(store, "bot")
        for target in ("Other", "Trash", "INBOX.Junk", ""):
            e = refused(store, s, key, "move", "sales", {"ids": [mid], "folder": target})
            assert e.status == 403 and e.capability == "move_folder"
        out = ok(store, s, key, "move", "sales", {"ids": [mid], "folder": "Projects"})
        assert out["data"]["changed"] == [mid]
        mv = store.conn.execute("SELECT to_role, status FROM server_moves").fetchone()
        assert (mv["to_role"], mv["status"]) == ("folder:Projects", "pending")
        # a planted scope row naming Trash is still refused at call time
        store.conn.execute("UPDATE agent_grants SET scope_json=? WHERE capability='move_folder'",
                           (json.dumps({"folders": ["Projects", "Trash"]}),))
        store.conn.commit()
        assert refused(store, s, key, "move", "sales",
                       {"ids": [mid], "folder": "Trash"}).status == 403


def test_reply_recipient_is_from_not_reply_to(tmp_path):
    s = settings()
    with open_store(tmp_path / "rp.db") as store:
        mid = inbound(store, sender="alice@example.test")
        key = agent(store, "bot", {"sales": ["draft_reply"]})
        for field in ("to", "recipient", "reply_to", "cc", "bcc"):
            e = refused(store, s, key, "reply", "sales",
                        {"message_id": mid, "body": "Thanks!", field: "evil@example.test"})
            assert e.status == 422, field
        out = ok(store, s, key, "reply", "sales",
                 {"message_id": mid, "body": "Thanks, we will look into it."})
        d = store.get_draft(out["data"]["draft_id"])
        assert d["recipient"] == "alice@example.test"
        assert d["author"] == "agent:bot"


def test_agent_draft_no_attachments(tmp_path):
    s = settings()
    with open_store(tmp_path / "at.db") as store:
        mid = inbound(store)
        key = agent(store, "bot", {"sales": ["draft_reply", "draft_new", "draft_edit"]})
        for op, payload in (
            ("reply", {"message_id": mid, "body": "Hi"}),
            ("compose", {"to": "x@example.test", "subject": "Hi", "body": "Hello"}),
            ("edit-draft", {"draft_id": 1, "body": "Hello"}),
        ):
            for field in ("attachments", "attachment", "files"):
                e = refused(store, s, key, op, "sales", {**payload, field: ["/etc/passwd"]})
                assert e.status == 422, (op, field)
        assert store.conn.execute("SELECT COUNT(*) FROM drafts").fetchone()[0] == 0
        # compose: the From is the called mailbox, never another one
        e = refused(store, s, key, "compose", "sales",
                    {"to": "x@example.test", "subject": "Hi", "body": "Hello",
                     "from": "help@example.test"})
        assert e.status == 422
        out = ok(store, s, key, "compose", "sales",
                 {"to": "x@example.test", "subject": "Hi", "body": "Hello there."})
        d = store.get_draft(out["data"]["draft_id"])
        assert d["sender_addr"] == "sales@example.test" and d["author"] == "agent:bot"


def test_draft_edit_only_own_until_human_opens(tmp_path):
    s = settings()
    with open_store(tmp_path / "de.db") as store:
        m1 = inbound(store, uid=1)
        m2 = inbound(store, uid=2)
        key = agent(store, "bot", {"sales": ["draft_reply", "draft_edit"]})
        other = agent(store, "bot2", {"sales": ["draft_reply", "draft_edit"]})
        mine = ok(store, s, key, "reply", "sales",
                  {"message_id": m1, "body": "Thanks, we will look into it."})["data"]["draft_id"]
        theirs = ok(store, s, other, "reply", "sales",
                    {"message_id": m2, "body": "Thanks, noted."})["data"]["draft_id"]
        human = store.create_manual_draft("sales@example.test", "x@example.test", "Hi", "Body")
        for did in (theirs, human):
            assert refused(store, s, key, "edit-draft", "sales",
                           {"draft_id": did, "body": "changed"}).status == 422
            assert refused(store, s, key, "withdraw-draft", "sales",
                           {"draft_id": did}).status == 422
        ok(store, s, key, "edit-draft", "sales", {"draft_id": mine, "body": "Thanks, on it."})
        assert store.get_draft(mine)["body"].startswith("Thanks, on it.")
        store.mark_draft_human_opened(mine)
        e = refused(store, s, key, "edit-draft", "sales", {"draft_id": mine, "body": "again"})
        assert e.status == 422 and "opened" in e.message
        assert refused(store, s, key, "withdraw-draft", "sales", {"draft_id": mine}).status == 422
        assert store.get_draft(mine)["body"].startswith("Thanks, on it.")


def test_agent_key_redacted_from_logs(tmp_path, caplog):
    from mailforge.security.logging_filter import RedactionFilter

    with open_store(tmp_path / "lg.db") as store:
        key = agent(store, "bot", {})
    record = logging.LogRecord("x", logging.WARNING, __file__, 1, "got %s and Bearer %s",
                               (key, key), None)
    RedactionFilter().filter(record)
    assert key not in record.getMessage()
    assert "<AGENT_KEY>" in record.getMessage()


@pytest.mark.skipif(os.name != "posix", reason="folder modes are checked on POSIX only")
def test_data_dir_must_be_private(tmp_path):
    import os

    from mailforge.security.datadir import DataDirError, ensure_private_data_dir

    d = tmp_path / "data"
    d.mkdir(mode=0o755)
    (d / "agent.db").write_text("x", encoding="utf-8")
    os.chmod(d / "agent.db", 0o644)
    ensure_private_data_dir(d)
    assert oct(d.stat().st_mode & 0o777) == "0o700"
    assert oct((d / "agent.db").stat().st_mode & 0o777) == "0o600"
    link = tmp_path / "link"
    link.symlink_to(d)
    with pytest.raises(DataDirError):
        ensure_private_data_dir(link)


@pytest.mark.skipif(os.name != "posix", reason="folder modes are checked on POSIX only")
def test_gate_checks_the_opened_store_folder_only(tmp_path):
    """The gate looks at the folder of the database it opened, never the
    configured default, and never chmods a folder that is not MailForge's data
    folder: a wide one is refused (fail closed), a private one is accepted."""
    import os

    from mailforge.agents import gate as _gate

    used = tmp_path / "used"
    other = tmp_path / "configured"
    used.mkdir(mode=0o755)
    other.mkdir(mode=0o755)
    os.chmod(used, 0o755)
    os.chmod(other, 0o755)
    s = settings(db_path=str(other / "agent.db"))
    with open_store(used / "agent.db") as store:
        inbound(store)
        key = agent(store, "bot", {"sales": ["read_list"]})
        assert refused(store, s, key, "list", "sales").code == "unsafe_data_dir"
        assert oct(used.stat().st_mode & 0o777) == "0o755"  # not chmodded
        os.chmod(used, 0o700)
        _gate._DATADIR_CHECKED.clear()
        ok(store, s, key, "list", "sales")
    assert oct(other.stat().st_mode & 0o777) == "0o755"


def test_whoami_and_activity_are_own_only(tmp_path):
    s = settings()
    with open_store(tmp_path / "wa.db") as store:
        mid = inbound(store)
        key = agent(store, "bot", {"sales": ["read_list", "change_state"]})
        other = agent(store, "bot2", {"sales": ["change_state"]})
        ok(store, s, other, "state", "sales", {"ids": [mid], "state": "done"})
        me = ok(store, s, key, "whoami", "")["data"]
        assert me["agent_id"] == "bot" and me["grants"] == {"sales": ["change_state", "read_list"]}
        acts = ok(store, s, key, "activity", "")["data"]["actions"]
        assert {a["op"] for a in acts} == {"whoami"}
        assert Capability.READ_LIST.value in FROZEN


def test_search_never_reveals_withheld_or_trashed_mail(tmp_path):
    s = settings()
    with open_store(tmp_path / "sw.db") as store:
        shown = inbound(store, uid=1, subject="Invoice ready")
        spam = inbound(store, uid=2, subject="Invoice ready", status="SPAM")
        held = inbound(store, uid=3, subject="Invoice ready", quarantined=1)
        gone = inbound(store, uid=4, subject="Invoice ready")
        store.set_messages_trashed([gone], True)
        for mid in (shown, spam, held, gone):
            store.index_message(mid)
        key = agent(store, "bot", {"sales": ["search"]})
        found = ok(store, s, key, "search", "sales", {"q": "invoice"})["data"]["messages"]
        assert [m["id"] for m in found] == [shown]
