"""Draft files: store limits, agent rules, sending exactly the confirmed bytes."""

from __future__ import annotations

import email
import email.policy
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import SecretStr

from mailforge.config import IMAPAccount, Settings, SMTPAccount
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
from mailforge.ui import presend
from mailforge.ui.pages import compose, detail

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


@pytest.mark.parametrize("raw", [
    "=?utf-8?B?ZXZpbC5leGU=?=", "=?utf-8?q?evil=2Eexe?=", "==?utf-8?B?ZQ==?=",
    "=\u200b?utf-8?B?ZQ==?=",
])
def test_clean_name_breaks_encoded_words(raw):
    name = clean_name(raw)
    assert "=?" not in name
    assert clean_name(name) == name


def test_clean_name_looks_at_1000_characters_only():
    assert clean_name("a" * 1000 + ".pdf") == "a" * 120


def test_send_refuses_bytes_that_do_not_parse_back_to_the_given_files(sink):
    files = (OutFile("=?utf-8?B?ZXZpbC5leGU=?=", "0" * 64, b"x"),)
    with pytest.raises(RuntimeError, match="Nothing was sent"):
        smtp_sender.send_email(
            SMTPAccount(host="127.0.0.1", port=9, starttls=False, username=ME), SecretStr("p"),
            ME, "bob@example.test", "s", "b", attachments=files)


@pytest.mark.parametrize("name", [
    'Plan "final".pdf', "a; b = c.txt", "見積書 " * 14 + ".pdf", "100% sure?.pdf", "it's (1).png",
    "x" * 116 + ".pdf", "= ?utf-8.txt",
])
def test_odd_names_parse_back_as_built(name):
    f = OutFile(clean_name(name), "", b"data\r\n\x00")
    msg = smtp_sender._build_message(ME, "bob@example.test", "s", "b", None, None,
                                     attachments=(f,))
    smtp_sender._check_built(msg.as_bytes(), (f,))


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


@pytest.mark.parametrize("new, stored", [
    ("Offer v1.2", "Offer v1.2.pdf"), ("Offer", "Offer.pdf"), ("Offer.PDF", "Offer.PDF"),
    ("Offer.txt", "Offer.txt"), ("Offer.2026-12", "Offer.2026-12.pdf"),
])
def test_rename_keeps_the_extension(store, new, stored):
    did = _draft(store)
    f = store.add_draft_attachment(did, "report.pdf", b"x")
    assert store.rename_draft_attachment(did, f.id, new)
    assert store.list_draft_attachments(did)[0].name == stored


def test_one_file_is_loaded_alone(store):
    did, other = _draft(store), _draft(store)
    a = store.add_draft_attachment(did, "a.txt", b"one")
    store.add_draft_attachment(did, "b.txt", b"two")
    meta, data = store.draft_attachment_content(did, a.id)
    assert (meta, data) == (a, b"one")
    assert store.draft_attachment_content(other, a.id) is None
    assert store.draft_attachment_content(did, 999) is None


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


# --- Task 3: confirm and send on both pages --------------------------------
def _settings(port):
    return Settings(
        imap_accounts=[{
            "name": "sales", "site_id": "main", "host": "imap.example",
            "username": ME,
        }],
        smtp={"host": "127.0.0.1", "port": port, "username": ME, "starttls": False},
    )


def _reply_draft(store, body="hello", author=None):
    acc = store.upsert_account("sales", "imap", "imap.example", 993, ME, "main")
    mid = store.insert_message(
        account_id=acc, folder="INBOX", uid=1, message_id="<q@example.test>",
        thread_id="t", from_addr="bob@example.test", from_name="Bob",
        to_addrs=ME, cc_addrs="", subject="Q",
        received_at="2026-12-01T00:00:00+00:00", raw_html=None,
        sanitized_text="Question?", has_attachments=0, link_count=0,
    )
    did = store.create_draft(mid, "t", "bob@example.test", "Re: Q", body, "PENDING")
    if author:
        store.conn.execute("UPDATE drafts SET author=? WHERE id=?", (author, did))
        store.conn.commit()
    return did


def _info(store, did, body, mode, author=None):
    return presend.make_confirm_info(
        store,
        recipients="bob@example.test",
        subject="Subject" if mode == "compose" else "Re: Q",
        body=body,
        author=author,
        draft_id=did,
    )


