"""Draft files: store limits, agent rules, sending exactly the confirmed bytes."""

from __future__ import annotations

import email
import email.policy
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import SecretStr

from mailforge.config import IMAPAccount, SMTPAccount
from mailforge.db.store import open_store, register_sites
from mailforge.mail import draft_files, smtp_sender
from mailforge.mail.draft_files import (
    MAX_FILES,
    MAX_TOTAL_BYTES,
    DraftFileError,
    OutFile,
    clean_name,
    content_type,
)
from mailforge.mail.outbox import transmit_and_record

from fakes import smtp_sink

ME = "sales@example.test"


@pytest.fixture
def store(tmp_path):
    register_sites(["main"])
    with open_store(tmp_path / "s.db") as s:
        yield s


def _draft(store, state="DRAFT"):
    return store.create_draft(None, "t", "bob@example.test", "Hi", "Body", state)


def _agent_draft(store, agent="agent:bot", state="DRAFT"):
    did = _draft(store, state)
    store.conn.execute("UPDATE drafts SET author=? WHERE id=?", (agent, did))
    store.conn.commit()
    return did


def _message(store, uid=1):
    acc = store.upsert_account("sales", "imap", "imap.example", 993, "me@example.test", "main")
    return store.insert_message(
        account_id=acc, folder="INBOX", uid=uid, message_id=f"<m{uid}@example.test>",
        thread_id=f"t{uid}", from_addr="bob@example.test", from_name="Bob",
        to_addrs="me@example.test", cc_addrs="", subject="Q",
        received_at="2026-12-01T00:00:00+00:00", raw_html=None, sanitized_text="Question?",
        has_attachments=0, link_count=0,
    )


# --- Task 1: names, types and the store ------------------------------------
@pytest.mark.parametrize("raw, expected", [
    ("../../etc/passwd", "passwd"),
    ("C:\\a\\b.pdf", "b.pdf"),
    ("a\r\nBcc: x.pdf", "a Bcc: x.pdf"),
    ("..", "file"),
])
def test_clean_name_paths_and_empty_dots(raw, expected):
    assert clean_name(raw) == expected


def test_clean_name_removes_direction_controls_nul_and_surrogates():
    name = clean_name("a\u202eb\ud800c\x00d.pdf")
    assert name == "abcd.pdf"


def test_clean_name_keeps_japanese_and_long_extension():
    assert clean_name("見積書.pdf") == "見積書.pdf"
    long = clean_name("x" * 200 + ".pdf")
    assert len(long) == 120 and long.endswith(".pdf")


@pytest.mark.parametrize("name, expected", [
    ("a.eml", ("application", "octet-stream")),
    ("a.tar.gz", ("application", "octet-stream")),
    ("a.pdf", ("application", "pdf")),
])
def test_content_type_from_name(name, expected):
    assert content_type(name) == expected


def test_add_list_content_round_trip(store):
    did = _draft(store)
    added = store.add_draft_attachment(did, "../report.pdf", b"hello pdf")
    assert added.name == "report.pdf" and added.size == 9
    assert added.added_by == "user" and added.allowed is True
    files = store.list_draft_attachments(did)
    assert files == [added]
    got = store.draft_attachments_content(did)
    assert [(m, c) for m, c in got] == [(added, b"hello pdf")]


def test_limits_refuse_extra_empty_and_large(store):
    did = _draft(store)
    for i in range(MAX_FILES):
        store.add_draft_attachment(did, f"f{i}.txt", b"x")
    with pytest.raises(DraftFileError, match="at most 10 files"):
        store.add_draft_attachment(did, "f10.txt", b"x")
    assert len(store.list_draft_attachments(did)) == MAX_FILES

    other = _draft(store)
    with pytest.raises(DraftFileError, match="empty"):
        store.add_draft_attachment(other, "empty.txt", b"")
    store.add_draft_attachment(other, "big.bin", b"x" * MAX_TOTAL_BYTES)
    with pytest.raises(DraftFileError, match="18 MB"):
        store.add_draft_attachment(other, "one-more.bin", b"y")
    assert len(store.list_draft_attachments(other)) == 1


@pytest.mark.parametrize("state", ["SENT", "REJECTED"])
def test_add_refused_on_closed_draft(store, state):
    did = _draft(store, state)
    with pytest.raises(DraftFileError, match="no longer be changed"):
        store.add_draft_attachment(did, "a.txt", b"x")
    assert store.list_draft_attachments(did) == []


