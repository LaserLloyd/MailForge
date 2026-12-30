"""Fixes from the independent security review of the agents core (S3)."""

from __future__ import annotations

import os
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


# ---------------------------------------------------------------- M2
def _file_move(store, s, key, mid):
    out = ok(store, s, key, "file", "sales", {"ids": [mid], "role": "receipts"})
    mv = store.conn.execute("SELECT id FROM server_moves ORDER BY id DESC").fetchone()
    return out["action_id"], int(mv["id"])


def test_m2_undo_cancels_before_claim_and_late_finish_changes_nothing(tmp_path):
    s = settings()
    with open_store(tmp_path / "m2a.db") as store:
        mid = inbound(store)
        key = agent(store, "bot", {"sales": ["file"]})
        aid, move = _file_move(store, s, key, mid)
        ok(store, s, key, "undo", "", {"action_id": aid})
        assert store.claim_server_move(move) is False  # cancelled: the worker skips it
        store.record_server_move(move, ok=True, to_folder="Receipts", new_uid=9)
        row = store.get_message(mid)
        assert row["folder"] == "INBOX"
        st = store.conn.execute("SELECT status FROM server_moves WHERE id=?", (move,)).fetchone()
        assert st["status"] == "cancelled"


def test_m2_undo_refused_while_move_is_running(tmp_path):
    s = settings()
    with open_store(tmp_path / "m2b.db") as store:
        mid = inbound(store)
        key = agent(store, "bot", {"sales": ["file"]})
        aid, move = _file_move(store, s, key, mid)
        assert store.claim_server_move(move) is True
        e = refused(store, s, key, "undo", "", {"action_id": aid})
        assert e.status == 409
        store.record_server_move(move, ok=True, to_folder="Receipts", new_uid=9)
        assert store.get_message(mid)["folder"] == "Receipts"
        assert store.conn.execute("SELECT undone_at FROM agent_actions WHERE id=?",
                                  (aid,)).fetchone()["undone_at"] is None


def test_m2_failed_move_back_is_recorded_as_error(tmp_path):
    s = settings()
    with open_store(tmp_path / "m2c.db") as store:
        mid = inbound(store)
        key = agent(store, "bot", {"sales": ["file"]})
        aid, move = _file_move(store, s, key, mid)
        assert store.claim_server_move(move)
        store.record_server_move(move, ok=True, to_folder="Receipts", new_uid=9)
        ok(store, s, key, "undo", "", {"action_id": aid})
        back = int(store.conn.execute("SELECT id FROM server_moves ORDER BY id DESC"
                                      ).fetchone()["id"])
        assert back != move
        for _ in range(5):
            assert store.claim_server_move(back)
            store.record_server_move(back, ok=False, error="IMAPError: down")
        st = store.conn.execute("SELECT status FROM server_moves WHERE id=?", (back,)).fetchone()
        assert st["status"] == "failed"
        last = store.conn.execute("SELECT * FROM agent_actions WHERE op='undo' "
                                  "ORDER BY id DESC").fetchone()
        assert last["outcome"] == "error" and "move back" in last["reason"]
        assert json.loads(last["after_json"])["undo_of"] == aid


# ---------------------------------------------------------------- M3 / L5
def test_m3_agent_spam_flag_leaves_drafts_and_flags_alone(tmp_path):
    s = settings()
    with open_store(tmp_path / "m3.db") as store:
        mid = inbound(store)
        key = agent(store, "bot", {"sales": ["mark_spam", "draft_reply"]})
        made = ok(store, s, key, "reply", "sales", {"message_id": mid, "body": "Thanks, noted."})
        did = made["data"]["draft_id"]
        before = store.get_draft(did)
        assert before["state"] in ("PENDING", "BLOCKED", "DEFERRED_NO_LLM")
        ok(store, s, key, "flag", "sales", {"id": mid, "label": "POTENTIAL_SPAM"})
        after = store.get_draft(did)
        assert after["state"] == before["state"]
        assert after["guardrail_flags"] == before["guardrail_flags"]
        # a human mark still rejects the open draft
        m2 = inbound(store, uid=2)
        d2 = ok(store, s, key, "reply", "sales", {"message_id": m2, "body": "Thanks."})
        store.record_screening_feedback(m2, "POTENTIAL_SPAM", actor="user")
        assert store.get_draft(d2["data"]["draft_id"])["state"] == "REJECTED"


