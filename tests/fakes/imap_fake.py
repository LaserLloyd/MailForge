"""A small IMAP4rev1 server on a real loopback socket, for builders and testers.

Speaks the subset MailForge (through ``imap_tools``) uses: CAPABILITY, LOGIN,
LIST/LSUB, SELECT/EXAMINE, STATUS, SEARCH, FETCH, STORE, COPY, MOVE (UID forms
too), EXPUNGE, APPEND, CREATE, SUBSCRIBE, IDLE, NOOP, CLOSE, LOGOUT.

    with FakeImap(users={"me@example.test": "pw"}) as srv:
        srv.add_message("INBOX", raw_bytes)
        ... point a client at 127.0.0.1:srv.port ...

State lives in memory (folders -> messages with a UID, flags and the raw bytes),
so a STORE or MOVE a client sends is visible to the next command. Every command a
client sent is kept in ``srv.commands`` (LOGIN passwords are redacted).

TLS: pass ``certfile`` and ``keyfile`` for implicit TLS (what MailForge expects);
``make_self_signed`` writes a pair valid for 127.0.0.1 / localhost. Without them
the server speaks plain text (handy for a stdlib ``imaplib.IMAP4`` test).

Never binds a fixed port (``port=0`` picks a free one) and never listens off
loopback.
"""

from __future__ import annotations

import email
import re
import socketserver
import ssl
import subprocess
import threading
from dataclasses import dataclass, field
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path

from imap_tools.imap_utf7 import utf7_decode, utf7_encode

_TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|\(|\)|[^\s()]+')
_SPECIAL = {"sent": r"\Sent", "trash": r"\Trash", "junk": r"\Junk", "drafts": r"\Drafts",
            "archive": r"\Archive"}


def raw_mail(*, subject, sender, body="", msgid=None, to="me@example.test", date=None,
             html=None, html_only=False, attachments=(), extra_headers=()):
    """Build one RFC822 message (bytes). ``html`` adds an alternative part, or is the only
    part with ``html_only``."""
    m = EmailMessage()
    m["From"] = sender
    m["To"] = to
    m["Subject"] = subject
    if date is not None:
        m["Date"] = format_datetime(date) if hasattr(date, "isoformat") else date
    if msgid:
        m["Message-ID"] = msgid
    for k, v in extra_headers:
        m[k] = v
    if html and html_only:  # a mail with no text part: the app must convert the HTML
        m.set_content(html, subtype="html")
    else:
        m.set_content(body or "(no text)")
    if html and not html_only:
        m.add_alternative(html, subtype="html")
    for name in attachments:
        m.add_attachment(b"%PDF-1.4 sample", maintype="application", subtype="pdf", filename=name)
    return bytes(m)


def make_self_signed(directory: Path) -> tuple[Path, Path]:
    """Write ``cert.pem`` / ``key.pem`` (valid for 127.0.0.1 and localhost)."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    cert, key = directory / "cert.pem", directory / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30",
         "-keyout", str(key), "-out", str(cert), "-subj", "/CN=localhost",
         "-addext", "subjectAltName=IP:127.0.0.1,DNS:localhost"],
        check=True, capture_output=True,
    )
    key.chmod(0o600)
    return cert, key


@dataclass
class _Msg:
    uid: int
    raw: bytes
    flags: set[str] = field(default_factory=set)


def _expand(spec: str, ids: list[int]) -> list[int]:
    """Expand an IMAP sequence set (``1,3:5,7:*``) against the sorted ``ids``."""
    out: list[int] = []
    top = ids[-1] if ids else 0
    for part in spec.split(","):
        if not part:
            continue
        a, _, b = part.partition(":")
        lo = top if a == "*" else int(a)
        hi = (lo if not b else (top if b == "*" else int(b)))
        if lo > hi:
            lo, hi = hi, lo
        out.extend(i for i in ids if lo <= i <= hi)
    return sorted(set(out))


def _q(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _unq(tok: str) -> str:
    if len(tok) >= 2 and tok[0] == tok[-1] == '"':
        return re.sub(r"\\(.)", r"\1", tok[1:-1])
    return tok


def _wire(name: str) -> str:
    """A folder name as it travels: modified UTF-7, quoted."""
    return _q(utf7_encode(name).decode("ascii"))


def _name(tok: str) -> str:
    return utf7_decode(_unq(tok).encode("utf-8"))


def _searchable(raw: bytes) -> str:
    """Headers and text parts, decoded: what a server's TEXT search looks through."""
    msg = email.message_from_bytes(raw)
    found = [str(make_header(decode_header(v))) for v in msg.values()]
    for part in msg.walk():
        if part.get_content_maintype() == "text":
            found.append((part.get_payload(decode=True) or b"").decode(
                part.get_content_charset() or "utf-8", "replace"))
    return "\n".join(found).lower()


