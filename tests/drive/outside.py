"""Everything MailForge talks to, as its own process, with trouble on demand.

    python tests/drive/outside.py HOME

An IMAP server, a recording SMTP sink and a model server on loopback, each behind a gate whose
mood is read from ``HOME/trouble/<imap|smtp|model>`` at every connection:

* missing or empty: works;      * ``away``: refuses the connection;
* ``mute``: accepts, says nothing;  * ``slow``: passes a few bytes a second;
* ``garbage``: answers nonsense.

``HOME/trouble/smtp-stage`` stops the sink inside a conversation: ``greeting``, ``auth``, ``mail``,
``rcpt``, ``data``, ``text`` (it has the mail and never answers) or ``accepted`` (it answered 250;
the pause is after it). It writes ``HOME/outside.json`` (ports), ``received.jsonl`` (one line per
mail it took) and ``at-stage`` while it is stopped. Being its own process, it survives a kill of the
service, which is the point.
"""

from __future__ import annotations

import json
import secrets
import signal
import socket
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path[:0] = [str(HERE.parents[1]), str(HERE.parents[2] / "scripts")]

from _fakeai import FakeAI, describe  # noqa: E402
from fakes.imap_fake import FakeImap, make_self_signed  # noqa: E402
from fakes.smtp_sink import SmtpSink, _Handler  # noqa: E402

USER = "me@example.test"
PASSWORD = secrets.token_hex(8)  # a new one each run, on loopback only


def word(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


class Gate:
    """A TCP front whose mood can change between two connections."""

    def __init__(self, target: int, mood: Path) -> None:
        self.target, self.mood = target, mood
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            client, _ = self.sock.accept()
            threading.Thread(target=self._one, args=(client,), daemon=True).start()

    def _one(self, client: socket.socket) -> None:
        mood = word(self.mood)
        if mood == "away":  # as close to "connection refused" as an open port gets
            client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\0\0\0\0\0\0\0")
            client.close()
            return
        if mood == "mute":
            while word(self.mood) == "mute":
                time.sleep(0.2)
            client.close()
            return
        if mood == "garbage":
            try:
                client.sendall(b"\x00\xff<<< not what you expected >>>\r\n" * 50)
                time.sleep(0.3)
            except OSError:
                pass
            client.close()
            return
        try:
            up = socket.create_connection(("127.0.0.1", self.target))
        except OSError:
            client.close()
            return
        threading.Thread(target=self._pump, args=(client, up), daemon=True).start()
        self._pump(up, client)

    def _pump(self, a: socket.socket, b: socket.socket) -> None:
        try:
            while data := a.recv(65536):
                if word(self.mood) == "away":
                    break
                if word(self.mood) == "slow":
                    for i in range(0, len(data), 40):
                        b.sendall(data[i:i + 40])
                        time.sleep(0.5)
                else:
                    b.sendall(data)
        except OSError:
            pass
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def staged(home: Path) -> type[_Handler]:
    """A sink that stands still where ``trouble/smtp-stage`` says."""
    stages = {"220": "greeting", "235": "auth"}

    class Staged(_Handler):
        said_ok = 0

        def _stop_at(self, stage: str) -> None:
            if word(home / "trouble/smtp-stage") != stage:
                return
            (home / "at-stage").write_text(stage, encoding="utf-8")
            while word(home / "trouble/smtp-stage") == stage:
                time.sleep(0.05)
            (home / "at-stage").unlink(missing_ok=True)

        def _w(self, line: str) -> None:
            code = line[:3]
            stage = stages.get(code) or {"354 end with <CRLF>.<CRLF>": "data", "250 ok queued": "text"}.get(line)
            if line == "250 ok":
                self.said_ok += 1
                stage = "mail" if self.said_ok == 1 else "rcpt"
            if stage:
                self._stop_at(stage)
            super()._w(line)
            if line == "250 ok queued":
                self._stop_at("accepted")

    return Staged


def main(home: Path) -> None:
    (home / "trouble").mkdir(parents=True, exist_ok=True)
    cert, key = home / "tls/cert.pem", home / "tls/key.pem"
    if not cert.exists():
        make_self_signed(home / "tls")
    imap = FakeImap({USER: PASSWORD}, certfile=cert, keyfile=key)
    from fixtures.rich_mailbox import rich_messages

    for folder, raw, flags in rich_messages(USER):
        imap.add_message(folder, raw, flags)
    imap.start()
    sink = SmtpSink(log_path=home / "received.jsonl", connections_log=home / "smtp-connections.jsonl")
    sink._srv.RequestHandlerClass = staged(home)
    sink.start()
    ai = FakeAI().__enter__()

    def answer(body: dict) -> dict:
        d = describe(body)
        if d["task"] == "needs":
            return {"items": [{"id": i, "label": "reply", "confidence": 0.7, "reason": "drive"} for i in d["ids"]]}
        return {"category": "RESPOND", "priority": 3, "rationale": "drive", "should_draft": True, "reason": "drive",
                "recipient": "x@example.test", "subject": "Re: drive", "body": "Thank you, that works for me."}

    ai.answer_with(answer, home / "model-requests.jsonl")
    gates = {"imap": Gate(imap.port, home / "trouble/imap"), "smtp": Gate(sink.port, home / "trouble/smtp"),
             "model": Gate(ai._srv.server_address[1], home / "trouble/model")}
    tmp = home / "outside.json.tmp"
    tmp.write_text(json.dumps({k: g.port for k, g in gates.items()} | {"cert": str(cert), "word": PASSWORD}), encoding="utf-8")
    tmp.replace(home / "outside.json")
    inbox = home / "deliver"  # a file dropped here arrives as mail
    inbox.mkdir(exist_ok=True)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    while True:
        for f in sorted(inbox.glob("*.eml")):
            imap.add_message("INBOX", f.read_bytes(), (r"\Seen", r"\Answered") if ".answered" in f.name else ())
            f.unlink()
        time.sleep(0.2)


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