def test_l5_agent_flag_is_agent_sourced(tmp_path):
    s = settings()
    with open_store(tmp_path / "l5.db") as store:
        mid = inbound(store)
        key = agent(store, "bot", {"sales": ["mark_spam"]})
        ok(store, s, key, "flag", "sales", {"id": mid, "label": "POTENTIAL_SPAM"})
        row = store.get_message(mid)
        assert row["screening_source"] == "AGENT"
        assert "agent" in row["screening_reason"] and "human" not in row["screening_reason"]
        # not a human decision: another agent may still flag it, a rescreen never rewrites it
        from mailforge.rescreen import REWRITABLE_SOURCES
        assert "AGENT" not in REWRITABLE_SOURCES
        # and the owner's own mark afterwards is USER again
        store.record_screening_feedback(mid, "POTENTIAL_SPAM", actor="user")
        assert store.get_message(mid)["screening_source"] == "USER"


# ---------------------------------------------------------------- M4
def test_m4_rule_tag_replaces_agent_tag_at_higher_confidence(tmp_path):
    from mailforge.triage.taxes import tax_year

    s = settings()
    with open_store(tmp_path / "m4.db") as store:
        mid = inbound(store, received="2026-03-02T00:00:00+00:00")
        key = agent(store, "bot", {"sales": ["tag"]})
        ok(store, s, key, "tag", "sales", {"ids": [mid], "add": ["receipt"], "confidence": 0.79})
        store.write_auto_tags(mid, [("receipt", 0.7, "rule")], source="rule")
        t = {x["tag"]: x for x in store.tags_for([mid])[mid]}
        assert t["receipt"]["source"] == "rule"
        assert [r.id for r in tax_year(store, 2026).rows] == [mid]


# ---------------------------------------------------------------- L1
@pytest.mark.parametrize("name", [
    "Gelöschte Elemente", "Junk-E-Mail", "Elementos eliminados", "Courrier indésirable",
    "Lixeira", "Kosz", "Papierkorb", "Spam", "Indésirables", "INBOX.Gelöschte Objekte",
    "Elementos borrados", "Posta eliminata", "Verwijderde items", "Sent", "Drafts",
])
def test_l1_localized_special_names_are_not_move_targets(name):
    from mailforge.agents.store import folder_allowed
    assert not folder_allowed(name)


def test_l1_special_use_flags_refuse_grant_and_move(tmp_path):
    from _fake_imap import FakeServer

    from mailforge.agents import store as astore
    from mailforge.config import IMAPAccount
    from mailforge.mail import folders as F

    srv = FakeServer(folders=("INBOX", "Projects", "Cestino2", "Ordner-X"))
    srv.special["Cestino2"] = ("\\Trash",)
    srv.special["Ordner-X"] = ("\\Junk",)
    acct = IMAPAccount(name="sales", host="imap.example", username="u", auth_method="password")
    blocked = F.special_use_names(acct, opener=lambda _a: srv.mailbox())
    assert blocked == {"Cestino2", "Ordner-X"}
    with open_store(tmp_path / "l1.db") as store:
        astore.add_agent(store, "bot")
        with pytest.raises(astore.AgentError):
            astore.grant(store, "bot", "sales", ["move_folder"], known_mailboxes=["sales"],
                         folders=["Cestino2"], special_use=blocked)
        astore.grant(store, "bot", "sales", ["move_folder"], known_mailboxes=["sales"],
                     folders=["Projects"], special_use=blocked)
    # at move time too (a folder flagged after the grant, or a grant made offline)
    mb = srv.mailbox()
    assert F.role_folder(mb, "folder:Projects", None) == "Projects"
    with pytest.raises(F.MoveRefused):
        F.role_folder(mb, "folder:Cestino2", None)
    with pytest.raises(F.MoveRefused):
        F.role_folder(mb, "folder:Gelöschte Elemente", None)
    assert F.role_folder(mb, "folder:INBOX", None) == "INBOX"


