"""Server actions, sending and exports: only the recorded mail, only once, and said honestly."""

from __future__ import annotations

import csv
import io
import socketserver
import threading
import types
import zipfile

import pytest
from _fake_imap import FakeServer, raw_mail
from pydantic import SecretStr

from mailforge.config import IMAPAccount, Settings, SMTPAccount
from mailforge.db.store import open_store
from mailforge.mail import folders, imap_listener, retention, server_delete, smtp_sender
from mailforge.mail.outbox import transmit_and_record
from mailforge.triage import actions, taxes

ACCOUNT = IMAPAccount(name="a", host="h", username="me@example.com", auth_method="password")


class Server(FakeServer):
    """FakeServer with a UIDVALIDITY and a MOVE whose answer can get lost."""

    uidvalidity = 7
    lose_answer = False

    def mailbox(self):
        box = super().mailbox()
        real = box.client.uid

        def uid(command, *args):
            if command.upper() == "MOVE" and "," in args[0]:
                for one in args[0].split(","):
                    real(command, one, args[1])
                return "OK", [b""]
            out = real(command, *args)
            if self.lose_answer:
                self.lose_answer = False
                raise TimeoutError("timed out")
            return out

        box.client.uid = uid
        box.client.response = lambda _code: ("OK", [str(self.uidvalidity).encode()])
        return box


@pytest.fixture
def env(tmp_path, monkeypatch):
    store = open_store(tmp_path / "s.db")
    account_id = store.upsert_account("a", "imap", "h", 993, "me@example.com", "main")
    store.set_mailbox_cursor(account_id, "INBOX", 500)
    store.set_mailbox_uidvalidity(account_id, "INBOX", 7)
    server = Server()
    settings = Settings(imap_accounts=[ACCOUNT])
    for module in (server_delete, folders):
        monkeypatch.setattr(module, "open_mailbox", lambda *_a, **_k: server.mailbox())
        monkeypatch.setattr(module, "_login", lambda *_a: None)

    def add(msgid="<m@x>", **over):
        uid = server.add("INBOX", raw_mail(subject="s", sender="a@b.test", body="b", msgid=msgid or "<x>")
                         .replace(b"" if msgid else b"Message-ID: <x>\n", b""))
        row = dict(account_id=account_id, folder="INBOX", uid=uid, message_id=msgid, thread_id="t",
                   from_addr="a@b.test", from_name="A", to_addrs="me@example.com", cc_addrs="",
                   subject="s", received_at="2026-06-01T10:00:00+00:00", raw_html=None,
                   sanitized_text="b", has_attachments=0, link_count=0)
        return store.insert_message(**{**row, **over})

    yield types.SimpleNamespace(store=store, server=server, settings=settings, add=add,
                                account_id=account_id)
    store.close()


# ------------------------------------------------------------------- delete
def test_nothing_is_deleted_after_the_server_renumbered_the_folder(env):
    pk = env.add()
    env.server.uidvalidity = 8
    report = retention.purge_now(env.store, env.settings, [pk])
    assert report.server_deleted == 0 and "renumbered" in report.errors[0]
    assert len(env.server.boxes["INBOX"]) == 1
    assert env.store.server_retry_ids() == []  # trying again cannot help


def test_mail_without_a_message_id_needs_a_confirmed_uidvalidity(env):
    sure = env.add(msgid=None)
    assert retention.purge_now(env.store, env.settings, [sure]).server_deleted == 1
    unsure = env.add(msgid=None)
    env.store.conn.execute("UPDATE mailbox_cursors SET uidvalidity=NULL")
    env.store.conn.commit()
    assert retention.purge_now(env.store, env.settings, [unsure]).server_deleted == 0
    assert len(env.server.boxes["INBOX"]) == 1


def test_attachment_files_go_before_the_rows_that_locate_them(env, tmp_path, monkeypatch):
    pk = env.add()
    path = tmp_path / "f.pdf"
    path.write_bytes(b"x")
    env.store.add_attachment(pk, "f.pdf", "application/pdf", 1, str(path))

    def killed(_ids):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(env.store, "purge_messages", killed)
        with pytest.raises(KeyboardInterrupt):
            retention.purge_now(env.store, env.settings, [pk])
    assert not path.exists()


