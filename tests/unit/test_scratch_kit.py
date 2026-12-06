"""The tester kit: fake IMAP, SMTP sink and the one-command scratch instance."""

from __future__ import annotations

import json
import smtplib
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from email.message import EmailMessage
from pathlib import Path

import pytest
from imap_tools import AND, MailBox, MailMessageFlags

from fakes.imap_fake import FakeImap, make_self_signed, raw_mail
from fakes.smtp_sink import SmtpSink

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "scratch-instance.py"


def test_smtp_sink_records(tmp_path):
    log = tmp_path / "sink.jsonl"
    with SmtpSink(log_path=log) as sink:
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = "a@example.test", "b@example.test", "Hello"
        msg["Message-ID"] = "<x@example.test>"
        msg.set_content("body text")
        with smtplib.SMTP("127.0.0.1", sink.port, timeout=5) as c:
            c.ehlo()
            c.login("a@example.test", "pw")
            c.send_message(msg)
    assert len(sink.connections) == 1 and sink.connections[0]["messages"] == 1
    got = sink.messages[0]
    assert got["mail_from"] == "a@example.test" and got["rcpt_to"] == ["b@example.test"]
    assert got["auth_user"] == "a@example.test" and got["subject"] == "Hello"
    assert b"body text" in got["data"]
    line = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    assert line["subject"] == "Hello" and "data" not in line and "pw" not in log.read_text(encoding="utf-8")


def test_smtp_sink_logs_every_connection(tmp_path):
    """A tester outside the process proves 'nothing connected' from this file."""
    import socket

    conns = tmp_path / "conns.log"
    with SmtpSink(connections_log=conns) as sink:
        assert conns.exists() and conns.read_text(encoding="utf-8") == ""
        with socket.create_connection(("127.0.0.1", sink.port), timeout=5) as s:
            s.recv(100)  # the greeting; no message follows
        for _ in range(50):
            if conns.read_text(encoding="utf-8"):
                break
            time.sleep(0.02)
    lines = conns.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["event"] == "connect"


@pytest.fixture()
def imap_tls(tmp_path):
    cert, key = make_self_signed(tmp_path / "tls")
    ctx = ssl.create_default_context(cafile=str(cert))  # the real, verifying client
    with FakeImap({"me@example.test": "pw"}, certfile=cert, keyfile=key) as srv:
        srv.add_message("INBOX", raw_mail(subject="one", sender="s@example.test", body="hello",
                                          msgid="<1@example.test>"))
        srv.add_message("INBOX", raw_mail(subject="two", sender="s@example.test", body="hi",
                                          msgid="<2@example.test>", attachments=("a.pdf",)))
        yield srv, ctx


def test_imap_fake_speaks_what_imap_tools_needs(imap_tls):
    srv, ctx = imap_tls
    with MailBox("127.0.0.1", srv.port, ssl_context=ctx) as mb:
        mb.login("me@example.test", "pw")
        names = [f.name for f in mb.folder.list()]
        assert {"INBOX", "Sent", "Trash"} <= set(names)
        mb.folder.set("INBOX")
        assert mb.uids() == ["1", "2"]
        msgs = list(mb.fetch(mark_seen=False))
        assert [m.subject for m in msgs] == ["one", "two"]
        assert msgs[1].attachments[0].filename == "a.pdf"
        assert srv.flags_of("INBOX", 1) == set()  # PEEK did not mark it read
        assert [m.uid for m in mb.fetch(AND(seen=False), headers_only=True, mark_seen=False)] == ["1", "2"]
        mb.flag(["1"], MailMessageFlags.SEEN, True)
        assert srv.flags_of("INBOX", 1) == {r"\Seen"}
        assert mb.uids(AND(seen=False)) == ["2"]
        # UID MOVE: gone from INBOX, present (new uid) in Trash
        mb.move(["2"], "Trash")
        assert srv.uids("INBOX") == [1] and srv.uids("Trash") == [1]
        mb.append(b"From: me@example.test\r\nSubject: sent\r\n\r\nx\r\n", "Sent")
        assert len(srv.uids("Sent")) == 1
        assert mb.client.noop()[0] == "OK"
    cmds = " ".join(srv.commands)
    assert "UID MOVE" in cmds and "pw" not in cmds  # passwords are never recorded


def test_imap_fake_refuses_bad_login_and_plain_clients_cannot_skip_tls(imap_tls):
    srv, ctx = imap_tls
    with pytest.raises(Exception, match="AUTHENTICATIONFAILED|invalid"):
        with MailBox("127.0.0.1", srv.port, ssl_context=ctx) as mb:
            mb.login("me@example.test", "wrong")
    # a client that does not trust the certificate is refused, as in production
    with pytest.raises(ssl.SSLError):
        MailBox("127.0.0.1", srv.port, ssl_context=ssl.create_default_context())