def test_agent_refused_on_other_author_opened_draft_and_cap(store, monkeypatch):
    other = _agent_draft(store, "agent:other")
    with pytest.raises(DraftFileError):
        store.add_draft_attachment(other, "a.txt", b"x", added_by="agent:bot")

    own = _agent_draft(store, "agent:bot")
    store.add_draft_attachment(own, "a.txt", b"xy", added_by="agent:bot")
    store.mark_draft_human_opened(own)
    with pytest.raises(DraftFileError):
        store.add_draft_attachment(own, "b.txt", b"x", added_by="agent:bot")
    # the owner may still add after opening
    assert store.add_draft_attachment(own, "owner.txt", b"x").allowed is True

    cap_draft = _agent_draft(store, "agent:bot")
    monkeypatch.setattr(draft_files, "MAX_AGENT_STORED_BYTES", 7)
    store.add_draft_attachment(cap_draft, "a.txt", b"xxxx", added_by="agent:bot")
    with pytest.raises(DraftFileError):
        store.add_draft_attachment(cap_draft, "b.txt", b"x", added_by="agent:bot")


def test_delete_manual_draft_and_purge_messages_remove_files(store):
    manual = store.create_manual_draft("me@example.test", "bob@example.test", "s", "b")
    store.add_draft_attachment(manual, "m.txt", b"x")
    assert store.delete_manual_draft(manual) is True
    assert store.conn.execute(
        "SELECT COUNT(*) FROM draft_attachments WHERE draft_id=?", (manual,)
    ).fetchone()[0] == 0

    mid = _message(store)
    reply = store.create_draft(mid, "t1", "bob@example.test", "Re: Q", "Answer", "DRAFT")
    store.add_draft_attachment(reply, "r.txt", b"y")
    store.purge_messages([mid])
    assert store.conn.execute(
        "SELECT COUNT(*) FROM draft_attachments WHERE draft_id=?", (reply,)
    ).fetchone()[0] == 0


def test_held_files_allowed_only_with_matching_digest_draft_and_open_state(store):
    did = _agent_draft(store, "agent:bot")
    held = store.add_draft_attachment(did, "bot.txt", b"from bot", added_by="agent:bot")
    owner = store.add_draft_attachment(did, "owner.txt", b"mine")
    assert held.allowed is False and owner.allowed is True

    other = _draft(store)
    assert store.allow_draft_attachment(other, held.id, held.sha256) is False
    assert store.allow_draft_attachment(did, held.id, "0" * 64) is False
    assert not store.list_draft_attachments(did)[0].allowed

    assert store.allow_draft_attachment(did, held.id, held.sha256) is True
    assert store.list_draft_attachments(did)[0].allowed is True

    did2 = _agent_draft(store, "agent:bot")
    held2 = store.add_draft_attachment(did2, "bot2.txt", b"held", added_by="agent:bot")
    store.conn.execute("UPDATE drafts SET state='SENT' WHERE id=?", (did2,))
    store.conn.commit()
    assert store.allow_draft_attachment(did2, held2.id, held2.sha256) is False
    assert store.list_draft_attachments(did2)[0].allowed is False


def test_rename_and_remove_rules(store):
    did = _agent_draft(store, "agent:bot")
    f = store.add_draft_attachment(did, "old.pdf", b"x", added_by="agent:bot")
    assert store.rename_draft_attachment(did, f.id, "new") is True
    assert store.list_draft_attachments(did)[0].name == "new.pdf"
    assert store.remove_draft_attachment(did, f.id, by="agent:other") is False
    assert store.remove_draft_attachment(did, f.id, by="agent:bot") is True
    assert store.list_draft_attachments(did) == []
    assert store.rename_draft_attachment(did, f.id, "x.pdf") is False


def test_prune_keeps_drafts_and_recent_or_open_rows(store):
    old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    recent = (datetime.now(timezone.utc) - timedelta(days=6)).isoformat()

    def make(state, when):
        did = _draft(store)
        store.add_draft_attachment(did, "f.txt", b"x")
        store.conn.execute("UPDATE drafts SET state=?, updated_at=? WHERE id=?", (state, when, did))
        store.conn.commit()
        return did

    sent_old = make("SENT", old)
    rejected_old = make("REJECTED", old)
    sent_recent = make("SENT", recent)
    draft_old = make("DRAFT", old)
    assert store.prune_draft_attachments() == 2
    assert store.list_draft_attachments(sent_old) == []
    assert store.list_draft_attachments(rejected_old) == []
    assert store.list_draft_attachments(sent_recent)
    assert store.list_draft_attachments(draft_old)


