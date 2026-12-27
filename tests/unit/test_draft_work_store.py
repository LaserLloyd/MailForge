"""Drafts: working copies, autosave, the owner's compare-and-write, the Drafts list,
address completion, purge, forwarded files, and what machine paths may see."""

from __future__ import annotations

import json
import smtplib
import sqlite3
import threading
import time

import pytest

from _agentkit import USERS, _registry_and_limits, agent, inbound, ok, refused, settings  # noqa: F401
from mailforge import bridge_cli as bc
from mailforge.agents.ops import Ctx, _drafts, draft_in_mailbox
from mailforge.api.routes import _draft_mailbox
from mailforge.db.draft_work_store import DraftConflict
from mailforge.db.store import open_store
from mailforge.mail import smtp_sender
from mailforge.mail.draft_files import DraftFileError
from mailforge.ui.pages import detail

ME = USERS["sales"][1]
TYPED = "UNSAVEDTEXT-7f3a"


@pytest.fixture
def store(tmp_path):
    with open_store(tmp_path / "s.db") as s:
        yield s


@pytest.fixture(autouse=True)
def _no_smtp(monkeypatch):
    """Nothing in this file may open a connection or send."""
    def boom(*a, **k):
        raise AssertionError("an SMTP connection was opened")

    monkeypatch.setattr(smtplib, "SMTP", boom)
    monkeypatch.setattr(smtplib, "SMTP_SSL", boom)
    monkeypatch.setattr(smtp_sender, "send_email", boom)


def _save(store, did, rev, **over):
    text = {"from_addr": ME, "recipient": "amy@example.com", "cc": "", "bcc": "",
            "subject": "Hi", "body": "Saved by hand", **over}
    return store.save_draft_by_hand(did, expect_rev=rev, **text)


def _auto(store, did, rev, **over):
    text = {"from_addr": ME, "recipient": "amy@example.com", "cc": "", "bcc": "",
            "subject": "Hi", "body": TYPED, **over}
    return store.autosave_draft(did, expect_rev=rev, **text)


def _reply(store, *, uid=1, state="PENDING", body="Prepared", **kw) -> tuple[int, int]:
    mid = inbound(store, uid=uid, **kw)
    return mid, store.create_draft(mid, f"t{uid}", "customer@example.test", "Re: Q", body, state)


def test_an_old_database_gets_the_columns_and_keeps_its_drafts(tmp_path):
    path = tmp_path / "old.db"
    with open_store(path) as s:
        did = s.create_manual_draft(ME, "amy@example.com", "Old", "old text")
    raw = sqlite3.connect(path)
    raw.execute("DROP TABLE draft_working_copies")
    for table, names in (("drafts", ("cc", "bcc", "compose_kind", "edit_rev", "autosave_only")),
                         ("sent_messages", ("cc_addrs", "bcc_addrs"))):
        for name in names:
            raw.execute(f"ALTER TABLE {table} DROP COLUMN {name}")
    raw.commit()
    raw.close()
    with open_store(path) as s:
        row = s.draft_for_editor(did)
        assert (row["body"], row["kind"], row["compose_kind"], row["edit_rev"], row["cc"]) == (
            "old text", "new", None, 0, "")
        assert [d["id"] for d in s.list_open_drafts()] == [did]
        assert _auto(s, did, 0) == 1
        s.begin_send_record(ME, "a@example.com", "s", "b", cc="c@example.com", bcc="d@example.com")
        assert s.list_sent_messages()[0]["bcc_addrs"] == "d@example.com"


def test_autosave_writes_only_the_working_copy(store):
    did = store.create_manual_draft(ME, "amy@example.com", "Hi", "first")
    before = dict(store.get_draft(did))
    assert _auto(store, did, 0, cc="c@example.com") == 1
    after = dict(store.get_draft(did))
    assert after.pop("edit_rev") == 1 and before.pop("edit_rev") == 0
    assert after == before
    assert store.working_copy(did)["body"] == TYPED
    got = store.draft_for_editor(did)
    assert (got["body"], got["cc"], got["unsaved"], got["edit_rev"]) == (TYPED, "c@example.com", True, 1)


def test_a_stale_window_and_a_closed_draft_write_nothing(store):
    did = store.create_manual_draft(ME, "amy@example.com", "Hi", "first")
    _auto(store, did, 0)
    for write in (_auto, _save):
        with pytest.raises(DraftConflict) as e:
            write(store, did, 0, body="other window")
        assert e.value.reason == "changed"
    assert store.get_draft(did)["body"] == "first" and store.working_copy(did)["body"] == TYPED
    store.mark_manual_draft_sent(did)
    assert store.working_copy(did) is None
    for write in (_auto, _save):
        with pytest.raises(DraftConflict) as e:
            write(store, did, 1)
        assert e.value.reason == "closed"
    with pytest.raises(DraftConflict):
        _auto(store, 999, 0)