def _internaldate(raw: bytes) -> str:
    try:
        when = parsedate_to_datetime(email.message_from_bytes(raw)["Date"])
        return when.strftime("%d-%b-%Y %H:%M:%S %z")
    except (TypeError, ValueError):
        return "01-Dec-2026 10:00:00 +0000"


def _bodystructure(part) -> str:
    """Enough of BODYSTRUCTURE for a client looking for attached files."""
    if part.is_multipart():
        return "(" + "".join(map(_bodystructure, part.get_payload())) + f' "{part.get_content_subtype()}")'
    disposition = part.get_content_disposition()
    said = f'("{disposition}" NIL)' if disposition else "NIL"
    return (f'("{part.get_content_maintype()}" "{part.get_content_subtype()}" NIL NIL NIL "7bit" 1 '
            f"NIL {said} NIL)")


class _Handler(socketserver.StreamRequestHandler):
    def setup(self):
        ctx = self.server.ssl_ctx
        if ctx is not None:
            self.request = ctx.wrap_socket(self.request, server_side=True)
        super().setup()

    # -- plumbing ----------------------------------------------------------
    def _w(self, line: str | bytes):
        data = line if isinstance(line, bytes) else line.encode("utf-8")
        self.wfile.write(data + b"\r\n")
        self.wfile.flush()

    def handle(self):
        srv = self.server.owner
        srv.connections.append(self.connection)
        self.user = None
        self.folder = None
        self.readonly = False
        self._w("* OK [CAPABILITY IMAP4rev1 UIDPLUS MOVE IDLE] MailForge fake IMAP ready")
        while True:
            try:
                line = self.rfile.readline()
            except (OSError, ssl.SSLError):
                return
            if not line:
                return
            text = line.decode("utf-8", "replace").rstrip("\r\n")
            if not text.strip():
                continue
            tag, _, rest = text.partition(" ")
            cmd, _, args = rest.partition(" ")
            cmd = cmd.upper()
            srv._record(f"{tag} {cmd} " + ("<redacted>" if cmd == "LOGIN" else args))
            try:
                with srv.lock:
                    done = self._dispatch(tag, cmd, args)
            except (BrokenPipeError, ConnectionError, ssl.SSLError):
                return
            except Exception as e:  # noqa: BLE001 - a fake must answer, not crash
                self._w(f"{tag} BAD fake server error: {type(e).__name__}")
                done = False
            if done:
                return

    # -- helpers -----------------------------------------------------------
    @property
    def srv(self):
        return self.server.owner

    def _msgs(self):
        return self.srv.folders.get(self.folder, [])

    def _find_folder(self, name: str):
        name = utf7_decode(name.encode("utf-8"))
        for k in self.srv.folders:
            if k.lower() == name.lower():
                return k
        return None

    def _flags(self, m: _Msg) -> str:
        return "(" + " ".join(sorted(m.flags)) + ")"

    # -- dispatcher --------------------------------------------------------
    def _dispatch(self, tag, cmd, args) -> bool:
        toks = _TOKEN.findall(args)
        uid_mode = False
        if cmd == "UID" and toks:
            uid_mode = True
            cmd = toks[0].upper()
            args = args.split(None, 1)[1] if " " in args else ""
            toks = toks[1:]
        if cmd == "CAPABILITY":
            self._w("* CAPABILITY IMAP4rev1 UIDPLUS MOVE IDLE")
        elif cmd == "NOOP":
            pass
        elif cmd == "LOGOUT":
            self._w("* BYE bye")
            self._w(f"{tag} OK done")
            return True
        elif cmd == "LOGIN":
            user, pw = _unq(toks[0]), _unq(toks[1]) if len(toks) > 1 else ""
            if self.srv.users.get(user) != pw:
                self._w(f"{tag} NO [AUTHENTICATIONFAILED] invalid credentials")
                return False
            self.user = user
            self._w(f"{tag} OK [CAPABILITY IMAP4rev1 UIDPLUS MOVE IDLE] logged in")
            return False
        elif self.user is None:
            self._w(f"{tag} NO login first")
            return False
        elif cmd in ("LIST", "LSUB"):
            pattern = _unq(toks[1]) if len(toks) > 1 else "*"
            for name in self.srv.folders:
                if pattern in ("*", "%", "") or name.lower() == pattern.lower():
                    special = _SPECIAL.get(name.lower())
                    fl = r"\HasNoChildren" + (" " + special if special else "")
                    self._w(f'* {cmd} ({fl}) "/" {_wire(name)}')
        elif cmd in ("SELECT", "EXAMINE"):
            name = self._find_folder(_unq(toks[0]))
            if name is None:
                self._w(f"{tag} NO [NONEXISTENT] no such folder")
                return False
            self.folder, self.readonly = name, cmd == "EXAMINE"
            msgs = self._msgs()
            self._w(f"* {len(msgs)} EXISTS")
            self._w("* 0 RECENT")
            self._w(r"* FLAGS (\Answered \Flagged \Deleted \Seen \Draft)")
            self._w(r"* OK [PERMANENTFLAGS (\Answered \Flagged \Deleted \Seen \Draft \*)] ok")
            self._w(f"* OK [UIDVALIDITY {self.srv.uidvalidity}] ok")
            self._w(f"* OK [UIDNEXT {self.srv.next_uid.get(name, 1)}] ok")
            self._w(f"{tag} OK [{'READ-ONLY' if self.readonly else 'READ-WRITE'}] selected")
            return False
        elif cmd == "STATUS":
            name = self._find_folder(_unq(toks[0]))
            if name is None:
                self._w(f"{tag} NO [NONEXISTENT] no such folder")
                return False
            msgs = self.srv.folders[name]
            vals = {"MESSAGES": len(msgs), "UIDVALIDITY": self.srv.uidvalidity,
                    "UIDNEXT": self.srv.next_uid.get(name, 1), "RECENT": 0,
                    "UNSEEN": sum(1 for m in msgs if r"\Seen" not in m.flags)}
            want = [t.upper() for t in toks[2:-1]] or list(vals)
            body = " ".join(f"{k} {vals[k]}" for k in want if k in vals)
            self._w(f"* STATUS {_wire(name)} ({body})")
        elif cmd in ("CREATE", "SUBSCRIBE", "UNSUBSCRIBE"):
            if cmd == "CREATE":
                name = _name(toks[0])
                self.srv.folders.setdefault(name, [])
                self.srv.next_uid.setdefault(name, 1)
        elif cmd == "CLOSE":
            self._expunge(silent=True)
            self.folder = None
        elif cmd in ("SEARCH", "SORT"):
            literal = re.search(r"\{(\d+)\+?\}\s*$", args)
            if literal:  # the last search value, sent as a literal
                self._w("+ ready")
                value = self.rfile.read(int(literal.group(1))).decode("utf-8", "replace")
                self.rfile.readline()
                toks = toks[:-1] + [_q(value)]
            self._search(uid_mode, toks, cmd)
        elif cmd == "FETCH":
            self._fetch(uid_mode, args)
        elif cmd == "STORE":
            self._store(uid_mode, toks)
        elif cmd in ("COPY", "MOVE"):
            self._copy_move(tag, uid_mode, cmd, toks)
        elif cmd == "EXPUNGE":
            self._expunge(only=_expand(toks[0], [m.uid for m in self._msgs()]) if toks else None)
        elif cmd == "APPEND":
            self._append(tag, args, toks)
            return False
        elif cmd == "IDLE":
            self._w("+ idling")
            # An idling client must not freeze every other connection: give the lock back while
            # waiting for DONE (a mover or a folder list asking the same server would otherwise
            # wait until the listener's idle ends).
            self.srv.lock.release()
            try:
                while True:
                    ln = self.rfile.readline()
                    if not ln or ln.strip().upper() == b"DONE":
                        break
            finally:
                self.srv.lock.acquire()
        else:
            self._w(f"{tag} BAD unknown command {cmd}")
            return False
        self._w(f"{tag} OK {cmd} done")
        return False

    # -- commands ----------------------------------------------------------
    def _search(self, uid_mode, toks, cmd):
        if cmd == "SORT":  # SORT (keys) charset criteria: ignore the order
            toks = toks[toks.index(")") + 1:] if ")" in toks else toks
            toks = toks[1:] if toks and toks[0].upper() in ("UTF-8", "US-ASCII") else toks
        elif toks and toks[0].upper() == "CHARSET":
            toks = toks[2:]
        msgs = self._msgs()
        ids = [m.uid for m in msgs]
        keep = set(ids)
        i = 0
        t = [x.upper() for x in toks]
        while i < len(t):
            k = t[i]
            if k == "UNSEEN":
                keep &= {m.uid for m in msgs if r"\Seen" not in m.flags}
            elif k == "ANSWERED":
                keep &= {m.uid for m in msgs if r"\Answered" in m.flags}
            elif k == "FLAGGED":
                keep &= {m.uid for m in msgs if r"\Flagged" in m.flags}
            elif k == "SEEN":
                keep &= {m.uid for m in msgs if r"\Seen" in m.flags}
            elif k == "DELETED":
                keep &= {m.uid for m in msgs if r"\Deleted" in m.flags}
            elif k == "UNDELETED":
                keep &= {m.uid for m in msgs if r"\Deleted" not in m.flags}
            elif k == "UID" and i + 1 < len(t):
                keep &= set(_expand(toks[i + 1], ids))
                i += 1
            elif k in ("FROM", "TO", "SUBJECT", "TEXT", "BODY") and i + 1 < len(t):
                needle = _unq(toks[i + 1]).lower()
                keep &= {m.uid for m in msgs if needle in _searchable(m.raw)}
                i += 1
            elif k in ("SINCE", "BEFORE", "ON", "SENTSINCE", "SENTBEFORE", "LARGER", "SMALLER") \
                    and i + 1 < len(t):
                i += 1  # accepted, not applied: a fixture holds few, recent messages
            elif k == "HEADER" and i + 2 < len(t):
                i += 2
            i += 1
        hits = [m for m in msgs if m.uid in keep]
        if uid_mode:
            out = [m.uid for m in hits]
        else:
            order = {m.uid: n for n, m in enumerate(msgs, 1)}
            out = [order[m.uid] for m in hits]
        self._w(f"* {cmd} " + " ".join(map(str, out)) if out else f"* {cmd}")

    def _resolve(self, uid_mode, spec):
        msgs = self._msgs()
        if uid_mode:
            ids = [m.uid for m in msgs]
            want = set(_expand(spec, ids))
            # IMAP quirk: "n:*" with n past the top still returns the last message
            if not want and ":*" in spec and msgs:
                want = {ids[-1]}
            return [(n, m) for n, m in enumerate(msgs, 1) if m.uid in want]
        seqs = list(range(1, len(msgs) + 1))
        want = set(_expand(spec, seqs))
        return [(n, msgs[n - 1]) for n in sorted(want)]

    def _fetch(self, uid_mode, args):
        spec, _, items = args.partition(" ")
        up = items.upper()
        peek = "BODY.PEEK" in up
        section = None
        mm = re.search(r"BODY(?:\.PEEK)?\[([^\]]*)\]", items, re.I)
        if mm:
            section = mm.group(1).upper()
        elif "RFC822.HEADER" in up:
            section = "HEADER"
        elif re.search(r"RFC822(?![.\w])", up):
            section = ""
        for n, m in self._resolve(uid_mode, spec):
            changed = False
            if section is not None and not peek and not self.readonly and r"\Seen" not in m.flags:
                m.flags.add(r"\Seen")
                changed = True
            parts = []
            if uid_mode or "UID" in up:
                parts.append(f"UID {m.uid}")
            if "FLAGS" in up or changed:
                parts.append(f"FLAGS {self._flags(m)}")
            if "RFC822.SIZE" in up:
                parts.append(f"RFC822.SIZE {len(m.raw)}")
            if "INTERNALDATE" in up:
                parts.append(f'INTERNALDATE "{_internaldate(m.raw)}"')
            if "BODYSTRUCTURE" in up:
                parts.append(f"BODYSTRUCTURE {_bodystructure(email.message_from_bytes(m.raw))}")
            head = f"* {n} FETCH (" + " ".join(parts)
            if section is not None:
                data = m.raw
                if section.startswith("HEADER"):
                    cut = data.find(b"\r\n\r\n")
                    data = data[: cut + 4] if cut >= 0 else data
                elif section == "TEXT":
                    cut = data.find(b"\r\n\r\n")
                    data = data[cut + 4:] if cut >= 0 else b""
                label = "BODY[%s]" % section
                self._w(head.encode() + (b" " if parts else b"") + label.encode()
                        + b" {%d}\r\n" % len(data) + data + b")")
            else:
                self._w(head + ")")

    def _store(self, uid_mode, toks):
        spec, mode, rest = toks[0], toks[1].upper(), toks[2:]
        silent = ".SILENT" in mode
        flags = {_unq(x) for x in rest if x not in "()"}
        flags = {f for f in flags}
        for n, m in self._resolve(uid_mode, spec):
            if mode.startswith("+"):
                m.flags |= flags
            elif mode.startswith("-"):
                m.flags -= flags
            else:
                m.flags = set(flags)
            if not silent:
                self._w(f"* {n} FETCH (UID {m.uid} FLAGS {self._flags(m)})")

    def _copy_move(self, tag, uid_mode, cmd, toks):
        dest = self._find_folder(_unq(toks[1]))
        if dest is None:
            self._w(f"{tag} NO [TRYCREATE] no such folder")
            return
        moved = self._resolve(uid_mode, toks[0])
        src_uids, new_uids = [], []
        for _n, m in moved:
            uid = self.srv.next_uid[dest]
            self.srv.next_uid[dest] = uid + 1
            self.srv.folders[dest].append(_Msg(uid, m.raw, set(m.flags)))
            src_uids.append(m.uid)
            new_uids.append(uid)
        if src_uids:
            self._w(f"* OK [COPYUID {self.srv.uidvalidity} "
                    f"{','.join(map(str, src_uids))} {','.join(map(str, new_uids))}] copied")
        if cmd == "MOVE":
            gone = set(src_uids)
            msgs = self._msgs()
            # Report highest sequence numbers first so they stay valid, as a server does.
            for seq in sorted((n for n, m in enumerate(msgs, 1) if m.uid in gone), reverse=True):
                self._w(f"* {seq} EXPUNGE")
            self.srv.folders[self.folder] = [m for m in msgs if m.uid not in gone]

    def _expunge(self, silent=False, only=None):
        msgs = self._msgs()
        gone = [(n, m) for n, m in enumerate(msgs, 1)
                if r"\Deleted" in m.flags and (only is None or m.uid in only)]
        if not silent:
            for n, _m in reversed(gone):
                self._w(f"* {n} EXPUNGE")
        ids = {m.uid for _n, m in gone}
        if self.folder:
            self.srv.folders[self.folder] = [m for m in msgs if m.uid not in ids]

    def _append(self, tag, args, toks):
        name = self._find_folder(_unq(toks[0]))
        mm = re.search(r"\{(\d+)\+?\}\s*$", args)
        if not mm:
            self._w(f"{tag} BAD missing literal")
            return
        size = int(mm.group(1))
        self._w("+ ready")
        data = self.rfile.read(size)
        self.rfile.readline()  # the CRLF that ends the command
        if name is None:
            self._w(f"{tag} NO [TRYCREATE] no such folder")
            return
        fm = re.search(r"\(([^)]*)\)", args.split("{")[0])
        flags = set(fm.group(1).split()) if fm else set()
        uid = self.srv.next_uid[name]
        self.srv.next_uid[name] = uid + 1
        self.srv.folders[name].append(_Msg(uid, data, flags))
        self._w(f"{tag} OK [APPENDUID {self.srv.uidvalidity} {uid}] appended")