def _get(url: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def test_scratch_instance_starts(tmp_path):
    home = tmp_path / "mf-home"
    base = [sys.executable, str(SCRIPT)]
    out = subprocess.run([*base, "start", "--home", str(home)], capture_output=True, text=True,
                         timeout=120)
    try:
        assert out.returncode == 0, out.stderr + out.stdout
        info = json.loads((home / "scratch.json").read_text(encoding="utf-8"))
        for needle in ("UI ", "launcher key", "API base", "sink log", info["launcher_key_file"]):
            assert needle in out.stdout
        # up, with the fake mailbox added and its mail fetched over verified TLS
        health = {}
        for _ in range(60):
            code, body = _get(info["ui_url"] + "/healthz")
            health = json.loads(body)
            if health.get("accounts", {}).get("scratch", {}).get("healthy"):
                break
            time.sleep(0.5)
        assert health["accounts"]["scratch"]["healthy"], health
        assert "UID FETCH" in (home / "imap-commands.log").read_text(encoding="utf-8")
        # the agent API is mounted; an agent call mints no browser session cookie
        # (the session layer exists only in a running instance, not in-process tests)
        assert info["api_base"] == info["ui_url"] + "/api/v1"
        req = urllib.request.Request(info["api_base"] + "/mailboxes")
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(req, timeout=5)
        assert err.value.code == 401 and json.loads(err.value.read())["ok"] is False
        assert err.value.headers.get("Set-Cookie") is None, err.value.headers
        # a refused browser-origin call mints none either (the host guard answers it)
        req = urllib.request.Request(info["api_base"] + "/mailboxes",
                                     headers={"Origin": "http://evil.example"})
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(req, timeout=5)
        assert err.value.code == 403 and err.value.headers.get("Set-Cookie") is None, err.value.headers
        with urllib.request.urlopen(info["ui_url"] + "/healthz", timeout=5) as r:
            assert r.headers.get("Set-Cookie")  # the UI's own responses still carry it
        # the sign-in URL works once and leads to the mail list
        url = subprocess.run([*base, "url", "--home", str(home)], capture_output=True,
                             text=True, timeout=30).stdout.strip()
        assert url.startswith(info["ui_url"] + "/launch?k=")
        # the service log never holds a sign-in token (defect 1 of 0.9.0.dev1)
        log = (home / "instance.log").read_text(encoding="utf-8")
        assert "token=" not in log and "?k=" not in log
        assert "mailforge open" in log
    finally:
        stop = subprocess.run([*base, "stop", "--home", str(home)], capture_output=True,
                              text=True, timeout=30)
    assert "stopped" in stop.stdout
    with pytest.raises(OSError):
        _get(info["ui_url"] + "/healthz")


def test_scratch_instance_refuses_to_wipe_a_foreign_directory(tmp_path):
    foreign = tmp_path / "precious"
    foreign.mkdir()
    (foreign / "keep.txt").write_text("mine", encoding="utf-8")
    out = subprocess.run([sys.executable, str(SCRIPT), "start", "--home", str(foreign)],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 2 and (foreign / "keep.txt").read_text(encoding="utf-8") == "mine"


def _wait_healthy(info: dict) -> dict:
    health: dict = {}
    for _ in range(80):
        try:
            _code, body = _get(info["ui_url"] + "/healthz")
            health = json.loads(body)
        except OSError:
            health = {}
        if health.get("accounts", {}).get("scratch", {}).get("healthy"):
            break
        time.sleep(0.5)
    return health


def test_scratch_instance_keep_reuses_the_home(tmp_path):
    """A restart with --keep keeps what a tester changed; without it the home is wiped."""
    home = tmp_path / "mf-home"
    base = [sys.executable, str(SCRIPT)]
    started = subprocess.run([*base, "start", "--home", str(home)], capture_output=True,
                             text=True, timeout=120)
    assert started.returncode == 0, started.stderr + started.stdout
    sentinel = home / "data" / "tester-was-here.txt"
    try:
        sentinel.write_text("kept?", encoding="utf-8")
        subprocess.run([*base, "stop", "--home", str(home)], capture_output=True, text=True, timeout=30)
        again = subprocess.run([*base, "start", "--home", str(home), "--keep"], capture_output=True,
                               text=True, timeout=120)
        assert again.returncode == 0, again.stderr + again.stdout
        assert sentinel.read_text(encoding="utf-8") == "kept?"  # the home was reused
        info = json.loads((home / "scratch.json").read_text(encoding="utf-8"))
        # the fixture servers came back on new ports and the kept mailbox follows them
        assert _wait_healthy(info)["accounts"]["scratch"]["healthy"]
        subprocess.run([*base, "stop", "--home", str(home)], capture_output=True, text=True, timeout=30)
        plain = subprocess.run([*base, "start", "--home", str(home)], capture_output=True,
                               text=True, timeout=120)
        assert plain.returncode == 0, plain.stderr + plain.stdout
        assert not sentinel.exists()  # without --keep every start is a fresh fixture
    finally:
        subprocess.run([*base, "stop", "--home", str(home)], capture_output=True, text=True, timeout=30)