def test_two_threads_with_one_revision_have_one_winner(store):
    did = store.create_manual_draft(ME, "amy@example.com", "Hi", "first")
    for rev in range(25):
        start = threading.Barrier(2)
        won, lost = [], []

        def go(name):
            start.wait()
            try:
                _auto(store, did, rev, body=name)
                won.append(name)
            except DraftConflict:
                lost.append(name)

        threads = [threading.Thread(target=go, args=(n,)) for n in ("a", "b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(won) == 1 and len(lost) == 1
        assert store.working_copy(did)["body"] == won[0]


def test_save_by_hand_moves_the_text_and_drops_the_copy(store):
    did = store.ensure_blank_draft(ME, "main", kind="forward")
    _auto(store, did, 0)
    assert _save(store, did, 1, bcc="b@example.com") == 2
    row = store.get_draft(did)
    assert (row["body"], row["bcc"], row["autosave_only"], row["compose_kind"]) == (
        "Saved by hand", "b@example.com", 0, "forward")
    assert store.working_copy(did) is None and not store.draft_for_editor(did)["unsaved"]


def test_a_reply_keeps_its_recipient_and_subject(store):
    mid, did = _reply(store)
    _auto(store, did, 0, recipient="other@example.com", subject="changed")
    got = store.draft_for_editor(did)
    assert (got["recipient"], got["subject"], got["body"], got["kind"], got["about_message_id"]) == (
        "customer@example.test", "Re: Q", TYPED, "reply", mid)
    with pytest.raises(ValueError):
        _auto(store, did, 1, cc="c@example.com")
    assert store.get_draft(did)["edit_rev"] == 1
    _save(store, did, 1, recipient="other@example.com", new_state="DRAFT", guardrail_flags={"x": 1})
    row = store.get_draft(did)
    assert (row["recipient"], row["state"], row["body"]) == ("customer@example.test", "DRAFT", "Saved by hand")
    with pytest.raises(ValueError):
        _save(store, did, 2, new_state="SENT")


def test_a_sent_reply_keeps_no_copy(store):
    _mid, did = _reply(store)
    _auto(store, did, 0)
    store.update_draft_state(did, "APPROVED", expect_states=["PENDING"])
    assert store.working_copy(did) is not None
    detail.mark_sent(store, did, "x", "customer@example.test")
    assert store.working_copy(did) is None


# --- the Drafts page --------------------------------------------------------
def test_the_list_of_open_drafts(store):
    mine = store.create_manual_draft(ME, "amy@example.com", "Mine", "text")
    blank = store.ensure_blank_draft(ME, "main")  # nothing typed, no file
    typed = store.ensure_blank_draft(ME, "main", kind="new")
    _auto(store, typed, 0, subject="Typed")
    _m1, untouched = _reply(store, uid=1, state="DRAFT", body="quoted only")
    _m2, prepared = _reply(store, uid=2)
    m3, older = _reply(store, uid=3)
    newer = store.create_draft(m3, "t3", "customer@example.test", "Re: Q", "v2", "BLOCKED")
    m4, trashed = _reply(store, uid=4)
    m5, held = _reply(store, uid=5)
    store.conn.execute("UPDATE messages SET trashed=1 WHERE id=?", (m4,))
    store.conn.execute("UPDATE messages SET screening_status='SPAM' WHERE id=?", (m5,))
    agents = store.create_manual_draft(ME, "bo@example.com", "Agent", "by agent")
    store.conn.execute("UPDATE drafts SET author='agent:bot' WHERE id=?", (agents,))
    sent = store.create_manual_draft(ME, "bo@example.com", "Gone", "sent")
    store.mark_manual_draft_sent(sent)
    store.conn.commit()

    rows = {d["id"]: d for d in store.list_open_drafts()}
    assert set(rows) == {mine, typed, prepared, newer, trashed, held, agents}
    assert blank not in rows and untouched not in rows and older not in rows
    assert [rows[i]["source_state"] for i in (mine, trashed, held)] == ["", "trashed", "held"]
    assert (rows[typed]["subject"], rows[typed]["unsaved"], rows[typed]["body"]) == ("Typed", True, TYPED)
    assert rows[typed]["url"] == f"/compose?draft_id={typed}"
    assert rows[m3 and newer]["url"] == f"/mail/{m3}?draft=open"
    assert (rows[prepared]["kind"], rows[prepared]["mailbox"], rows[prepared]["from_addr"]) == ("reply", "sales", ME)
    yours = {d["id"] for d in store.list_open_drafts("yours")}
    assert yours == {mine, typed}
    assert {d["id"] for d in store.list_open_drafts("prepared")} == set(rows) - yours
    assert store.open_draft_counts() == {"all": 7, "yours": 2, "prepared": 5}
    changed = [d["changed_at"] for d in store.list_open_drafts()]
    assert changed == sorted(changed, reverse=True)
    # A file makes an untouched one worth listing.
    store.add_draft_attachment(untouched, "a.txt", b"x")
    assert {d["id"]: d["files"] for d in store.list_open_drafts()}[untouched] == 1


def test_a_reply_the_person_started_stays_yours_when_blocked(store):
    mid = inbound(store)
    did = store.create_draft(mid, "t", "customer@example.test", "Re: Q", "mine", "DRAFT", kind="reply")
    _save(store, did, 0, new_state="BLOCKED")
    assert [d["id"] for d in store.list_open_drafts("yours")] == [did]


def test_delete_open_draft(store):
    mine = store.ensure_blank_draft(ME, "main")
    _auto(store, mine, 0)
    _mid, reply = _reply(store)
    _auto(store, reply, 0)
    sent = store.create_manual_draft(ME, "bo@example.com", "Gone", "sent")
    store.mark_manual_draft_sent(sent)
    assert store.delete_open_draft(mine) and store.get_draft(mine) is None
    assert store.delete_open_draft(reply) and store.get_draft(reply)["state"] == "REJECTED"
    assert store.working_copy(mine) is None and store.working_copy(reply) is None
    assert not store.delete_open_draft(sent) and store.get_draft(sent)["state"] == "SENT"
    assert not store.delete_open_draft(reply) and not store.delete_open_draft(999)


# --- address completion -----------------------------------------------------
def _sent(store, to, *, cc="", bcc="", outcome="SENT", at="2026-11-01"):
    rid = store.begin_send_record(ME, to, "s", "b", cc=cc, bcc=bcc)
    store.finish_send_record(rid, outcome)
    store.conn.execute("UPDATE sent_messages SET created_at=? WHERE id=?", (at, rid))
    store.conn.commit()


def test_suggestions_never_offer_an_address_only_seen_coming_in(store):
    _sent(store, "old@example.com", at="2026-10-01")
    _sent(store, "new@example.com", cc="copy@example.com", bcc="blind@example.com", at="2026-11-01")
    _sent(store, "failed@example.com", outcome="FAILED")
    inbound(store, uid=1, sender="lookalike@example.com")
    for uid, sender, col, val in ((2, "answered@example.com", None, None),
                                  (3, "trashed@example.com", "trashed", 1),
                                  (4, "held@example.com", "screening_status", "SPAM"),
                                  (5, "quar@example.com", "quarantined", 1),
                                  (6, "purged@example.com", "purged_at", "2026-11-03")):
        mid = inbound(store, uid=uid, sender=sender)
        store.conn.execute("UPDATE messages SET answered_at='2026-11-02' WHERE id=?", (mid,))
        if col:
            store.conn.execute(f"UPDATE messages SET {col}=? WHERE id=?", (val, mid))
    store.conn.commit()
    got = [a for a, _n in store.suggest_recipients("EXAMPLE.COM", limit=20)]
    assert set(got) == {"new@example.com", "copy@example.com", "blind@example.com",
                        "old@example.com", "answered@example.com"}
    assert got.index("old@example.com") == 3 and got[-1] == "answered@example.com"
    assert store.suggest_recipients("ld@example.com")[0][0] == "old@example.com"
    assert store.suggest_recipients("customer") == [("answered@example.com", "Customer")]
    assert store.suggest_recipients("") == []
    assert [a for a, _ in store.suggest_recipients("example.com", limit=2,
                                                    exclude=["NEW@example.com"])] == [
        a for a in got if a != "new@example.com"][:2]


# --- readers of recipients ---------------------------------------------------
def test_cc_and_bcc_count_as_written_to(store):
    rid = store.begin_send_record(ME, "a@example.com", "s", "b", cc="c@example.com", bcc="d@example.com")
    store.finish_send_record(rid, "SENT", smtp_message_id="<x@example.com>")
    for who in ("c@example.com", "d@example.com"):
        assert store.has_sent_to(who)
        assert store.thread_started_by_us("<x@example.com>", who)
    assert not store.has_sent_to("e@example.com")


def test_an_answer_from_a_cc_ends_the_wait_and_the_monitor_sees_bcc(store):
    from datetime import datetime, timedelta, timezone

    from mailforge.audit.monitor import AnomalyMonitor
    from mailforge.triage import today

    now = datetime.now(timezone.utc)
    sent_at = (now - timedelta(days=10)).isoformat()
    rid = store.begin_send_record(ME, "a@one.test", "Question", "Can you come?", cc="c@two.test")
    store.finish_send_record(rid, "SENT")
    store.conn.execute("UPDATE sent_messages SET created_at=?, completed_at=? WHERE id=?",
                       (sent_at, sent_at, rid))
    store.conn.commit()
    assert [w.to for w in today.unanswered(store)] == ["a@one.test"]
    inbound(store, sender="c@two.test", received=(now - timedelta(days=8)).isoformat())
    assert today.unanswered(store) == []
    did = store.create_manual_draft(ME, "known@one.test", "s", "b")
    store.record_allowlist("known@one.test", "test")
    _save(store, did, 0, recipient="known@one.test", bcc="stranger@three.test")
    store.mark_manual_draft_sent(did)
    found = AnomalyMonitor(store)._check_first_time_external_sends()
    assert len(found) == 1 and "(Bcc)" in found[0]


# --- purge, forwarded files ----------------------------------------------------
def test_purge_takes_the_mails_files_and_keeps_the_owners_words(store):
    mid, reply = _reply(store)
    _auto(store, reply, 0, body="my answer, never saved")
    other, untouched = _reply(store, uid=2)
    fwd = store.ensure_blank_draft(ME, "main", kind="forward", about=mid)
    _auto(store, fwd, 0)
    store.add_draft_attachment(fwd, "a.txt", b"the owner's file")
    store.add_draft_attachment(fwd, "from-it.txt", b"copied from the mail", source_message_id=mid)
    store.purge_messages([mid, other])
    assert store.working_copy(fwd)["body"] == TYPED
    assert [f.name for f in store.list_draft_attachments(fwd)] == ["a.txt"]
    assert store.draft_for_editor(fwd)["files_purged"] == 1
    kept = store.draft_for_editor(reply)  # a mail of its own now, still in the thread
    assert (kept["body"], kept["state"], kept["message_id"], kept["about_message_id"], kept["kind"]) == (
        "my answer, never saved", "DRAFT", None, mid, "reply")
    assert kept["from_addr"] == ME and kept["recipient"] == "customer@example.test"
    assert store.get_draft_for_site(reply, "main") is None  # machines gain nothing by it
    assert store.get_draft(untouched)["state"] == "REJECTED"
    assert {d["id"] for d in store.list_open_drafts()} == {fwd, reply}
    assert _auto(store, reply, kept["edit_rev"]) == kept["edit_rev"] + 1


def test_purge_keeps_a_reply_saved_by_hand(store):
    mid, _none = _reply(store, state="REJECTED")
    did = store.create_draft(mid, "t1", "customer@example.test", "Re: Q", "quoted", "DRAFT", kind="reply")
    _save(store, did, 0, body="Saved answer")
    store.purge_messages([mid])
    assert [(d["id"], d["body"], d["url"]) for d in store.list_open_drafts()] == [
        (did, "Saved answer", f"/compose?draft_id={did}")]


def test_a_refused_file_leaves_a_running_send_alone(store):
    did = store.create_manual_draft(ME, "amy@example.com", "Hi", "first")
    for n in range(10):
        store.add_draft_attachment(did, f"{n}.txt", b"x")
    start = threading.Event()
    refused_one = threading.Event()

    def sending():  # another thread's row, written and not committed yet
        store.conn.execute(
            "INSERT INTO audit_log(ts,actor,event) VALUES('2026-01-01','user','in-flight')")
        start.set()
        refused_one.wait(3)
        store.conn.commit()

    real = store._draft_attachment_refusal
    store._draft_attachment_refusal = lambda *a: (refused_one.set(), real(*a))[1]
    t = threading.Thread(target=sending)
    t.start()
    start.wait()
    try:
        with pytest.raises(DraftFileError, match="at most 10"):
            store.add_draft_attachment(did, "11.txt", b"x")
    finally:
        refused_one.set()
        t.join()
    assert store.conn.execute(
        "SELECT COUNT(*) FROM audit_log WHERE event='in-flight'").fetchone()[0] == 1


def test_an_unknown_reply_warns_the_copy_kept_in_the_new_mail_editor(store):
    mid, reply = _reply(store)
    kept = store.ensure_blank_draft(ME, "main", kind="reply", about=mid)
    fwd = store.ensure_blank_draft(ME, "main", kind="forward", about=mid)
    assert not store.send_outcome_unknown(kept)
    store.finish_send_record(store.begin_send_record(ME, "a@example.com", "s", "b", draft_id=reply), "UNKNOWN")
    assert store.send_outcome_unknown(kept) and store.send_outcome_unknown(reply)
    assert not store.send_outcome_unknown(fwd)


def test_a_busy_database_holds_autosave_up_only_briefly(store, tmp_path):
    did = store.create_manual_draft(ME, "amy@example.com", "Hi", "first")
    store._work_conn  # noqa: B018 - open it before the lock
    other = sqlite3.connect(tmp_path / "s.db")
    other.execute("BEGIN IMMEDIATE")
    began = time.monotonic()
    with pytest.raises(sqlite3.OperationalError):
        _auto(store, did, 0)
    assert time.monotonic() - began < 1.5
    other.rollback()
    other.close()
    assert _auto(store, did, 0) == 1


def test_a_refused_or_failed_autosave_leaves_a_running_send_alone(store):
    """The send thread's rows, not committed yet, must survive whatever autosave does."""
    did = store.create_manual_draft(ME, "amy@example.com", "Hi", "first")
    _auto(store, did, 0)
    store._work_conn.execute("PRAGMA busy_timeout=50")
    store.conn.execute(
        "INSERT INTO audit_log(ts,actor,event) VALUES('2026-01-01','user','approval-in-flight')")
    with pytest.raises((DraftConflict, sqlite3.OperationalError)):
        _auto(store, did, 0)
    store.conn.commit()
    assert store.conn.execute(
        "SELECT COUNT(*) FROM audit_log WHERE event='approval-in-flight'").fetchone()[0] == 1
    assert _auto(store, did, 1) == 2


# --- machine paths --------------------------------------------------------------
def _everything_a_machine_can_read(store, s, key) -> str:
    out = [ok(store, s, key, "drafts", "sales"), ok(store, s, key, "activity", "sales"),
           bc._drafts_list({}, "main", store, s), bc._drafts_list({"include_inactive": True}, "main", store, s),
           store.draft_counts("main"), store.dashboard_snapshot("main"), store.drafts_overview()]
    for row in store.conn.execute("SELECT id FROM drafts").fetchall():
        did = int(row["id"])
        try:
            out.append(bc._draft_get({"draft_id": did}, "main", store, s))
            out.append(ok(store, s, key, "draft", "sales", {"draft_id": did}))
        except Exception as e:  # noqa: BLE001 - a refusal is an answer too
            out.append(str(e))
    return json.dumps(out, default=str)


def test_no_machine_path_sees_an_autosaved_draft(store):
    s = settings()
    key = agent(store, "bot", {"sales": ["read_list", "read_body", "draft_new", "draft_edit"]})
    hidden = store.ensure_blank_draft(ME, "main")
    _auto(store, hidden, 0, subject="HIDDEN-SUBJECT", recipient="hidden@example.com")
    seen = _everything_a_machine_can_read(store, s, key)
    assert TYPED not in seen and "HIDDEN-SUBJECT" not in seen and "hidden@example.com" not in seen
    assert bc._drafts_list({}, "main", store, s) == {"drafts": []}
    assert ok(store, s, key, "drafts", "sales")["data"] == {"drafts": []}
    assert store.draft_counts("main") == {} and store.dashboard_snapshot("main")["manual_drafts"] == 0
    assert store.get_draft_for_site(hidden, "main") is None
    assert _draft_mailbox(store, s, hidden) == ""
    refused(store, s, key, "draft", "sales", {"draft_id": hidden})
    ctx = Ctx(store=store, settings=s, agent_id="bot", key_id="k", mailbox="sales", site="main",
              account_username=ME)
    assert draft_in_mailbox(ctx, hidden) is None and _drafts(ctx, {}) == {"drafts": []}


def test_a_machine_sees_the_hand_saved_text_only(store):
    s = settings()
    key = agent(store, "bot", {"sales": ["read_list", "read_body"]})
    did = store.create_manual_draft(ME, "amy@example.com", "Saved subject", "HANDSAVED")
    _auto(store, did, 0, subject="HIDDEN-SUBJECT", recipient="hidden@example.com",
          cc="cc-hidden@example.com")
    seen = _everything_a_machine_can_read(store, s, key)
    assert "HANDSAVED" in seen and "Saved subject" in seen
    assert TYPED not in seen and "HIDDEN" not in seen and "hidden@example.com" not in seen