def _attempt(mode, store, settings, did, body, *, expect_files=(), author=None):
    if mode == "compose":
        return compose.send_manual(
            store, settings, did, ME, "bob@example.test", "Subject", body, None, {}, [],
            presend.body_digest(body), author, False, expect_files=expect_files,
        )
    draft = store.get_draft(did)
    return detail.approve_and_transmit(
        store, settings, draft, body, draft["recipient"], {}, [],
        presend.body_digest(body), False, expect_files=expect_files,
    )


def _make_draft(store, mode, body="hello", author=None):
    if mode == "compose":
        did = store.create_manual_draft(ME, "bob@example.test", "Subject", body)
        if author:
            store.conn.execute("UPDATE drafts SET author=? WHERE id=?", (author, did))
            store.conn.commit()
        return did
    return _reply_draft(store, body=body, author=author)


def test_make_confirm_info_lists_files_without_changing_the_body_hash(store):
    did = _draft(store)
    f = store.add_draft_attachment(did, "a.txt", b"one")
    info = presend.make_confirm_info(
        store, recipients="bob@example.test", subject="Hi", body="hello", draft_id=did
    )
    assert info.files == (f,)
    assert info.body_hash == presend.body_digest("hello")
    plain = presend.make_confirm_info(
        store, recipients="bob@example.test", subject="Hi", body="hello"
    )
    assert plain.files == () and plain.body_hash == presend.body_digest("hello")


def test_held_files_lists_only_files_waiting_for_the_owner(store):
    did = _agent_draft(store, "agent:bot")
    held = store.add_draft_attachment(did, "bot.txt", b"bot", added_by="agent:bot")
    store.add_draft_attachment(did, "mine.txt", b"mine")
    assert presend.held_files(store, did) == [held]
    assert presend.held_files(store, None) == []


@pytest.mark.parametrize("mode", ["compose", "detail"])
def test_send_without_expect_files_refuses_and_sends_nothing(store, sink, mode):
    body = "hello"
    did = _make_draft(store, mode, body)
    store.add_draft_attachment(did, "a.txt", b"secret")
    with pytest.raises(PermissionError, match="files on this draft changed"):
        _attempt(mode, store, _settings(sink.port), did, body)
    assert sink.messages == [] and sink.connections == []
    assert store.list_sent_messages() == []
    assert store.get_draft(did)["state"] == ("DRAFT" if mode == "compose" else "PENDING")


@pytest.mark.parametrize("mode", ["compose", "detail"])
@pytest.mark.parametrize("mutation", ["added", "removed", "renamed", "content"])
def test_files_changed_after_the_confirm_are_refused(store, sink, mode, mutation):
    body = "hello"
    did = _make_draft(store, mode, body)
    f = store.add_draft_attachment(did, "a.txt", b"one")
    info = _info(store, did, body, mode)
    if mutation == "added":
        store.add_draft_attachment(did, "late.txt", b"two")
    elif mutation == "removed":
        assert store.remove_draft_attachment(did, f.id) is True
    elif mutation == "renamed":
        assert store.rename_draft_attachment(did, f.id, "renamed.txt") is True
    else:
        store.conn.execute(
            "UPDATE draft_attachments SET content=? WHERE id=?", (b"tampered", f.id)
        )
        store.conn.commit()
    expected = "damaged" if mutation == "content" else "files on this draft changed"
    with pytest.raises(PermissionError, match=expected):
        _attempt(mode, store, _settings(sink.port), did, body, expect_files=info.files)
    assert sink.messages == [] and sink.connections == []
    assert store.list_sent_messages() == []
    assert store.get_draft(did)["state"] == ("DRAFT" if mode == "compose" else "PENDING")


def test_held_file_refused_in_confirm_and_outbox_then_sent_after_allow(store, sink):
    body = "hello"
    did = _make_draft(store, "compose", body, author="agent:bot")
    held = store.add_draft_attachment(did, "bot.txt", b"bot bytes", added_by="agent:bot")
    info = _info(store, did, body, "compose", author="agent:bot")
    with pytest.raises(PermissionError, match="not allowed yet"):
        presend.confirmed_files(store, did, info.files)
    with pytest.raises(PermissionError, match="not allowed yet"):
        transmit_and_record(
            store, _settings(sink.port), smtp_cfg=_smtp_cfg(sink.port),
            secret=SecretStr("pw"), from_addr=ME, to_addr="bob@example.test",
            subject="Subject", body=body, origin="ui_compose", site_id="main",
            draft_id=did, files=(OutFile(held.name, held.sha256, b"bot bytes"),),
        )
    assert sink.messages == [] and sink.connections == []
    assert store.list_sent_messages() == []

    assert store.allow_draft_attachment(did, held.id, held.sha256) is True
    info2 = _info(store, did, body, "compose", author="agent:bot")
    _attempt(
        "compose", store, _settings(sink.port), did, body,
        expect_files=info2.files, author="agent:bot",
    )
    assert len(sink.messages) == 1