@pytest.mark.parametrize("way_back", ["notspam", "archive"])
def test_a_second_delete_starts_a_new_holding_period(env, way_back):
    pk = env.add()
    actions.apply(env.store, "delete", [pk])
    env.store.conn.execute("UPDATE messages SET trashed_at='2026-01-01T00:00:00+00:00'")
    env.store.conn.commit()
    actions.apply(env.store, way_back, [pk])
    actions.apply(env.store, "delete", [pk])
    assert pk not in env.store.trash_due_ids(retention_days=60)


# -------------------------------------------------------------------- moves
def _run_move(env, pk):
    env.store.queue_server_move(pk, "receipts", delay_s=0)
    return folders.process_moves(env.store, env.settings)


def test_a_move_whose_answer_was_lost_is_finished_not_failed(env):
    pk = env.add()
    env.server.lose_answer = True
    assert _run_move(env, pk) == {"done": 0, "failed": 1}
    assert folders.process_moves(env.store, env.settings) == {"done": 1, "failed": 0}
    row = env.store.get_message(pk)
    assert row["folder"] == "Receipts" and row["uid"] in env.server.boxes["Receipts"]


def test_a_first_try_never_adopts_a_lookalike_in_the_destination(env):
    pk = env.add()
    env.server.boxes["INBOX"].clear()
    env.server.boxes["Receipts"], env.server.next_uid["Receipts"] = {}, 1
    env.server.add("Receipts", raw_mail(subject="x", sender="e@evil.test", body="b", msgid="<m@x>"))
    assert _run_move(env, pk) == {"done": 0, "failed": 1}
    assert env.store.get_message(pk)["folder"] == "INBOX"


def test_no_move_after_the_server_renumbered_the_folder(env):
    pk = env.add()
    env.server.uidvalidity = 8
    assert _run_move(env, pk) == {"done": 0, "failed": 1}
    assert "MOVE" not in env.server.commands()


def test_one_hostile_mail_does_not_stop_the_trash_scan(env):
    env.server.add("Trash", b"From: a@b.test\nSubject: =?utf-8?b?abcde?=\n"
                            b"Content-Type: text/plain; charset=undefined\n\nx")
    env.server.add("Trash", raw_mail(subject="Your receipt from Shop", sender="shop@shop.test",
                                     body="Receipt. Total paid $12.00", msgid="<r@x>"))
    report = folders.scan_trash(env.store, ACCOUNT)
    assert report.error == "" and report.total == 2
    assert [f.message_id for f in report.finds] == ["<r@x>"]


# --------------------------------------------------------------------- send
class _Smtp(socketserver.StreamRequestHandler):
    def handle(self):
        def say(line):
            self.wfile.write(line + b"\r\n")

        say(b"220 x")
        while line := self.rfile.readline():
            verb = line.split()[0].upper()
            if verb == b"EHLO":
                say(b"250-x\r\n250 AUTH PLAIN")
            elif verb == b"AUTH":
                say(b"235 ok")
            elif verb == b"RCPT":
                say(b"550 no such user" if b"gone@" in line else b"250 ok")
            elif verb == b"DATA":
                say(b"354 go")
                data = b""
                while not data.endswith(b"\r\n.\r\n"):
                    data += self.rfile.readline()
                self.server.got.append(data)
                if self.server.mode == "drop":
                    return
                say(b"554 refused" if self.server.mode == "refuse" else b"250 ok")
            else:
                say(b"250 ok")


@pytest.fixture
def send(env):
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Smtp)
    server.daemon_threads, server.got, server.mode = True, [], "ok"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    cfg = SMTPAccount(host="127.0.0.1", port=server.server_address[1], username="me@example.com",
                      starttls=False)

    def go(mode="ok", **over):
        server.mode = mode
        args = dict(smtp_cfg=cfg, secret=SecretStr("pw"), from_addr="me@example.com",
                    to_addr="you@y.test", subject="s", body="b", append_to_sent_folder=False)
        try:
            transmit_and_record(env.store, env.settings, **{**args, **over})
        except Exception as e:  # noqa: BLE001
            go.error = e
        return env.store.conn.execute("SELECT * FROM sent_messages ORDER BY id DESC").fetchone()

    go.got = server.got
    yield go
    server.shutdown()
    server.server_close()