class _Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):  # a refused TLS handshake is not news
        pass


class FakeImap:
    """In-memory IMAP server on 127.0.0.1. Use as a context manager or start()/stop()."""

    def __init__(self, users: dict[str, str] | None = None, *, certfile=None, keyfile=None,
                 port: int = 0, folders=("INBOX", "Sent", "Trash", "Junk", "Archive")):
        self.users = dict(users or {"me@example.test": "scratch-password"})
        self.uidvalidity = 1
        self.lock = threading.RLock()
        self.commands: list[str] = []
        self.folders: dict[str, list[_Msg]] = {f: [] for f in folders}
        self.next_uid: dict[str, int] = {f: 1 for f in folders}
        self._log = None
        self.connections: list = []
        ctx = None
        if certfile:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(str(certfile), str(keyfile))
        self._srv = _Server(("127.0.0.1", port), _Handler)
        self._srv.ssl_ctx = ctx
        self._srv.owner = self
        self.port = self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever,
                                        kwargs={"poll_interval": 0.05}, daemon=True)

    def cut(self):
        """Go away as a crashed server does: open connections end, new ones are refused."""
        import socket

        self.stop()
        for c in self.connections:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _record(self, line: str):
        self.commands.append(line)
        if self._log is not None:
            with open(self._log, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    def log_to(self, path):
        self._log = str(path)

    def add_message(self, folder: str, raw: bytes, flags=()) -> int:
        with self.lock:
            self.folders.setdefault(folder, [])
            uid = self.next_uid.setdefault(folder, 1)
            self.next_uid[folder] = uid + 1
            self.folders[folder].append(_Msg(uid, raw, set(flags)))
            return uid

    def load_maildir(self, root: Path) -> int:
        """Load ``*.eml`` files: ``root/*.eml`` go to INBOX, ``root/<Folder>/*.eml`` to that folder."""
        n = 0
        root = Path(root)
        for p in sorted(root.glob("*.eml")):
            self.add_message("INBOX", p.read_bytes())
            n += 1
        for d in sorted(x for x in root.iterdir() if x.is_dir()):
            for p in sorted(d.glob("*.eml")):
                self.add_message(d.name, p.read_bytes())
                n += 1
        return n

    def flags_of(self, folder: str, uid: int):
        for m in self.folders.get(folder, []):
            if m.uid == uid:
                return set(m.flags)
        return None

    def uids(self, folder: str) -> list[int]:
        return [m.uid for m in self.folders.get(folder, [])]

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
