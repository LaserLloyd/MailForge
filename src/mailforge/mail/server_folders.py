"""The folders of a mailbox as they are on the server, for the owner to read.

MailForge collects only the watched folder. This module reads every other one
live: the folder tree, pages of headers, a search, and one whole message. Each
call is one short connection; the folder is opened read-only and bodies are
fetched with ``BODY.PEEK``, so looking changes nothing. The single write is
:func:`move_to_inbox`, an exact ``UID MOVE``. Nothing here is offered to a
model or an agent.
"""

from __future__ import annotations

import imaplib
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterator

from imap_tools import AND, MailBox

from .folders import move_uid, verify_uid
from .imap_listener import (
    _login,
    _received_at,
    _safe_attachment_name,
    folder_uidvalidity,
    open_mailbox,
)
from .safe_parse import SafeMessage, clean, clean_message_id
from .server_delete import _check

PAGE_SIZE = 50

_SENT_NAMES = {"sent", "sent items", "sent mail", "sent messages", "送信済み", "送信済みメール"}
_DRAFT_NAMES = {"drafts", "draft", "下書き"}
_JUNK_NAMES = {"junk", "spam", "junk e-mail", "junk email", "bulk mail", "迷惑メール"}
_FLAG_ROLES = {"\\sent": "sent", "\\drafts": "drafts", "\\junk": "junk"}
#: A part the sender attached, or any application file that is not a signature.
_HAS_FILE = re.compile(
    rb'\("attachment"|\("application" "(?!pkcs7|x-pkcs7|pgp)', re.IGNORECASE)


@dataclass(frozen=True)
class Folder:
    name: str           # the full server name, decoded
    label: str          # the last path segment
    depth: int
    selectable: bool
    role: str           # inbox | sent | drafts | junk | ""
    total: int | None = None
    unread: int | None = None


@dataclass(frozen=True)
class Row:
    uid: int
    who: str            # sender, or recipients in a Sent / Drafts folder
    subject: str
    date: datetime
    unread: bool
    has_files: bool
    message_id: str | None


@dataclass(frozen=True)
class Listing:
    role: str
    rows: list[Row]
    total: int          # mails in the folder, or search hits
    page: int


@dataclass(frozen=True)
class Attachment:
    name: str
    content_type: str
    payload: bytes


@dataclass(frozen=True)
class Mail:
    uid: int
    uidvalidity: int | None
    role: str
    message_id: str | None
    subject: str
    sender: str         # '"Name" <address>'
    to: str
    cc: str
    date: datetime
    text: str
    html: str
    bcc: str = ""
    in_reply_to: str | None = None
    attachments: list[Attachment] = field(default_factory=list)

    @property
    def from_addr(self) -> str:
        return self.sender.rsplit("<", 1)[-1].rstrip(">")


@contextmanager
def _connect(account: Any) -> Iterator[MailBox]:
    with open_mailbox(account.host, account.port) as mailbox:
        _login(mailbox, account)
        yield mailbox


def _role(name: str, label: str, flags: Any) -> str:
    if name.upper() == "INBOX":
        return "inbox"
    for flag in flags or ():
        role = _FLAG_ROLES.get(str(flag).lower())
        if role:
            return role
    low = label.lower()
    for role, names in (("sent", _SENT_NAMES), ("drafts", _DRAFT_NAMES), ("junk", _JUNK_NAMES)):
        if low in names:
            return role
    return ""


def _tree(mailbox: MailBox) -> list[tuple[list[str], Folder]]:
    """Every folder with its path segments: Inbox first, children under parents."""
    found = []
    for info in mailbox.folder.list():
        name = str(info.name)
        delim = "" if str(info.delim).upper() == "NIL" else str(info.delim or "")
        path = name.split(delim) if delim else [name]
        flags = {str(f).lower() for f in info.flags}
        label = "Inbox" if name.upper() == "INBOX" else path[-1]
        found.append((path, Folder(
            name=name, label=label, depth=len(path) - 1,
            selectable=not flags & {"\\noselect", "\\nonexistent"},
            role=_role(name, path[-1], info.flags))))
    found.sort(key=lambda item: (item[0][0].upper() != "INBOX", [p.casefold() for p in item[0]]))
    return found


