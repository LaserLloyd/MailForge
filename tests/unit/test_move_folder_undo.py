"""move_folder end to end against a fake IMAP server: a delayed move, Undo inside the grace
period (the server is never touched), Undo after it ran (UID MOVE back, Message-ID checked),
a folder that does not exist, held mail, and the folder list the owner chooses from."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from _agentkit import _registry_and_limits  # noqa: F401  (autouse fixture)
from _agentkit import agent, inbound, ok, refused, settings
from _fake_imap import FakeServer, raw_mail

from mailforge.agents import store as astore
from mailforge.agents.gate import call
from mailforge.db.store import open_store
from mailforge.mail import folders as F
from mailforge.triage.actions import MOVE_DELAY_S

MSGID = "<msales100@example.test>"
FOLDERS = ("INBOX", "Projects", "Clients", "Trash", "Junk", "Sent")


def _opener(server):
    return lambda _account: server.mailbox()


def _later(seconds=MOVE_DELAY_S + 5):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


def _world(tmp_path, folders=FOLDERS):
    s = settings()
    store = open_store(tmp_path / "m.db")
    srv = FakeServer(folders=folders)
    uid = srv.add("INBOX", raw_mail(subject="Subject 100", sender="customer@example.test",
                                    body="Hello there", msgid=MSGID))
    mid = inbound(store, uid=uid)
    key = agent(store, "bot", {"sales": ["read_list", "move_folder"]})
    return s, store, srv, mid, key


def _boxes(srv):
    return {k: len(v) for k, v in srv.boxes.items() if v}


def test_move_folder_undo(tmp_path):
    s, store, srv, mid, key = _world(tmp_path)
    with store:
        out = ok(store, s, key, "move", "sales", {"ids": [mid], "folder": "Projects"})
        assert out["data"]["changed"] == [mid] and out["data"]["folder"] == "Projects"
        # 1. the move is only recorded: nothing runs inside the grace period
        assert F.process_moves(store, s, opener=_opener(srv)) == {"done": 0, "failed": 0}
        assert _boxes(srv) == {"INBOX": 1}
        # 2. Undo inside it cancels the move without touching the server
        ok(store, s, key, "undo", "", {"action_id": out["action_id"]})
        assert F.process_moves(store, s, opener=_opener(srv), now_iso=_later()) == {"done": 0, "failed": 0}
        assert _boxes(srv) == {"INBOX": 1}
        assert store.get_message(mid)["archived"] == 0
        assert "MOVE" not in srv.commands() and "COPY" not in srv.commands()
        # 3. a move left alone runs after the grace period
        again = ok(store, s, key, "move", "sales", {"ids": [mid], "folder": "Projects"})
        assert F.process_moves(store, s, opener=_opener(srv), now_iso=_later()) == {"done": 1, "failed": 0}
        assert _boxes(srv) == {"Projects": 1}
        same = call(store, s, key, "move", "sales", {"ids": [mid], "folder": "Projects"})
        assert same["data"]["changed"] == [] and "already in Projects" in same["data"]["refused"][0]["reason"]
        row = store.get_message(mid)
        assert row["folder"] == "Projects" and row["archived"] == 1
        # 4. Undo after it ran moves the message back (looked up by Message-ID, UID MOVE)
        ok(store, s, key, "undo", "", {"action_id": again["action_id"]})
        assert F.process_moves(store, s, opener=_opener(srv), now_iso=_later(1)) == {"done": 1, "failed": 0}
        assert _boxes(srv) == {"INBOX": 1}
        back = store.get_message(mid)
        assert back["folder"] == "INBOX" and back["archived"] == 0
        assert "EXPUNGE" not in srv.commands()
        kinds = [r["op"] for r in store.conn.execute("SELECT op FROM agent_actions ORDER BY id")]
        assert kinds.count("move") == 3 and kinds.count("undo") == 2  # every step is audited


def test_move_is_refused_where_the_owner_did_not_allow_it(tmp_path):
    s, store, srv, mid, key = _world(tmp_path)
    with store:
        for folder in ("Clients", "Trash", "Junk", "Sent", "INBOX", "[Gmail]/Trash", "Papierkorb"):
            assert refused(store, s, key, "move", "sales", {"ids": [mid], "folder": folder}).status == 403
        assert store.conn.execute("SELECT COUNT(*) FROM server_moves").fetchone()[0] == 0
        # no grant at all: 403 naming the capability
        bare = agent(store, "other", {"sales": ["read_list"]})
        e = refused(store, s, bare, "move", "sales", {"ids": [mid], "folder": "Projects"})
        assert e.status == 403 and e.capability == "move_folder"


def test_a_folder_that_does_not_exist_never_moves_mail(tmp_path):
    s, store, srv, mid, key = _world(tmp_path, folders=("INBOX", "Trash"))
    with store:
        ok(store, s, key, "move", "sales", {"ids": [mid], "folder": "Projects"})
        out = F.process_moves(store, s, opener=_opener(srv), now_iso=_later())
        assert out == {"done": 0, "failed": 1}
        assert _boxes(srv) == {"INBOX": 1}
        assert "does not exist" in store.conn.execute("SELECT error FROM server_moves").fetchone()[0]


def test_a_cached_folder_list_refuses_a_missing_folder_up_front(tmp_path):
    s, store, srv, mid, key = _world(tmp_path, folders=("INBOX", "Clients", "Trash"))
    with store:
        acct = s.imap_accounts[0]
        F.forget_folder_list(acct)
        F.move_targets(acct, opener=_opener(srv), refresh=True)
        try:
            e = refused(store, s, key, "move", "sales", {"ids": [mid], "folder": "Projects"})
            assert e.status == 422 and "does not exist" in str(e)
            assert store.conn.execute("SELECT COUNT(*) FROM server_moves").fetchone()[0] == 0
        finally:
            F.forget_folder_list(acct)


@pytest.mark.parametrize("status,quarantined", [("POTENTIAL_SPAM", 0), ("POTENTIAL_ISSUE", 1)])
def test_held_mail_is_never_moved(tmp_path, status, quarantined):
    s, store, srv, mid, key = _world(tmp_path)
    with store:
        store.conn.execute("UPDATE messages SET screening_status=?, quarantined=? WHERE id=?",
                           (status, quarantined, mid))
        store.conn.commit()
        out = call(store, s, key, "move", "sales", {"ids": [mid], "folder": "Projects"})
        assert out["data"]["changed"] == [] and out["data"]["refused"][0]["id"] == mid
        assert store.conn.execute("SELECT COUNT(*) FROM server_moves").fetchone()[0] == 0


def test_whoami_lists_the_folders_the_agent_may_use(tmp_path):
    s, store, srv, mid, key = _world(tmp_path)
    with store:
        me = ok(store, s, key, "whoami", "", {})["data"]
        assert me["move_folders"] == {"sales": ["Projects"]}


def test_folder_list_hides_trash_junk_sent_and_is_cached(tmp_path):
    s = settings()
    acct = s.imap_accounts[0]
    srv = FakeServer(folders=("INBOX", "Projects", "Archive", "Trash", "Junk", "Sent", "Papierkorb", "Mine"))
    srv.special["Mine"] = ("\\Trash",)
    clock = {"t": 1000.0}
    F.forget_folder_list(acct)
    try:
        names = F.move_targets(acct, opener=_opener(srv), clock=lambda: clock["t"])
        assert names == ["Archive", "Projects"]
        n = len(srv.calls)
        F.move_targets(acct, opener=_opener(srv), clock=lambda: clock["t"] + 10)
        assert len(srv.calls) == n  # served from the cache
        srv.boxes["Clients"] = {}
        assert "Clients" not in F.move_targets(acct, opener=_opener(srv), clock=lambda: clock["t"] + 20)
        assert "Clients" in F.move_targets(acct, opener=_opener(srv), refresh=True)
        # the server is down: the last list still answers; a never-read mailbox raises
        def down(_a):
            raise OSError("down")
        assert "Clients" in F.move_targets(acct, opener=down, refresh=True)
        F.forget_folder_list(acct)
        with pytest.raises(OSError):
            F.move_targets(acct, opener=down)
    finally:
        F.forget_folder_list(acct)


def test_owner_folder_ticks_switch_the_capability_on_and_off(tmp_path):
    with open_store(tmp_path / "t.db") as store:
        astore.add_agent(store, "bot")
        known = ["sales"]
        kw = dict(known_mailboxes=known, available=["Projects", "Clients"])
        assert astore.set_folder_tick(store, "bot", "sales", "Projects", True, **kw) == ["Projects"]
        assert astore.has_grant(store, "bot", "sales", astore.Capability.MOVE_FOLDER)
        assert astore.set_folder_tick(store, "bot", "sales", "Clients", True, **kw) == ["Clients", "Projects"]
        with pytest.raises(astore.AgentError):
            astore.set_folder_tick(store, "bot", "sales", "Nope", True, **kw)
        with pytest.raises(astore.AgentError):
            astore.set_folder_tick(store, "bot", "sales", "Trash", True, known_mailboxes=known)
        with pytest.raises(astore.AgentError):
            astore.set_folder_tick(store, "bot", "elsewhere", "Projects", True, **kw)
        assert astore.set_folder_tick(store, "bot", "sales", "Projects", False, **kw) == ["Clients"]
        assert astore.set_folder_tick(store, "bot", "sales", "Clients", False, **kw) == []
        assert not astore.has_grant(store, "bot", "sales", astore.Capability.MOVE_FOLDER)


def _insert_row(store, mid, folder, uid, msgid):
    row = store.get_message(mid)
    return store.insert_message(
        account_id=row["account_id"], folder=folder, uid=uid, message_id=msgid,
        thread_id="tclash", from_addr="x@example.test", from_name="X", to_addrs="me@example.test",
        cc_addrs="", subject="clash", received_at="2026-11-02T00:00:00+00:00", raw_html=b"",
        sanitized_text="clash", has_attachments=0, link_count=0, quarantined=0)


@pytest.mark.parametrize("same_message", [False, True])
def test_a_uid_clash_in_the_destination_never_leaves_the_move_claimed(tmp_path, same_message):
    s, store, srv, mid, key = _world(tmp_path)
    with store:
        # the server will give the moved mail UID 100 in Projects; a row already holds it
        other = _insert_row(store, mid, "Projects", 100, MSGID if same_message else "<old@example.test>")
        ok(store, s, key, "move", "sales", {"ids": [mid], "folder": "Projects"})
        out = F.process_moves(store, s, opener=_opener(srv), now_iso=_later())
        assert out == {"done": 1, "failed": 0}
        mv = store.conn.execute("SELECT status, claimed_at, new_uid FROM server_moves").fetchone()
        assert mv["status"] == "done" and mv["claimed_at"] is None and mv["new_uid"] == 100
        moved = store.get_message(mid)
        assert moved["folder"] == "Projects" and moved["uid"] == 100 and moved["purged_at"] is None
        # one row per (folder, uid); the other row was not lost unless it was the same mail
        n = store.conn.execute("SELECT COUNT(*) FROM messages WHERE folder='Projects' AND uid=100").fetchone()[0]
        assert n == 1
        if not same_message:
            assert store.get_message(other) is not None


def test_an_unexpected_error_releases_the_claim_and_is_visible(tmp_path):
    s, store, srv, mid, key = _world(tmp_path)
    with store:
        out = ok(store, s, key, "move", "sales", {"ids": [mid], "folder": "Projects"})
        def boom(_a):
            raise ValueError("odd failure")
        res = F.process_moves(store, s, opener=boom, now_iso=_later())
        assert res["failed"] == 1
        mv = store.conn.execute("SELECT claimed_at, error, attempts FROM server_moves").fetchone()
        assert mv["claimed_at"] is None and "odd failure" in mv["error"] and mv["attempts"] == 1
        assert _boxes(srv) == {"INBOX": 1}


def test_a_move_that_runs_out_of_tries_is_shown_to_the_owner(tmp_path):
    s, store, srv, mid, key = _world(tmp_path, folders=("INBOX", "Trash"))  # no Projects
    with store:
        ok(store, s, key, "move", "sales", {"ids": [mid], "folder": "Projects"})
        for _ in range(6):
            F.process_moves(store, s, opener=_opener(srv), now_iso=_later())
        assert store.conn.execute("SELECT status FROM server_moves").fetchone()[0] == "failed"
        errs = store.conn.execute(
            "SELECT reason FROM agent_actions WHERE outcome='error' AND agent_id='bot'").fetchall()
        assert errs and "Projects" in errs[0][0]
        # the mail is not left looking filed: it is back where it is
        assert store.get_message(mid)["folder"] == "INBOX"


def test_a_move_of_another_mailboxs_mail_is_not_found(tmp_path):
    s, store, srv, mid, key = _world(tmp_path)
    with store:
        other = inbound(store, "support", uid=5)
        e = refused(store, s, key, "move", "sales", {"ids": [other], "folder": "Projects"})
        assert e.status == 404
        assert store.conn.execute("SELECT COUNT(*) FROM server_moves").fetchone()[0] == 0
