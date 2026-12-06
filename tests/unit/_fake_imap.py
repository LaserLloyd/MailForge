"""A small in-memory IMAP server for folder/move/Trash tests.

Speaks the subset of the imap_tools MailBox API MailForge uses. Records every
command; never implements EXPUNGE so a test can assert nothing was expunged.
"""

from __future__ import annotations

import re
from email.message import EmailMessage

from imap_tools import MailMessage


def raw_mail(*, subject, sender, body, msgid, date="Mon, 01 Dec 2026 10:00:00 +0900",
             attachments=()):
    m = EmailMessage()
    m["From"] = sender
    m["To"] = "me@example.com"
    m["Subject"] = subject
    m["Date"] = date
    m["Message-ID"] = msgid
    m.set_content(body)
    for name in attachments:
        m.add_attachment(b"%PDF-1.4 sample", maintype="application", subtype="pdf", filename=name)
    return bytes(m)


class _Msg(MailMessage):
    def __init__(self, raw, uid):
        super().__init__([(b"1 (UID %d RFC822 {%d}" % (uid, len(raw)), raw), b")"])
        self._uid = uid

    @property
    def uid(self):
        return str(self._uid)


class _Folder:
    def __init__(self, name, delim, flags=()):
        self.name, self.delim, self.flags = name, delim, flags


def _dec(name):
    if isinstance(name, bytes):
        name = name.decode()
    return name.strip('"')


class FakeServer:
    def __init__(self, folders=("INBOX", "Trash"), delim="/", caps=("IMAP4REV1", "MOVE", "UIDPLUS")):
        self.delim = delim
        self.boxes: dict[str, dict[int, bytes]] = {f: {} for f in folders}
        self.next_uid: dict[str, int] = {f: 100 for f in folders}
        self.caps = caps
        self.calls: list[tuple] = []
        self.flags: dict[tuple[str, int], set[str]] = {}
        self.special: dict[str, tuple] = {}  # folder name -> IMAP special-use flags

    def add(self, folder, raw):
        uid = self.next_uid[folder]
        self.next_uid[folder] += 1
        self.boxes[folder][uid] = raw
        return uid

    def mailbox(self):
        return FakeMailbox(self)

    def commands(self):
        return [c[0] for c in self.calls]


class FakeClient:
    def __init__(self, server):
        self.server = server
        self.capabilities = server.caps
        self.untagged_responses: dict[str, list] = {}
        self.selected = None

    def uid(self, command, *args):
        s = self.server
        s.calls.append((command.upper(), *args))
        if command.upper() == "MOVE":
            uid, dest = int(args[0]), _dec(args[1])
            raw = s.boxes[self.selected].pop(uid)
            new = s.add(dest, raw)
            self.untagged_responses["COPYUID"] = [f"1 {uid} {new}".encode()]
            return "OK", [b""]
        raise AssertionError(f"unexpected UID {command}")

    def create(self, name):
        s = self.server
        s.calls.append(("CREATE", _dec(name)))
        s.boxes.setdefault(_dec(name), {})
        s.next_uid.setdefault(_dec(name), 1)
        return "OK", [b""]

    def subscribe(self, name):
        return "OK", [b""]

    def expunge(self):  # pragma: no cover - must never be called
        raise AssertionError("EXPUNGE called")


class FakeMailbox:
    def __init__(self, server):
        self.server = server
        self.client = FakeClient(server)
        outer = self

        class _FM:
            def list(self_inner, *a, **k):
                return [_Folder(n, server.delim, server.special.get(n, ())) for n in server.boxes]

            def set(self_inner, name, readonly=False):
                server.calls.append(("SELECT", name, readonly))
                outer.client.selected = name

            def status(self_inner, name, options=None):
                return {"MESSAGES": len(server.boxes.get(name, {}))}

        self.folder = _FM()

    def uids(self, *a, **k):
        return [str(u) for u in sorted(self.server.boxes[self.client.selected])]

    def fetch(self, criteria, headers_only=False, mark_seen=True, bulk=False, **k):
        assert mark_seen is False, "fetch must never mark mail seen"
        self.server.calls.append(("FETCH", str(criteria)))
        m = re.search(r"UID ([\d,]+)", str(criteria))
        wanted = {int(x) for x in m.group(1).split(",")} if m else None
        for uid, raw in sorted(self.server.boxes[self.client.selected].items()):
            if wanted is None or uid in wanted:
                yield _Msg(raw, uid)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False