def list_folders(account: Any) -> list[Folder]:
    """The folder tree, with total and unread counts (one STATUS per folder)."""
    out = []
    with _connect(account) as mailbox:
        for _path, folder in _tree(mailbox):
            if folder.selectable:
                try:
                    status = mailbox.folder.status(folder.name, ["MESSAGES", "UNSEEN"])
                except imaplib.IMAP4.abort:
                    raise
                except Exception:  # noqa: BLE001 - one folder without counts, not no folders
                    status = {}
                folder = Folder(**{**folder.__dict__, "total": status.get("MESSAGES"),
                                   "unread": status.get("UNSEEN")})
            out.append(folder)
    return out


def _search(mailbox: MailBox, query: str) -> list[int]:
    if query:
        # As a literal, so Japanese (and quotes) reach the server unchanged.
        mailbox.client.literal = query.encode("utf-8")
        # Plain English needs no CHARSET, which some servers refuse.
        charset = () if query.isascii() else ("CHARSET", "UTF-8")
        result = mailbox.client.uid("SEARCH", *charset, "TEXT")
    else:
        result = mailbox.client.uid("SEARCH", "ALL")
    _check(result, "SEARCH")
    return [int(u) for u in (result[1][0] or b"").split()]


def _responses(mailbox: MailBox, uids: str, items: str) -> dict[int, bytes]:
    """``UID FETCH`` as one byte string per message (literals joined back in)."""
    result = mailbox.client.uid("FETCH", uids, items)
    _check(result, "FETCH")
    out: dict[int, bytes] = {}
    buffer = b""
    for item in result[1]:
        if isinstance(item, tuple):
            buffer += b"".join(item)
            continue
        buffer += item or b""
        found = re.search(rb"\bUID (\d+)", buffer)
        if found:
            out[int(found.group(1))] = buffer
        buffer = b""
    return out


def _internal_dates(mailbox: MailBox) -> dict[int, float]:
    """When each mail reached the mailbox. A move keeps it; a UID does not."""
    out = {}
    for uid, raw in _responses(mailbox, "1:*", "(UID INTERNALDATE)").items():
        stamp = imaplib.Internaldate2tuple(raw)
        out[uid] = time.mktime(stamp) if stamp else 0.0
    return out


def _people(msg: SafeMessage, header: str) -> list[tuple[str, str]]:
    """(name, address) pairs of From / To / Cc, decoded."""
    try:
        if header == "from":
            value = msg._msg.from_values
            values = [value] if value else []
        else:
            values = getattr(msg._msg, f"{header}_values")
        return [(clean(v.name), clean(v.email)) for v in values]
    except Exception:  # noqa: BLE001 - a broken header must not cost the list
        fallback = [msg.from_] if header == "from" else getattr(msg, header)
        return [("", a) for a in fallback if a]


def _header_line(people: list[tuple[str, str]]) -> str:
    return ", ".join(
        '"' + name.replace("\\", "").replace('"', "'") + f'" <{address}>' if name else address
        for name, address in people)


def _date(msg: SafeMessage, arrived: float | None = None) -> datetime:
    if (msg.date is None or msg.date.year < 1990) and arrived:
        return datetime.fromtimestamp(arrived, timezone.utc)
    return datetime.fromisoformat(_received_at(msg.date))


def _open_folder_role(mailbox: MailBox, folder: str) -> str | None:
    """The folder's role, or None when the server no longer has it."""
    return next((f.role for _p, f in _tree(mailbox) if f.name == folder), None)


