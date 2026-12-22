"""A server that renumbers its folder, and mailbox trouble said in plain words."""

from __future__ import annotations

import ssl

import pytest
from pydantic import SecretStr

from fakes.imap_fake import FakeImap, make_self_signed, raw_mail
from mailforge.config import IMAPAccount
from mailforge.db.store import open_store
from mailforge.mail import imap_listener as L
from mailforge.mail import problems
from mailforge.mail.sync_state import SyncRegistry

USER = "me@example.test"


@pytest.fixture(scope="module")
def cert(tmp_path_factory):
    return make_self_signed(tmp_path_factory.mktemp("tls"))


@pytest.fixture
def box(cert, tmp_path, monkeypatch):
    monkeypatch.setattr(L, "tls_context", lambda: ssl.create_default_context(cafile=str(cert[0])))
    with FakeImap({USER: "pw"}, certfile=cert[0], keyfile=cert[1]) as imap, open_store(tmp_path / "r.db") as store:
        acct = IMAPAccount(name="t", site_id="main", host="127.0.0.1", port=imap.port, username=USER,
                           auth_method="password")
        lst = L.IMAPListener(acct, store, lambda _m: None, sync=SyncRegistry())
        yield imap, store, lst


def _mail(n):
    return raw_mail(subject=f"Mail {n}", sender="Sam <sam@friend.example>", to=USER, body=f"text {n}",
                    msgid=f"<m{n}@example.test>")


def _session(lst, fn):
    with L.open_mailbox("127.0.0.1", lst.account.port) as mb:
        mb.login(USER, "pw")
        mb.folder.set("INBOX")
        return fn(mb)


def _subjects(store):
    return [r["subject"] for r in store.conn.execute("SELECT subject FROM messages ORDER BY id")]


def test_a_renumbered_folder_is_repaired_and_no_new_mail_is_missed(box):
    imap, store, lst = box
    for n in range(1, 7):
        imap.add_message("INBOX", _mail(n))
    _session(lst, lambda mb: (lst._checked_ingest(mb, "INBOX", initial=True), lst._check_uidvalidity(mb, "INBOX")))
    acc = lst._account_id
    assert store.mailbox_cursor(acc, "INBOX") == 6
    keep = store.message_pk_for_uid(acc, "INBOX", 5)
    store.set_triage_state([keep], "done")

    # The server rebuilt the folder: mail 1-3 are gone, 4-6 have low numbers, 7 is new.
    imap.uidvalidity = 2
    imap.folders["INBOX"].clear()
    imap.next_uid["INBOX"] = 1
    for n in (4, 5, 7, 6):
        imap.add_message("INBOX", _mail(n))

    def reconnect(mb):
        lst._check_uidvalidity(mb, "INBOX")
        lst._checked_ingest(mb, "INBOX")

    _session(lst, reconnect)
    assert lst._uidvalidity_alert is None
    assert _subjects(store) == [f"Mail {n}" for n in (1, 2, 3, 4, 5, 6, 7)]  # nothing twice, 7 collected
    assert store.message_pk_for_uid(acc, "INBOX", 2) == keep  # found again under its new number
    assert store.get_message(keep)["triage_state"] == "done"
    assert store.mailbox_uidvalidity(acc, "INBOX") == 2
    gone = store.conn.execute("SELECT uid FROM messages WHERE subject='Mail 1'").fetchone()["uid"]
    assert gone > store.GONE_UID_BASE  # can never name another mail on the server
    imap.add_message("INBOX", _mail(8))
    _session(lst, lambda mb: lst._checked_ingest(mb, "INBOX"))
    assert _subjects(store)[-1] == "Mail 8"


def test_a_repair_that_fails_changes_nothing_and_is_tried_again(box, monkeypatch):
    imap, store, lst = box
    imap.add_message("INBOX", _mail(1))
    _session(lst, lambda mb: (lst._checked_ingest(mb, "INBOX", initial=True), lst._check_uidvalidity(mb, "INBOX")))
    imap.uidvalidity = 9
    real = store.renumber_folder

    def boom(*_a):
        raise OSError("lost connection")

    monkeypatch.setattr(store, "renumber_folder", boom)
    _session(lst, lambda mb: lst._check_uidvalidity(mb, "INBOX"))
    assert lst._uidvalidity_alert and store.mailbox_uidvalidity(lst._account_id, "INBOX") == 1
    # and a whole connection in that state collects nothing (it would collect everything twice)
    monkeypatch.setattr(L, "get_imap_secret", lambda _n: SecretStr("pw"))
    imap.folders["INBOX"][0].uid = 50
    with pytest.raises(RuntimeError, match="UIDVALIDITY"):
        lst._connected_loop()
    assert _subjects(store) == ["Mail 1"]
    monkeypatch.setattr(store, "renumber_folder", real)
    _session(lst, lambda mb: lst._check_uidvalidity(mb, "INBOX"))
    assert lst._uidvalidity_alert is None and store.mailbox_uidvalidity(lst._account_id, "INBOX") == 9


def test_a_queued_move_never_names_another_mail_after_a_renumber(box):
    _imap, store, lst = box
    acc = lst._account_id
    mids = [store.insert_message(account_id=acc, folder="INBOX", uid=u, message_id=i, thread_id="t", from_addr="a@b.example",
                                 from_name="", to_addrs="", cc_addrs="", subject=str(u), received_at="2026-12-01T00:00:00+00:00",
                                 raw_html=None, sanitized_text="x", has_attachments=0, link_count=0)
            for u, i in ((1, "<a@x>"), (2, None))]
    for m in mids:
        store.queue_server_move(m, "receipts", delay_s=0, reason="t")
    store.renumber_folder(acc, "INBOX", {2: "<a@x>", 3: "<new@x>"})
    moves = {r["message_id"]: r["from_uid"] for r in store.conn.execute("SELECT * FROM server_moves")}
    assert moves[mids[0]] == 2 and moves[mids[1]] > store.GONE_UID_BASE


# ------------------------------------------------------------------ plain words
@pytest.mark.parametrize("raw,kind", [
    ("_ssl.c:1015: The handshake operation timed out", "unreachable"),
    ("[Errno -3] Temporary failure in name resolution", "unreachable"),
    ("socket error: EOF", "unreachable"),
    ("command: LOGIN => NO [AUTHENTICATIONFAILED] Invalid credentials", "refused"),
    ("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed", "certificate"),
    (problems.LOCKED, "locked"), (problems.MISSING, "missing"),
    ("something nobody foresaw", "other"),
])
def test_server_errors_read_as_plain_words(raw, kind):
    p = problems.explain(raw)
    assert p.kind == kind and p.what and p.next
    assert "ssl" not in (p.what + p.next).lower() and "errno" not in (p.what + p.next).lower()


def test_connection_refused_is_not_a_refused_password():
    assert problems.explain("[Errno 111] Connection refused").kind == "unreachable"


def test_a_locked_store_is_looked_at_again_soon(box, monkeypatch):
    _imap, _store, lst = box
    waits = []
    monkeypatch.setattr(L, "get_imap_secret", lambda _n: None)
    monkeypatch.setattr(L, "store_locked", lambda _k, _a: True)

    def wait(seconds):
        waits.append(seconds)
        if len(waits) >= 9:
            lst._stop.set()

    monkeypatch.setattr(lst._wake, "wait", wait)
    lst.run()
    assert max(waits) <= L.CREDENTIAL_RETRY_S
    assert problems.explain(lst.sync.get("t").last_error).kind == "locked"
