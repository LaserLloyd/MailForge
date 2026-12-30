"""The Sent folder on the server, the conversation it completes, and what must not see it."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from fakes.imap_fake import FakeImap, raw_mail
from mailforge.db.draft_work_store import DraftConflict
from mailforge.db.store import open_store
from mailforge.mail import sent_sync
from mailforge.ui.pages.outbox import collect_rows

ME = "me@example.test"


def _mail(n: int, *, to: str = "sam@friend.example", refs: str = "", days: int = 1, **kw) -> bytes:
    headers = [("In-Reply-To", refs.split()[-1]), ("References", refs)] if refs else []
    return raw_mail(subject=f"Mail {n}", sender=ME, to=to, body=kw.pop("body", f"text {n}"), msgid=f"<s{n}@x>",
                    date=datetime.now(timezone.utc) - timedelta(days=days), extra_headers=headers, **kw)


@pytest.fixture()
def box(tmp_path, monkeypatch):
    """A store and a mailbox with a Sent folder; plain sockets instead of TLS."""
    import imap_tools

    monkeypatch.setattr(sent_sync, "open_mailbox",
                        lambda host, port, timeout=30: imap_tools.MailBoxUnencrypted(host, port, timeout))
    monkeypatch.setattr(sent_sync, "_login", lambda mailbox, account: mailbox.login(ME, "pw"))
    with FakeImap({ME: "pw"}) as srv, open_store(tmp_path / "a.db") as store:
        account = SimpleNamespace(name="work", host="127.0.0.1", port=srv.port, username=ME)
        store.upsert_account("work", "imap", "127.0.0.1", srv.port, ME, "main")
        yield SimpleNamespace(srv=srv, store=store, account=account,
                              settings=SimpleNamespace(imap_accounts=[account]))


def _received(store, n: int, *, thread: str, sender="sam@friend.example", **kw) -> int:
    return store.insert_message(
        account_id=store.account_id("work"), folder="INBOX", uid=n, message_id=f"<r{n}@x>", thread_id=thread,
        from_addr=sender, to_addrs=ME, subject=f"Mail {n}", sanitized_text=f"received {n}",
        received_at=(datetime.now(timezone.utc) - timedelta(days=9 - n)).isoformat(),
        screening_status="CONTENT", **kw)


def test_sync_adds_removes_and_opens_files_without_touching_the_server(box):
    box.srv.add_message("Sent", _mail(1, attachments=("plan.pdf",)))
    box.srv.add_message("Sent", _mail(2, to="ann@friend.example"))
    assert sent_sync.sync_account(box.store, box.account) == 2
    assert sent_sync.sync_account(box.store, box.account) == 0  # nothing is fetched twice
    rows = [r for _k, r in collect_rows(box.store, account="work")]
    assert {r["to_addrs"] for r in rows} == {"sam@friend.example", "ann@friend.example"}
    assert [r["to_addrs"] for _k, r in collect_rows(box.store, q="plan.pdf")] == ["sam@friend.example"]
    assert collect_rows(box.store, account="other") == []
    copy = box.store.get_sent_copy(next(r["id"] for r in rows if "sam" in r["to_addrs"]))
    assert sent_sync.load_file(box.settings, copy, 0) == b"%PDF-1.4 sample"
    assert box.store.has_sent_to("ann@friend.example")
    assert ("ann@friend.example", "") in box.store.suggest_recipients("ann")
    # deleted in another program: gone here too
    box.srv.folders["Sent"] = [m for m in box.srv.folders["Sent"] if b"<s1@x>" not in m.raw]
    sent_sync.sync_account(box.store, box.account)
    assert [r["to_addrs"] for _k, r in collect_rows(box.store)] == ["ann@friend.example"]
    assert not [c for c in box.srv.commands if any(w in c for w in (" STORE ", " EXPUNGE", " MOVE ", " APPEND "))]


def test_a_mail_sent_from_here_is_listed_once(box):
    rid = box.store.begin_send_record(ME, "sam@friend.example", "Mail 3", "text 3", site_id="main")
    box.store.finish_send_record(rid, "SENT", smtp_message_id="<s3@x>")
    box.srv.add_message("Sent", _mail(3))
    sent_sync.sync_account(box.store, box.account)
    assert [k for k, _r in collect_rows(box.store)] == ["sent"]
    assert box.store.sent_copy_of("<s3@x>")["to_addrs"] == "sam@friend.example"


def test_conversation_joins_received_and_sent_and_leaves_strangers_out(box):
    store = box.store
    first = _received(store, 1, thread="<r1@x>")
    box.srv.add_message("Sent", _mail(2, refs="<r1@x>", days=7))
    sent_sync.sync_account(store, box.account)
    # Sam's program names only our mail, not the first one: still the same exchange.
    third = _received(store, 3, thread="<s2@x>")
    _received(store, 4, thread="<r4@x>")
    talk = [(e["kind"], e["row"]["subject"]) for e in store.conversation(message=first)]
    assert talk == [("message", "Mail 1"), ("copy", "Mail 2"), ("message", "Mail 3")]
    assert talk == [(e["kind"], e["row"]["subject"]) for e in store.conversation(message=third)]


def test_what_follows_a_forward_is_not_in_the_conversation(box):
    store = box.store
    mid = _received(store, 1, thread="<r1@x>")
    did = store.ensure_blank_draft(ME, "main", kind="forward", about=mid)
    rid = store.begin_send_record(ME, "ann@friend.example", "Fwd: Mail 1", "fyi", site_id="main", draft_id=did)
    store.finish_send_record(rid, "SENT", smtp_message_id="<f1@x>")
    _received(store, 2, thread="<f1@x>", sender="ann@friend.example")
    assert [e["kind"] for e in store.conversation(message=mid)] == ["message", "sent"]


def test_an_answer_keeps_the_first_mail_of_its_thread_in_references(box):
    _received(box.store, 5, thread="<root@x>")
    assert box.store.references_for("<r5@x>") == "<root@x> <r5@x>"
    assert box.store.references_for("<unknown@x>") == "<unknown@x>"


def test_a_reply_goes_on_in_the_full_editor_as_the_same_draft(box):
    store = box.store
    mid = _received(store, 1, thread="<r1@x>")
    did = store.create_draft(message_id=mid, thread_id="<r1@x>", recipient="sam@friend.example",
                             subject="Re: Mail 1", body="hello", state="PENDING")
    store.add_draft_attachment(did, "a.txt", b"x")
    assert not store.reply_to_full_editor(did, ME, expect_rev=5)
    assert store.reply_to_full_editor(did, ME, expect_rev=0)
    row = store.draft_for_editor(did)
    assert (row["message_id"], row["about_message_id"], row["kind"], row["from_addr"]) == (None, mid, "reply", ME)
    assert row["autosave_only"] == 1  # what an agent could not read of the reply it cannot read now
    with pytest.raises(DraftConflict):  # a window still open on the old reply
        store.autosave_draft(did, from_addr="", recipient="", cc="", bcc="", subject="", body="old", expect_rev=0)
    assert row["body"] == "hello" and len(store.list_draft_attachments(did)) == 1


def test_stars_go_both_ways_and_a_change_here_wins(box, monkeypatch):
    import imap_tools

    from mailforge.mail import seen_sync

    store = box.store
    for n in (1, 2):
        box.srv.add_message("INBOX", _mail(n))
        _received(store, n, thread=f"<r{n}@x>")
    acc = store.account_id("work")
    with imap_tools.MailBoxUnencrypted("127.0.0.1", box.srv.port).login(ME, "pw") as mailbox:
        store.set_starred(1, True)
        seen_sync.sync_stars(mailbox, store, acc, "INBOX")
        assert r"\Flagged" in box.srv.folders["INBOX"][0].flags
        box.srv.folders["INBOX"][0].flags.discard(r"\Flagged")  # taken off, and the other set, elsewhere
        box.srv.folders["INBOX"][1].flags.add(r"\Flagged")
        seen_sync.sync_stars(mailbox, store, acc, "INBOX")
        assert [r["starred"] for r in store.conn.execute("SELECT starred FROM messages ORDER BY id")] == [0, 1]
        assert [r["id"] for r in store.list_received(starred_only=True)] == [2]
        # archived in another program: the mail is ours still, and so is its star
        box.srv.folders["INBOX"].pop()
        seen_sync.sync_stars(mailbox, store, acc, "INBOX")
    assert [r["id"] for r in store.list_received(starred_only=True)] == [2]


def test_contacts_complete_first_and_with_their_name(box):
    box.store.save_contact("Sam <sam@friend.example>", "Sam Mason")
    assert box.store.suggest_recipients("mas") == [("sam@friend.example", "Sam Mason")]
    with pytest.raises(ValueError, match="already"):
        box.store.save_contact("SAM@friend.example")
    assert not box.store.conn.in_transaction  # a refusal must not keep the database locked ...
    box.store.conn.execute("INSERT INTO sent_messages(from_addr,to_addrs,created_at) VALUES('a','b','c')")
    with pytest.raises(ValueError, match="already"):
        box.store.save_contact("sam@friend.example")
    box.store.conn.commit()
    assert len(box.store.list_sent_messages()) == 1  # ... nor undo what the sending thread is writing
    with pytest.raises(ValueError, match="not an email"):
        box.store.save_contact("sam")
    assert box.store.delete_contact(1)["name"] == "Sam Mason" and box.store.list_contacts() == []


def test_a_printed_mail_has_its_head_and_no_script():
    from mailforge.ui.print_mail import document

    doc = document("A <b>", [("From", "x@y"), ("Cc", "")], html="<p>hi<script>alert(1)</script></p>")
    assert "A &lt;b&gt;" in doc and "x@y" in doc and "Cc" not in doc and doc.count("<script") == 1 and "alert" not in doc
    assert "a &lt; b" in document("s", [], text="a < b")


def test_no_machine_path_reads_the_mirror():
    from pathlib import Path

    import mailforge

    root = Path(mailforge.__file__).parent
    readers = {str(p.relative_to(root)) for p in root.rglob("*.py")
               if any(w in p.read_text(encoding="utf-8") for w in ("sent_copies", "sent_copy", ".conversation(", "_contact"))}
    assert not {r for r in readers if r.split("/")[0] in {"api", "agents", "agent", "bridge_ops", "llm", "rag", "ai"}}
    assert "bridge_cli.py" not in readers