def list_mails(account: Any, folder: str, *, page: int = 0, query: str = "") -> Listing | None:
    """``PAGE_SIZE`` headers of one folder, newest first, optionally searched.
    None when the folder is gone."""
    with _connect(account) as mailbox:
        role = _open_folder_role(mailbox, folder)
        if role is None:
            return None
        mailbox.folder.set(folder, readonly=True)
        uids = _search(mailbox, query)
        if not uids:
            return Listing(role, [], 0, 0)
        arrived = _internal_dates(mailbox)
        uids.sort(key=lambda u: (arrived.get(u, 0.0), u), reverse=True)
        page = max(0, min(page, (len(uids) - 1) // PAGE_SIZE))
        wanted = uids[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
        uid_set = ",".join(map(str, wanted))
        structures = _responses(mailbox, uid_set, "(UID BODYSTRUCTURE)")
        rows = {}
        for raw in mailbox.fetch(uid_list=[str(u) for u in wanted], headers_only=True,
                                 mark_seen=False, bulk=True):
            msg = SafeMessage(raw)
            uid = int(msg.uid)
            if role in ("sent", "drafts"):
                who = ", ".join(n or a for n, a in _people(msg, "to") + _people(msg, "cc"))
            else:
                who = next((n or a for n, a in _people(msg, "from")), "")
            rows[uid] = Row(
                uid=uid, who=who, subject=msg.subject, date=_date(msg, arrived.get(uid)),
                unread="\\Seen" not in msg.flags,
                has_files=bool(_HAS_FILE.search(structures.get(uid, b""))),
                message_id=msg.message_id)
    return Listing(role, [rows[u] for u in wanted if u in rows], len(uids), page)


def read_mail(account: Any, folder: str, uid: int) -> Mail | None:
    """One whole message without marking it read, or None when it is gone."""
    with _connect(account) as mailbox:
        role = _open_folder_role(mailbox, folder)
        if role is None:
            return None
        mailbox.folder.set(folder, readonly=True)
        uidvalidity = folder_uidvalidity(mailbox, folder)
        for raw in mailbox.fetch(AND(uid=[str(uid)]), mark_seen=False, bulk=True):
            msg = SafeMessage(raw)
            files = []
            for index, att in enumerate(msg.attachments):
                try:
                    name = _safe_attachment_name(clean(att.filename) or f"part-{index + 1}")
                    files.append(Attachment(name, clean(att.content_type), att.payload or b""))
                except Exception:  # noqa: BLE001 - one unreadable part
                    continue
            return Mail(
                uid=uid, uidvalidity=uidvalidity, role=role, message_id=msg.message_id,
                subject=msg.subject, sender=_header_line(_people(msg, "from")),
                to=_header_line(_people(msg, "to")), cc=_header_line(_people(msg, "cc")),
                date=_date(msg), text=msg.text, html=msg.html,
                bcc=_header_line(_people(msg, "bcc")), in_reply_to=clean_message_id(msg.header("in-reply-to")),
                attachments=files)
    return None


def move_to_inbox(account: Any, folder: str, mail: Mail) -> bool:
    """``UID MOVE`` the mail that was read to INBOX. False when that UID no longer
    holds it (moved or deleted elsewhere); nothing is changed then."""
    with _connect(account) as mailbox:
        mailbox.folder.set(folder)
        same_numbers = (mail.uidvalidity is not None
                        and folder_uidvalidity(mailbox, folder) == mail.uidvalidity)
        if not verify_uid(mailbox, mail.uid, mail.message_id, confirmed=same_numbers):
            return False
        move_uid(mailbox, mail.uid, "INBOX")
    return True


def stored_ids(store: Any, account_name: str, folder: str,
               mails: list[tuple[int, str | None]]) -> dict[int, int]:
    """``{uid: MailForge message id}`` for the mails MailForge already holds: same
    folder and UID, else the same Message-ID, in the same mailbox."""
    out = {}
    for uid, message_id in mails:
        row = store.conn.execute(
            "SELECT m.id FROM messages m JOIN accounts a ON a.id=m.account_id "
            "WHERE a.name=? AND m.purged_at IS NULL "
            "AND ((m.folder=? AND m.uid=?) OR m.message_id=?) "
            "ORDER BY (m.folder=? AND m.uid=?) DESC, m.id DESC LIMIT 1",
            (account_name, folder, uid, message_id or None, folder, uid)).fetchone()
        if row is not None:
            out[uid] = int(row[0])
    return out