def test_no_answer_after_the_text_is_unknown_and_a_refusal_is_failed(send):
    assert send("drop")["outcome"] == "UNKNOWN"
    assert len(send.got) == 1  # sent once, never again on its own
    assert send("refuse")["outcome"] == "FAILED"


def test_a_partly_refused_mail_names_who_did_not_get_it(send):
    row = send(to_addr="you@y.test, gone@y.test")
    assert row["outcome"] == "SENT" and "gone@y.test" in row["error_text"]
    assert "you@y.test" not in row["error_text"]


def _build(**over):
    args = dict(from_addr="me@example.com", to_addr="you@y.test", subject="s", body="b",
                in_reply_to=None, references=None)
    return smtp_sender._build_message(**{**args, **over}).as_bytes()


LONG_ID = "<" + "A" * 80 + "@namprd13.prod.outlook.test>"


@pytest.mark.parametrize("header, want", [
    ("\r\n <abc@x.test>", b"<abc@x.test>"),        # long ids arrive folded
    (LONG_ID, LONG_ID.encode()),                    # and must not be encoded
    ("<a@x>\r\nBcc: victim@v.test", b"<a@x>"),
])
def test_a_reply_threads_on_whatever_id_the_mail_had(header, want):
    raw = _build(in_reply_to=header, references=header)
    assert b"\nIn-Reply-To: " + want + b"\n" in raw
    assert b"\nReferences: " + want + b"\n" in raw
    assert b"Bcc" not in raw


def test_an_unusable_id_is_left_out():
    for bad in ("<\udcff@x>", "no brackets"):
        assert b"In-Reply-To" not in _build(in_reply_to=bad)


def test_the_message_id_does_not_name_this_computer_and_there_is_a_date():
    import socket

    raw = _build()
    assert b"@example.com>" in raw and socket.getfqdn().encode() not in raw
    assert b"\nDate: " in raw


@pytest.mark.parametrize("field", ["subject", "to_addr", "from_addr"])
def test_line_breaks_in_our_own_headers_are_refused(field):
    with pytest.raises(ValueError):
        _build(**{field: "a@b.test\r\nBcc: victim@v.test"})


# ------------------------------------------------------------------ exports
def _tagged(env, **over):
    pk = env.add(**over)
    env.store.set_user_tag(pk, "receipt", True)
    return pk


def test_no_csv_cell_starts_a_formula(env):
    env.server.add("INBOX", b"")
    pk = _tagged(env)
    env.store.conn.execute(
        "UPDATE messages SET message_id=?, subject=? WHERE id=?",
        ("=cmd|'/c calc'!A0", "\uff1dHYPERLINK(1)", pk))
    rows = list(csv.reader(io.StringIO(taxes.to_csv(taxes.tax_year(env.store, 2026)))))
    assert rows[1][8].startswith("'=") and rows[1][7].startswith("'")


def test_the_zip_survives_hostile_headers_and_keeps_same_named_files(env, tmp_path):
    pk = _tagged(env, message_id="<a@x>\r\nX: y\udcff".encode("utf-8", "replace").decode(),
                 from_addr="a\r\nb@c.test", to_addrs=",".join(["=?x?q?", "<<>>"]))
    for i, ctype in enumerate(("application/pdf", "message/rfc822", "multipart/mixed")):
        path = tmp_path / f"{i}.pdf"
        path.write_bytes(b"file %d" % i)
        env.store.add_attachment(pk, "invoice.pdf", ctype, 6, str(path))
    data = taxes.to_zip(env.store, taxes.tax_year(env.store, 2026))
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = [n for n in z.namelist() if n.startswith("attachments/")]
        assert len({n.lower() for n in names}) == 3
        assert {z.read(n) for n in names} == {b"file 0", b"file 1", b"file 2"}
        assert any(n.endswith(".eml") for n in z.namelist())


def test_open_mailbox_uses_the_tolerant_parser(monkeypatch):
    monkeypatch.setattr(imap_listener, "MailBox", lambda *_a, **_k: types.SimpleNamespace())
    assert imap_listener.open_mailbox("h", 993).email_message_class is imap_listener.TolerantMailMessage
