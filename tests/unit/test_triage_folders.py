"""Receipts/Payments folders, queued moves, and Trash recovery against a fake IMAP."""

from __future__ import annotations

import json

import pytest

from mailforge.config import IMAPAccount, Settings
from mailforge.db.store import open_store
from mailforge.mail import folders as F
from mailforge.triage import recovery as R
from mailforge.triage.tags import CONFIDENT

from _fake_imap import FakeServer, raw_mail

ACCOUNT = IMAPAccount(name="main", host="imap.example", username="u", auth_method="password")

# scrub-check: begin-allow  (synthetic sample senders)
RECEIPT = dict(subject="Your receipt from Example Coffee", sender="Coffee <receipts@coffee.example>",
               body="Thanks!\nTotal: $12.50", msgid="<r1@coffee.example>")
PAYMENT = dict(subject="Payment received - card ending 1234", sender="Bank <alerts@bank.example>",
               body="We received your payment of $300.00 to your credit card account.",
               msgid="<p1@bank.example>")
INVOICE = dict(subject="Invoice INV-9 from Studio", sender="Studio <accounts@studio.example>",
               body="Amount due: $300.00\nDue date: 2027-01-15", msgid="<i1@studio.example>")
UNSURE = dict(subject="Hello again", sender="Vendor <a@vendor.example>",
              body="Here is the receipt for last week.", msgid="<u1@vendor.example>")
OTHER = dict(subject="Lunch?", sender="Sam <sam@friend.example>", body="Friday?",
             msgid="<o1@friend.example>")
# scrub-check: end-allow


def _opener(server):
    return lambda _account: server.mailbox()


@pytest.fixture
def store(tmp_path):
    s = open_store(tmp_path / "f.db")
    s.upsert_account("main", "imap", "imap.example", 993, "u", "main")
    yield s
    s.close()


def test_folder_names_follow_server_hierarchy():
    flat = FakeServer(folders=("INBOX", "Sent", "Trash"))
    courier = FakeServer(folders=("INBOX", "INBOX.Sent", "INBOX.Trash"), delim=".")
    gmail = FakeServer(folders=("INBOX", "[Gmail]/Trash", "[Gmail]/All Mail", "Receipts"))
    assert F.ensure_folder(flat.mailbox(), "Receipts") == "Receipts"
    assert ("CREATE", "Receipts") in flat.calls
    assert F.ensure_folder(courier.mailbox(), "Payments") == "INBOX.Payments"
    # Existing label reused (case-insensitive), never a second one.
    assert F.ensure_folder(gmail.mailbox(), "receipts") == "Receipts"
    assert not [c for c in gmail.calls if c[0] == "CREATE"]


def test_trash_scan_is_read_only(store):
    srv = FakeServer()
    for m in (RECEIPT, PAYMENT, UNSURE, OTHER):
        srv.add("Trash", raw_mail(**m))
    rep = F.scan_trash(store, ACCOUNT, opener=_opener(srv))
    assert rep.total == 4 and rep.folder == "Trash"
    tags = {f.message_id: f for f in rep.finds}
    assert set(tags) == {RECEIPT["msgid"], PAYMENT["msgid"], UNSURE["msgid"]}
    assert tags[RECEIPT["msgid"]].confident_restore_tag(CONFIDENT) == "receipt"
    assert tags[PAYMENT["msgid"]].confident_restore_tag(CONFIDENT) == "payment"
    assert tags[UNSURE["msgid"]].confident_restore_tag(CONFIDENT) == ""
    assert set(srv.commands()) <= {"SELECT", "FETCH"}
    assert all(c[2] is True for c in srv.calls if c[0] == "SELECT" and c[1] == "Trash")


def test_restore_moves_confident_logs_and_lists_uncertain(store, tmp_path):
    srv = FakeServer()
    uids = {k: srv.add("Trash", raw_mail(**m)) for k, m in
            {"r": RECEIPT, "p": PAYMENT, "i": INVOICE, "u": UNSURE, "o": OTHER}.items()}
    settings = Settings(imap_accounts=[ACCOUNT])
    rep = F.scan_trash(store, ACCOUNT, opener=_opener(srv))
    log_path = tmp_path / "restored.jsonl"
    stats = F.restore_from_trash(store, settings, ACCOUNT, rep.finds, log_path=log_path,
                                 threshold=CONFIDENT, opener=_opener(srv),
                                 ingest=R.make_ingester(store, settings, ACCOUNT))
    assert stats["moved"] == 3 and stats["review"] == 1
    assert len(srv.boxes["Receipts"]) == 1 and len(srv.boxes["Payments"]) == 1
    assert len(srv.boxes["INBOX"]) == 1  # invoice back to the inbox
    assert set(srv.boxes["Trash"]) == {uids["u"], uids["o"]}  # nothing else touched
    assert "EXPUNGE" not in srv.commands() and "STORE" not in srv.commands()
    lines = [json.loads(x) for x in log_path.read_text(encoding="utf-8").splitlines()]
    assert {(x["tag"], x["to_folder"]) for x in lines} == {
        ("receipt", "Receipts"), ("payment", "Payments"), ("invoice", "INBOX")}
    assert all({"account", "uid", "date", "from_domain", "new_uid"} <= set(x) for x in lines)
    found = store.conn.execute("SELECT subject, found_in_trash FROM messages WHERE found_in_trash=1"
                               ).fetchall()
    assert [r["subject"] for r in found] == [UNSURE["subject"]]
    filed = store.conn.execute("SELECT folder FROM messages WHERE found_in_trash=0").fetchall()
    assert {r["folder"] for r in filed} == {"Receipts", "Payments"}

    back = F.undo_restore(ACCOUNT, log_path, opener=_opener(srv), store=store)
    assert back["moved_back"] == 3
    assert len(srv.boxes["Trash"]) == 5 and not srv.boxes["Receipts"] and not srv.boxes["INBOX"]
    assert F.undo_restore(ACCOUNT, log_path, opener=_opener(srv))["moved_back"] == 0


