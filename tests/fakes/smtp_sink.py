"""A recording SMTP sink on loopback: accepts every message, delivers nothing.

    with SmtpSink() as sink:
        ... a client sends to 127.0.0.1:sink.port ...
        sink.messages[0]["rcpt_to"], sink.messages[0]["data"]
        sink.connections            # one entry per TCP connection

Plain text only (no STARTTLS): MailForge accepts a plaintext relay on loopback
when the account has STARTTLS switched off. AUTH PLAIN and AUTH LOGIN are
advertised and always succeed; the user name is recorded, the password never.
Mail to ``nobody@...`` is refused with 550.
Optionally appends one JSON line per message to ``log_path`` (headers and sizes
only, no body), and one line per TCP connection to ``connections_log``.
"""

from __future__ import annotations

import base64
import json
import socketserver
import threading
from email import message_from_bytes
from pathlib import Path


class _Handler(socketserver.StreamRequestHandler):
    def _w(self, line: str):
        self.wfile.write(line.encode() + b"\r\n")
        self.wfile.flush()

    def handle(self):
        sink = self.server.owner
        conn = {"commands": 0, "auth_user": None, "messages": 0}
        sink.connections.append(conn)
        sink._note_connection()
        mail_from, rcpt = None, []
        self._w("220 sink ESMTP ready")
        while True:
            line = self.rfile.readline()
            if not line:
                return
            text = line.decode("utf-8", "replace").rstrip("\r\n")
            conn["commands"] += 1
            verb = text.split(" ", 1)[0].upper()
            if verb in ("EHLO", "HELO"):
                self._w("250-sink")
                self._w("250-8BITMIME")
                self._w("250 AUTH PLAIN LOGIN")
            elif verb == "AUTH":
                parts = text.split()
                mech = parts[1].upper() if len(parts) > 1 else ""
                if mech == "PLAIN":
                    blob = parts[2] if len(parts) > 2 else None
                    if blob is None:
                        self._w("334 ")
                        blob = self.rfile.readline().decode().strip()
                    try:
                        conn["auth_user"] = base64.b64decode(blob).split(b"\0")[1].decode()
                    except Exception:  # noqa: BLE001
                        conn["auth_user"] = "?"
                elif mech == "LOGIN":
                    self._w("334 " + base64.b64encode(b"Username:").decode())
                    conn["auth_user"] = base64.b64decode(self.rfile.readline().strip()).decode()
                    self._w("334 " + base64.b64encode(b"Password:").decode())
                    self.rfile.readline()
                self._w("235 2.7.0 accepted")
            elif verb == "MAIL":
                mail_from = text.split(":", 1)[1].strip().split()[0].strip("<>")
                rcpt = []
                self._w("250 ok")
            elif verb == "RCPT":
                address = text.split(":", 1)[1].strip().split()[0].strip("<>")
                if address.startswith("nobody@"):  # to see what a refused mail looks like
                    self._w("550 5.1.1 no such mailbox here")
                    continue
                rcpt.append(address)
                self._w("250 ok")
            elif verb == "DATA":
                self._w("354 end with <CRLF>.<CRLF>")
                chunks = []
                while True:
                    ln = self.rfile.readline()
                    if not ln or ln in (b".\r\n", b".\n"):
                        break
                    chunks.append(ln[1:] if ln.startswith(b"..") else ln)
                data = b"".join(chunks)
                sink._record(mail_from, rcpt, data, conn["auth_user"])
                conn["messages"] += 1
                self._w("250 ok queued")
            elif verb == "RSET":
                mail_from, rcpt = None, []
                self._w("250 ok")
            elif verb == "NOOP":
                self._w("250 ok")
            elif verb == "QUIT":
                self._w("221 bye")
                return
            else:
                self._w("502 not implemented")


class _Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


class SmtpSink:
    def __init__(self, port: int = 0, log_path=None, connections_log=None):
        self.messages: list[dict] = []
        self.connections: list[dict] = []
        self._lock = threading.Lock()
        self._log = Path(log_path) if log_path else None
        # One line per TCP connection (whether or not a message followed), so a
        # tester outside this process can prove that nothing connected at all.
        self._conn_log = Path(connections_log) if connections_log else None
        if self._conn_log is not None:
            self._conn_log.touch()
        self._srv = _Server(("127.0.0.1", port), _Handler)
        self._srv.owner = self
        self.port = self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever,
                                        kwargs={"poll_interval": 0.05}, daemon=True)

    def _record(self, mail_from, rcpt, data: bytes, auth_user):
        parsed = message_from_bytes(data)
        entry = {"mail_from": mail_from, "rcpt_to": list(rcpt), "data": data,
                 "auth_user": auth_user, "subject": parsed.get("Subject", ""),
                 "message_id": parsed.get("Message-ID", "")}
        with self._lock:
            self.messages.append(entry)
            if self._log is not None:
                line = {k: v for k, v in entry.items() if k != "data"}
                line["bytes"] = len(data)
                with open(self._log, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(line) + "\n")

    def _note_connection(self):
        if self._conn_log is None:
            return
        from datetime import datetime, timezone

        with self._lock, open(self._conn_log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"event": "connect",
                                 "at": datetime.now(timezone.utc).isoformat()}) + "\n")

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._srv.shutdown()
        self._srv.server_close()
        self._thread.join(5)

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
        return False