# ---------------------------------------------------------------- L2
def test_l2_removing_a_mailbox_deletes_its_grants(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from mailforge import accounts as accounts_mod
    from mailforge import cli
    from mailforge.agents import store as astore
    from mailforge.config import IMAPAccount, Settings

    db = tmp_path / "l2.db"
    acct = IMAPAccount(name="sales", username="u@example.test", host="imap.example", site_id="main")
    s = Settings(imap_accounts=[acct])
    monkeypatch.setattr("mailforge.config.load_settings", lambda: s)
    monkeypatch.setattr(Settings, "resolved_db_path", lambda self: db)
    monkeypatch.setattr(accounts_mod, "remove_account",
                        lambda settings, name, **k: settings.imap_accounts.pop())
    with open_store(db) as store:
        agent(store, "bot", {"sales": ["read_list", "tag"], "support": ["read_list"]})
    r = CliRunner().invoke(cli.app, ["account-remove", "sales", "--yes"])
    assert r.exit_code == 0, r.output
    with open_store(db) as store:
        rows = store.conn.execute("SELECT mailbox FROM agent_grants").fetchall()
        assert [x["mailbox"] for x in rows] == ["support"]
        astore.grant(store, "bot", "sales", ["read_list"], known_mailboxes=["sales"])  # re-added: fresh


# ---------------------------------------------------------------- L3
@pytest.mark.skipif(os.name != "posix", reason="folder modes are checked on POSIX only")
def test_l3_db_folder_outside_data_dir_is_checked_never_chmodded(tmp_path):
    import os
    import stat

    from mailforge.security.datadir import DataDirError, ensure_db_folder_private

    wide = tmp_path / "wide"
    wide.mkdir()
    os.chmod(wide, 0o755)
    inner = wide / "keep.txt"
    inner.write_text("x", encoding="utf-8")
    os.chmod(inner, 0o644)
    with pytest.raises(DataDirError):
        ensure_db_folder_private(wide)
    assert stat.S_IMODE(os.stat(wide).st_mode) == 0o755
    assert stat.S_IMODE(os.stat(inner).st_mode) == 0o644
    private = tmp_path / "private"
    private.mkdir()
    os.chmod(private, 0o700)
    assert ensure_db_folder_private(private) == private


@pytest.mark.skipif(os.name != "posix", reason="folder modes are checked on POSIX only")
def test_l3_gate_and_cli_do_not_chmod_a_foreign_folder(tmp_path, monkeypatch):
    import os
    import stat

    from mailforge.agents import gate
    from mailforge.agents.gate import GateError

    home = tmp_path / "homedir"
    home.mkdir()
    os.chmod(home, 0o755)
    s = settings()
    with open_store(home / "agent.db") as store:
        gate._DATADIR_CHECKED.clear()
        key = agent(store, "bot", {"sales": ["read_list"]})
        e = refused(store, s, key, "list", "sales", {})
        assert isinstance(e, GateError) and e.code == "unsafe_data_dir"
    assert stat.S_IMODE(os.stat(home).st_mode) == 0o755


# ---------------------------------------------------------------- L4
def _revise_setup(store, monkeypatch, *, on_model=None):
    import asyncio
    import types

    from test_draft_guard_fixes import BODY, _inbound, _settings, _UpBridge

    from mailforge.agent import revisions
    from mailforge.agent.revisions import revise_draft

    mid = _inbound(store)
    did = store.create_draft(mid, "t1", "customer@example.test", "Re: Question", BODY, "PENDING",
                             {"agent_written": True, "author": "bot"})

    async def revise_reply(*_a, **_k):
        if on_model:
            on_model(did)
        return types.SimpleNamespace(body=BODY + "\n\nP.S. shorter.", subject="Re: Question")

    async def retrieve(*_a, **_k):
        return []

    monkeypatch.setattr(revisions.worker, "revise_reply", revise_reply)
    import mailforge.rag.retriever as retr
    monkeypatch.setattr(retr, "retrieve", retrieve)

    def run(**kw):
        return asyncio.run(revise_draft(store, _settings(), _UpBridge(), did, "shorter",
                                        site_id="main", **kw))
    return did, run


def test_l4_agent_revision_is_marked(tmp_path, monkeypatch):
    with open_store(tmp_path / "l4a.db") as store:
        did, run = _revise_setup(store, monkeypatch)
        run(revised_by="bot")
        flags = json.loads(store.get_draft(did)["guardrail_flags"])
        assert flags["revised_by"] == "bot" and flags["author"] == "bot"


def test_l4_opened_while_model_thinks_discards_agent_revision(tmp_path, monkeypatch):
    with open_store(tmp_path / "l4b.db") as store:
        did, run = _revise_setup(store, monkeypatch, on_model=store.mark_draft_human_opened)
        with pytest.raises(ValueError, match="changed"):
            run(revised_by="bot")
        assert "P.S." not in store.get_draft(did)["body"]


# ---------------------------------------------------------------- L6
def test_l6_revoked_grant_means_no_undo_but_owner_undo_works(tmp_path):
    from mailforge.agents import store as astore
    from mailforge.agents.owner import owner_undo

    s = settings()
    with open_store(tmp_path / "l6.db") as store:
        mid = inbound(store)
        key = agent(store, "bot", {"sales": ["archive", "read_list"]})
        out = ok(store, s, key, "archive", "sales", {"ids": [mid]})
        astore.revoke_grant(store, "bot", "sales", ["archive"])
        e = refused(store, s, key, "undo", "", {"action_id": out["action_id"]})
        assert e.status == 403
        assert store.get_message(mid)["archived"] == 1
        owner_undo(store, s, out["action_id"])
        assert store.get_message(mid)["archived"] == 0


# ---------------------------------------------------------------- L7
def test_l7_notspam_reports_each_id_truthfully(tmp_path, monkeypatch):
    from mailforge.agents import undo as undo_mod

    s = settings()
    with open_store(tmp_path / "l7.db") as store:
        m1 = inbound(store, uid=1)
        m2 = inbound(store, uid=2)
        key = agent(store, "bot", {"sales": ["mark_spam"]})
        ok(store, s, key, "flag", "sales", {"id": m1, "label": "POTENTIAL_SPAM"})
        ok(store, s, key, "flag", "sales", {"id": m2, "label": "POTENTIAL_SPAM"})
        real = undo_mod.undo_action
        calls = []

        def flaky(st, se, action_id, **k):
            calls.append(action_id)
            if len(calls) == 2:
                raise undo_mod.UndoFailed("simulated")
            return real(st, se, action_id, **k)

        monkeypatch.setattr(undo_mod, "undo_action", flaky)
        out = ok(store, s, key, "notspam", "sales", {"ids": [m1, m2]})
        assert out["data"]["changed"] == [m1]
        assert [r["id"] for r in out["data"]["refused"]] == [m2]
        assert store.get_message(m1)["screening_status"] == "UNSCREENED"
        assert store.get_message(m2)["screening_status"] == "POTENTIAL_SPAM"
        last = store.conn.execute("SELECT outcome, message_ids FROM agent_actions "
                                  "WHERE op='notspam'").fetchone()
        assert last["outcome"] == "ok" and json.loads(last["message_ids"]) == [m1]


# ---------------------------------------------------------------- L8
def test_l8_key_file_temp_is_removed_when_the_write_fails(tmp_path, monkeypatch):

    from mailforge.agents import cli as acli

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(acli.os, "replace", boom)
    with pytest.raises(OSError):
        acli._write_key_file(tmp_path / "bot.key", "mf_secret_value", False)
    assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------- re-review
def _ui_file_move(store, mid):
    ui_id = store.record_action("file", [mid], store.snapshot([mid]))
    store.set_messages_archived([mid], True)
    move = store.queue_server_move(mid, "receipts", delay_s=0, action_id=ui_id)
    return ui_id, move


def test_r1_undo_holds_the_write_lock_so_a_worker_cannot_claim_in_the_gap(tmp_path):
    import sqlite3

    from mailforge.db.triage_store import TriageStoreMixin

    with open_store(tmp_path / "r1.db") as store:
        mid = inbound(store)
        ui_id, move = _ui_file_move(store, mid)
        blocked = []

        def hook():
            other = sqlite3.connect(tmp_path / "r1.db", timeout=0.2)
            try:
                other.execute("UPDATE server_moves SET claimed_at='2999-01-01' WHERE id=?",
                              (move,))
                other.commit()
                blocked.append(False)
            except sqlite3.OperationalError:
                blocked.append(True)
            finally:
                other.close()

        TriageStoreMixin._undo_gap_hook = staticmethod(hook)
        try:
            store.undo_action(ui_id)
        finally:
            TriageStoreMixin._undo_gap_hook = None
        assert blocked == [True]
        st = store.conn.execute("SELECT status FROM server_moves WHERE id=?", (move,)).fetchone()
        assert st["status"] == "cancelled"


def test_r1_move_finished_before_undo_is_still_moved_back(tmp_path):
    s = settings()
    with open_store(tmp_path / "r1b.db") as store:
        mid = inbound(store)
        key = agent(store, "bot", {"sales": ["file"]})
        aid, move = _file_move(store, s, key, mid)
        real = store.undo_action

        def finishing(ui_id):
            # the worker finishes the move after the undo read its finished moves
            store.claim_server_move(move)
            store.record_server_move(move, ok=True, to_folder="Receipts", new_uid=9)
            return real(ui_id)

        store.undo_action = finishing
        ok(store, s, key, "undo", "", {"action_id": aid})
        back = store.conn.execute("SELECT to_role, status FROM server_moves ORDER BY id DESC"
                                  ).fetchone()
        assert (back["to_role"], back["status"]) == ("restore:INBOX", "pending")


def test_r2_owner_undo_during_a_running_move_raises(tmp_path):
    from mailforge.db.triage_store import MoveInProgress
    from mailforge.triage import actions as A

    with open_store(tmp_path / "r2.db") as store:
        mid = inbound(store)
        ui_id, move = _ui_file_move(store, mid)
        assert store.claim_server_move(move)
        with pytest.raises(MoveInProgress):
            A.undo(store, ui_id)
        assert store.get_message(mid)["archived"] == 1


def test_r3_move_back_to_the_original_folder_is_allowed_even_if_named_junk():
    from _fake_imap import FakeServer

    from mailforge.mail import folders as F

    srv = FakeServer(folders=("INBOX", "Junk", "Projects"))
    srv.special["Junk"] = ("\\Junk",)
    mb = srv.mailbox()
    assert F.role_folder(mb, "restore:Junk", None) == "Junk"
    with pytest.raises(F.MoveRefused):
        F.role_folder(mb, "folder:Junk", None)


def test_r4_add_account_starts_without_stale_grants(tmp_path, monkeypatch):
    from mailforge import accounts as accounts_mod
    from mailforge import secrets as secrets_mod
    from mailforge.config import Settings

    db = tmp_path / "r4.db"
    with open_store(db) as store:
        agent(store, "bot", {"sales": ["read_list", "tag"]})
    monkeypatch.setattr(Settings, "resolved_db_path", lambda self: db)
    monkeypatch.setattr(Settings, "save_added_account", lambda self, a, r=None: tmp_path / "c.toml")
    monkeypatch.setattr(secrets_mod, "get_secret", lambda *a: None)
    monkeypatch.setattr(secrets_mod, "set_imap_secret", lambda *a: None)
    monkeypatch.setattr(secrets_mod, "set_smtp_secret", lambda *a: None)
    s = Settings()
    accounts_mod.add_account(s, name="sales", username="u@example.test", site_id="main",
                             imap_host="imap.example.test", imap_secret="pw")
    with open_store(db) as store:
        assert store.conn.execute("SELECT COUNT(*) FROM agent_grants").fetchone()[0] == 0


def test_r5_bridge_revise_without_author_is_still_marked(tmp_path, monkeypatch):
    import asyncio

    from test_draft_guard_fixes import BODY, _inbound, _settings

    from mailforge import bridge_cli as bc

    seen = {}

    async def fake(*_a, **k):
        seen.update(k)
        return {"ok": True}

    monkeypatch.setattr(bc, "revise_draft", fake)
    with open_store(tmp_path / "r5.db") as store:
        mid = _inbound(store)
        did = store.create_draft(mid, "t1", "customer@example.test", "Re: Q", BODY, "PENDING", {})
        asyncio.run(bc._async_action("revise", "main", {"draft_id": did, "feedback": "x"},
                                     store, _settings()))
    assert seen["revised_by"] == "bridge"