def test_sender_marked_spam_waits_for_review_and_undo_leaves_it_untouched(store, tmp_path):
    srv = FakeServer()
    settings = Settings(imap_accounts=[ACCOUNT])
    # A person once marked this sender as spam.
    acc = store.conn.execute("SELECT id FROM accounts WHERE name='main'").fetchone()["id"]
    old = store.insert_message(
        account_id=acc, folder="INBOX", uid=900, message_id="<old@bank.example>", thread_id="t",
        from_addr="alerts@bank.example", from_name="Bank", to_addrs="", cc_addrs="",  # scrub-check: allow
        subject="Earlier mail", received_at="2026-10-01T00:00:00+00:00", raw_html=None,
        sanitized_text="x", has_attachments=0, link_count=0, screening_status="CONTENT")
    store.record_screening_feedback(old, "SPAM", learn_similar=True)
    srv.add("Trash", raw_mail(**PAYMENT))
    srv.add("Trash", raw_mail(**RECEIPT))
    rep = F.scan_trash(store, ACCOUNT, opener=_opener(srv))
    log_path = tmp_path / "restored.jsonl"
    stats = F.restore_from_trash(store, settings, ACCOUNT, rep.finds, log_path=log_path,
                                 threshold=CONFIDENT, opener=_opener(srv),
                                 ingest=R.make_ingester(store, settings, ACCOUNT))
    assert stats["moved"] == 1 and stats["review"] == 1
    assert not srv.boxes.get("Payments")
    back = F.undo_restore(ACCOUNT, log_path, opener=_opener(srv), store=store)
    assert back["moved_back"] == 1
    rows = store.conn.execute(
        "SELECT found_in_trash, server_deleted_at FROM messages WHERE folder='Trash'").fetchall()
    assert rows and all(r["found_in_trash"] == 1 and r["server_deleted_at"] for r in rows)


def test_server_without_move_is_refused_not_copied(store, tmp_path):
    srv = FakeServer(caps=("IMAP4REV1", "UIDPLUS"))
    srv.add("Trash", raw_mail(**RECEIPT))
    rep = F.scan_trash(store, ACCOUNT, opener=_opener(srv))
    stats = F.restore_from_trash(store, Settings(), ACCOUNT, rep.finds,
                                 log_path=tmp_path / "l.jsonl", threshold=CONFIDENT,
                                 opener=_opener(srv))
    assert stats["moved"] == 0 and stats["errors"] and len(srv.boxes["Trash"]) == 1


def test_queued_file_move_runs_and_undo_cancels(store):
    srv = FakeServer()
    uid = srv.add("INBOX", raw_mail(**RECEIPT))
    acc = store.conn.execute("SELECT id FROM accounts").fetchone()["id"]
    mid = store.insert_message(
        account_id=acc, folder="INBOX", uid=uid, message_id=RECEIPT["msgid"], thread_id="t",
        from_addr="receipts@coffee.example", from_name="Coffee", to_addrs="", cc_addrs="",  # scrub-check: allow
        subject=RECEIPT["subject"], received_at="2026-12-01T01:00:00+00:00", raw_html=None,
        sanitized_text=RECEIPT["body"], has_attachments=0, link_count=0,
        screening_status="CONTENT")
    settings = Settings(imap_accounts=[ACCOUNT])
    F.file_message(store, mid, "receipts", delay_s=0)
    out = F.process_moves(store, settings, opener=_opener(srv))
    assert out == {"done": 1, "failed": 0}
    row = store.get_message(mid)
    assert row["folder"] == "Receipts" and row["uid"] == next(iter(srv.boxes["Receipts"]))
    assert row["triage_state"] == "done" and row["archived"] == 1
    # A second filing queued then cancelled never reaches the server.
    move = store.queue_server_move(mid, "payments", delay_s=60)
    store.conn.execute("UPDATE server_moves SET status='cancelled' WHERE id=?", (move,))
    assert F.process_moves(store, settings, opener=_opener(srv)) == {"done": 0, "failed": 0}
    assert len(srv.boxes["Receipts"]) == 1


def test_local_trash_restore_and_undo(store, tmp_path):
    acc = store.conn.execute("SELECT id FROM accounts").fetchone()["id"]
    ids = []
    for n, m in enumerate((RECEIPT, UNSURE), 1):
        mid = store.insert_message(
            account_id=acc, folder="INBOX", uid=n, message_id=m["msgid"], thread_id=str(n),
            from_addr="x@shop.example", from_name="", to_addrs="", cc_addrs="",  # scrub-check: allow
            subject=m["subject"], received_at="2026-11-01T01:00:00+00:00", raw_html=None,
            sanitized_text=m["body"], has_attachments=0, link_count=0, screening_status="CONTENT")
        store.on_ingested(mid)
        ids.append(mid)
    store.set_messages_trashed(ids, True)
    cands = R.local_trash_candidates(store)
    log_path = tmp_path / "r.jsonl"
    stats = R.restore_local(store, cands, log_path=log_path, delay_s=60)
    assert stats == {"restored": 1, "filed": 1, "review": 1}
    assert store.get_message(ids[0])["trashed"] == 0 and store.get_message(ids[1])["trashed"] == 1
    assert R.undo_local(store, log_path) == 1
    assert store.get_message(ids[0])["trashed"] == 1
    assert store.conn.execute("SELECT status FROM server_moves").fetchone()["status"] == "cancelled"