def test_reopen_keeps_files_and_adds_missing_table(tmp_path):
    path = tmp_path / "reopen.db"
    register_sites(["main"])
    with open_store(path) as first:
        did = _draft(first)
        first.add_draft_attachment(did, "keep.txt", b"kept")
    with open_store(path) as second:
        assert second.list_draft_attachments(did)[0].name == "keep.txt"
        second.conn.execute("DROP TABLE draft_attachments")
        second.conn.commit()
    with open_store(path) as third:
        assert third.list_draft_attachments(did) == []
        assert third.add_draft_attachment(did, "again.txt", b"new").name == "again.txt"


def test_begin_send_record_stores_files_json(store):
    rid = store.begin_send_record(
        "me@example.test", "bob@example.test", "s", "b", files_json='[{"sha256":"x"}]'
    )
    assert store.get_sent_message(rid)["files_json"] == '[{"sha256":"x"}]'


# --- Task 2: message building, SMTP timeout and outbox ---------------------
@pytest.fixture
def sink(monkeypatch):
    monkeypatch.setattr("mailforge.secrets.get_smtp_secret", lambda _u: SecretStr("test-only"))
    monkeypatch.setattr("mailforge.mail.outbox._append_copy", lambda *a, **k: None)
    with smtp_sink.SmtpSink() as s:
        yield s


def _smtp_cfg(port):
    return SMTPAccount(host="127.0.0.1", port=port, username=ME, starttls=False)


def _parse(raw):
    return email.message_from_bytes(raw, policy=email.policy.default)


def _attachments(msg):
    return [p for p in msg.walk() if p.get_content_disposition() == "attachment"]


def test_no_files_keeps_the_plain_and_html_alternative():
    msg = smtp_sender._build_message(
        ME, "bob@example.test", "Subject", "hello", None, None, html_body="<p>hello</p>"
    )
    assert [p.get_content_type() for p in msg.walk()] == [
        "multipart/alternative", "text/plain", "text/html",
    ]


def test_files_are_mixed_after_the_alternative_in_order(sink):
    files = (
        OutFile("見積書.pdf", "a" * 64, b"pdf-one"),
        OutFile("with space (1).pdf", "b" * 64, b"pdf-two"),
        OutFile('q"uo.pdf', "c" * 64, b"pdf-three"),
    )
    result = smtp_sender.send_email(
        _smtp_cfg(sink.port), SecretStr("pw"), ME, "bob@example.test", "Subject", "hello",
        html_body="<p>hello</p>", attachments=files,
    )
    msg = _parse(sink.messages[0]["data"])
    assert msg.get_content_type() == "multipart/mixed"
    assert msg.get_payload()[0].get_content_type() == "multipart/alternative"
    parts = _attachments(msg)
    assert [p.get_filename() for p in parts] == [f.name for f in files]
    assert [p.get_payload(decode=True) for p in parts] == [f.content for f in files]
    assert [p.get_content_type() for p in parts] == ["application/pdf"] * 3
    raw_msg = _parse(result.raw)
    assert [p.get_filename() for p in _attachments(raw_msg)] == [f.name for f in files]


def test_transmit_without_the_confirmed_files_refuses_before_connecting(store, sink):
    did = _draft(store)
    store.add_draft_attachment(did, "a.txt", b"launch codes")
    with pytest.raises(PermissionError, match="not the files that were confirmed"):
        transmit_and_record(
            store, None, smtp_cfg=_smtp_cfg(sink.port), secret=SecretStr("pw"),
            from_addr=ME, to_addr="bob@example.test", subject="Subject", body="hello",
            origin="ui_compose", site_id="main", draft_id=did, files=(),
        )
    assert sink.connections == []
    assert store.list_sent_messages() == []


def test_sent_append_uses_the_long_timeout_only_for_big_messages(monkeypatch):
    from mailforge.mail import imap_listener, sent_append

    seen: list[dict] = []

    class Box:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def append(self, *a, **k):
            pass

    def fake_open(host, port, **kwargs):
        seen.append(kwargs)
        return Box()

    monkeypatch.setattr(imap_listener, "open_mailbox", fake_open)
    monkeypatch.setattr(imap_listener, "_login", lambda *a: None)
    monkeypatch.setattr(imap_listener, "_find_sent_folder", lambda *a: "Sent")
    account = IMAPAccount(name="a", host="h", port=993, username=ME)
    sent_append.append_to_sent(account, b"x" * 1024)
    sent_append.append_to_sent(account, b"x" * (1024 * 1024 + 1))
    assert seen == [{}, {"timeout": 180}]