@pytest.mark.parametrize("mode", ["compose", "detail"])
def test_unchanged_files_reach_do_send_with_the_same_names_and_bytes(
    store, monkeypatch, mode
):
    body = "hello"
    did = _make_draft(store, mode, body)
    store.add_draft_attachment(did, "a.txt", b"one")
    store.add_draft_attachment(did, "b.pdf", b"two")
    info = _info(store, did, body, mode)
    captured: list = []

    def fake_do_send(*a, **k):
        captured.append(k.get("files"))
        return 1

    if mode == "compose":
        monkeypatch.setattr(compose, "_do_send", fake_do_send)
    else:
        monkeypatch.setattr(detail, "_do_send", fake_do_send)
    _attempt(mode, store, _settings(1025), did, body, expect_files=info.files)
    files = captured[0]
    stored = store.draft_attachments_content(did)
    assert [(f.name, f.sha256, f.content) for f in files] == [
        (m.name, m.sha256, c) for m, c in stored
    ]


@pytest.mark.parametrize("mode", ["compose", "detail"])
def test_end_to_end_files_go_out_and_are_recorded(store, sink, mode):
    body = "hello"
    did = _make_draft(store, mode, body)
    store.add_draft_attachment(did, "見積書.pdf", b"PDF content")
    store.add_draft_attachment(did, "note.txt", b"second file")
    info = _info(store, did, body, mode)
    settings = _settings(sink.port)
    rec = _attempt(mode, store, settings, did, body, expect_files=info.files)
    if mode == "compose":
        compose.mark_manual_sent(store, did)
    else:
        detail.mark_sent(store, did, body, "bob@example.test")
    assert rec and len(sink.messages) == 1
    msg = _parse(sink.messages[0]["data"])
    stored = store.draft_attachments_content(did)
    assert [
        (p.get_filename(), p.get_payload(decode=True)) for p in _attachments(msg)
    ] == [(m.name, c) for m, c in stored]
    row = store.get_sent_message(rec)
    saved = json.loads(row["files_json"])
    assert [(x["name"], x["size"], x["sha256"]) for x in saved] == [
        (m.name, m.size, m.sha256) for m, _ in stored
    ]
    approvals = [
        json.loads(r["detail_json"])
        for r in store.conn.execute(
            "SELECT detail_json FROM audit_log WHERE event='approval' ORDER BY id"
        ).fetchall()
    ]
    with_files = [d for d in approvals if d.get("files")]
    assert with_files
    assert with_files[-1]["files"] == [
        {"sha256": m.sha256, "size": m.size} for m, _ in stored
    ]


def test_outbox_detail_shows_sent_file_names_and_sizes(store):
    from nicegui import ui

    from mailforge.ui.pages import outbox as outbox_page

    rid = store.begin_send_record(
        ME, "bob@example.test", "Subject", "Body", origin="ui_compose", site_id="main",
        files_json=json.dumps([
            {"name": "見積書.pdf", "size": 2048, "sha256": "a" * 64},
            {"name": "note.txt", "size": 12, "sha256": "b" * 64},
        ], ensure_ascii=False),
    )
    store.finish_send_record(rid, "SENT")
    with ui.column() as container:
        outbox_page.render_detail(store, _settings(1025), "sent", rid)
    text = "\n".join(
        str(getattr(e, "_text", "") or "")
        for e in container.descendants()
    )
    assert "Files" in text
    assert "見積書.pdf (2.0 KB)" in text
    assert "note.txt (12 B)" in text


def test_simulated_file_page_tests_pass_in_their_own_process(tmp_path):
    here = Path(__file__).resolve().parent / "_sim_draft_files.py"
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--basetemp",
         str(tmp_path / "sim"), str(here)],
        capture_output=True, text=True, timeout=300, cwd=str(here.parent),
    )
    assert out.returncode == 0, out.stdout[-3000:] + out.stderr[-1000:]
    assert " passed" in out.stdout and "failed" not in out.stdout


def test_a_name_that_would_not_arrive_is_refused_and_named():
    from mailforge.mail import smtp_sender

    msg = smtp_sender._build_message("me@example.test", "you@example.test", "s", "b", None, None,
                                     attachments=[OutFile("<report>", "", b"x")])
    with pytest.raises(RuntimeError, match="<report>.*Nothing was sent"):
        smtp_sender._check_built(msg.as_bytes(), [OutFile("<report>", "", b"x")])
