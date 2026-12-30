"""Mail in the server's Sent folder, and the conversation around a mail.

Mixed into :class:`mailforge.db.store.Store`. ``sent_copies`` mirrors the Sent folder of every
mailbox (``mail/sent_sync.py`` fills it), so mail written in another program is in Sent, in the
search and in a conversation. It is for the owner's pages only: no API, bridge or model reads it.
A mail MailForge sent itself is on the server too; ``sent_messages`` stays its record, and its
copy here serves to open the files that went with it.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterable

SENT_COPIES_DDL = """
CREATE TABLE IF NOT EXISTS sent_copies (
  id INTEGER PRIMARY KEY,
  account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  folder TEXT NOT NULL,
  uidvalidity INTEGER NOT NULL,
  uid INTEGER NOT NULL,
  message_id TEXT, thread_id TEXT, in_reply_to TEXT,
  from_addr TEXT, to_addrs TEXT, cc_addrs TEXT, bcc_addrs TEXT,
  subject TEXT, body TEXT, raw_html TEXT,
  files_json TEXT,                    -- [{"name":..., "size":...}] in the order of the mail
  created_at TEXT NOT NULL,           -- when it was sent
  UNIQUE(account_id, folder, uidvalidity, uid));
CREATE INDEX IF NOT EXISTS sent_copies_created ON sent_copies(created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS sent_copies_msgid ON sent_copies(message_id);
CREATE INDEX IF NOT EXISTS sent_copies_thread ON sent_copies(thread_id);
CREATE INDEX IF NOT EXISTS sent_messages_msgid ON sent_messages(smtp_message_id);
CREATE INDEX IF NOT EXISTS sent_copies_reply ON sent_copies(in_reply_to);
"""

_COLUMNS = ("account_id", "folder", "uidvalidity", "uid", "message_id", "thread_id", "in_reply_to",
            "from_addr", "to_addrs", "cc_addrs", "bcc_addrs", "subject", "body", "raw_html",
            "files_json", "created_at")
#: Not a mail that MailForge has its own record of.
NOT_OURS = ("NOT EXISTS (SELECT 1 FROM sent_messages s WHERE s.outcome='SENT' "
             "AND s.smtp_message_id IS NOT NULL AND s.smtp_message_id=c.message_id)")


def _marks(n: int) -> str:
    return ",".join("?" * n)


def _like(text: str) -> str:
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def match_words(q: str, columns: Iterable[str]) -> tuple[str, list[str]]:
    """``(sql, values)``: every word of ``q`` stands in one of ``columns``."""
    sql, values = [], []
    fields = list(columns)
    for word in str(q or "").split():
        sql.append("(" + " OR ".join(f"COALESCE({c},'') LIKE ? ESCAPE '\\'" for c in fields) + ")")
        values += [_like(word)] * len(fields)
    return " AND ".join(sql) or "1", values


class SentCopiesStoreMixin:
    conn: sqlite3.Connection

    def _init_sent_copies_schema(self) -> None:
        self.conn.executescript(SENT_COPIES_DDL)
        self.conn.commit()

    # ------------------------------------------------------------------ the mirror
    def sent_copy_uids(self, account_id: int, folder: str, uidvalidity: int) -> set[int]:
        return {int(r["uid"]) for r in self.conn.execute(
            "SELECT uid FROM sent_copies WHERE account_id=? AND folder=? AND uidvalidity=?",
            (int(account_id), folder, int(uidvalidity)))}

    def add_sent_copy(self, **fields: Any) -> None:
        self.conn.execute(
            f"INSERT OR IGNORE INTO sent_copies({','.join(_COLUMNS)}) VALUES({_marks(len(_COLUMNS))})",
            [fields.get(c) for c in _COLUMNS])
        self.conn.commit()

    def drop_sent_copies(self, account_id: int, folder: str, uidvalidity: int,
                         gone: Iterable[int]) -> None:
        """Forget what is no longer there: another folder, a renumbered one, deleted mail."""
        self.conn.execute(
            "DELETE FROM sent_copies WHERE account_id=? AND (folder<>? OR uidvalidity<>?)",
            (int(account_id), folder, int(uidvalidity)))
        self.conn.executemany(
            "DELETE FROM sent_copies WHERE account_id=? AND folder=? AND uidvalidity=? AND uid=?",
            [(int(account_id), folder, int(uidvalidity), int(u)) for u in gone])
        self.conn.commit()

    # ------------------------------------------------------------------ the Sent page
    def list_sent_copies(self, *, account: str = "", q: str = "", limit: int = -1) -> list[sqlite3.Row]:
        """Mail sent from other programs, newest first, without the full text."""
        words, values = match_words(q, ("c.to_addrs", "c.cc_addrs", "c.bcc_addrs", "c.subject",
                                        "c.body", "c.files_json"))
        return self.conn.execute(
            "SELECT c.id, c.from_addr, c.to_addrs, c.cc_addrs, c.bcc_addrs, c.subject, "
            "substr(c.body,1,600) AS body, c.files_json, c.created_at, a.name AS mailbox "
            f"FROM sent_copies c JOIN accounts a ON a.id=c.account_id WHERE {NOT_OURS} "
            f"AND (?='' OR a.name=?) AND {words} ORDER BY c.created_at DESC, c.id DESC LIMIT ?",
            [account, account, *values, int(limit)]).fetchall()

    def get_sent_copy(self, copy_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT c.*, a.name AS mailbox FROM sent_copies c JOIN accounts a ON a.id=c.account_id "
            "WHERE c.id=?", (int(copy_id),)).fetchone()

    def sent_copy_of(self, message_id: str | None) -> sqlite3.Row | None:
        """The server's copy of a mail MailForge sent, by its Message-ID."""
        if not message_id:
            return None
        return self.conn.execute(
            "SELECT c.*, a.name AS mailbox FROM sent_copies c JOIN accounts a ON a.id=c.account_id "
            "WHERE c.message_id=? ORDER BY c.id DESC LIMIT 1", (message_id,)).fetchone()

    # ------------------------------------------------------------------ the conversation
    def conversation(self, *, message: int | None = None, sent: int | None = None,
                     copy: int | None = None) -> list[dict[str, Any]]:
        """Every mail of the exchange one mail belongs to, oldest first: received, sent from
        MailForge and sent from another program. They are joined by Message-ID, In-Reply-To and
        References, never by subject. A forward is listed, and what follows it is not: it went
        to somebody else."""
        keys: set[str] = set()
        mails: dict[int, sqlite3.Row] = {}
        ours: dict[int, sqlite3.Row] = {}
        copies: dict[int, sqlite3.Row] = {}

        def learn(*values: Any) -> None:
            keys.update(str(v) for v in values if v and str(v).startswith("<"))

        def take(kind: str, row: sqlite3.Row | None) -> None:
            if row is None:
                return
            if kind == "message" and row["id"] not in mails:
                mails[row["id"]] = row
                learn(row["message_id"], row["thread_id"])
            elif kind == "sent" and row["id"] not in ours:
                ours[row["id"]] = row
                if row["kind"] != "forward":
                    learn(row["smtp_message_id"])
            elif kind == "copy" and row["id"] not in copies:
                copies[row["id"]] = row
                learn(row["message_id"], row["thread_id"], row["in_reply_to"])

        sent_sql = ("SELECT s.*, d.compose_kind AS kind FROM sent_messages s "
                    "LEFT JOIN drafts d ON d.id=s.draft_id WHERE ")
        if message is not None:
            take("message", self.conn.execute(
                "SELECT * FROM messages WHERE id=?", (int(message),)).fetchone())
        if sent is not None:
            row = self.conn.execute(sent_sql + "s.id=?", (int(sent),)).fetchone()
            take("sent", row)
            if row is not None and row["about_message_id"] is not None:
                take("message", self.conn.execute(
                    "SELECT * FROM messages WHERE id=? AND purged_at IS NULL",
                    (row["about_message_id"],)).fetchone())
        if copy is not None:
            take("copy", self.get_sent_copy(int(copy)))

        seen: tuple[int, int] = (-1, -1)
        while seen != (len(keys), len(mails)):
            seen = (len(keys), len(mails))
            ids, about = sorted(keys), sorted(mails)
            for r in self.conn.execute(
                    f"SELECT * FROM messages WHERE purged_at IS NULL AND (message_id IN ({_marks(len(ids))}) "
                    f"OR thread_id IN ({_marks(len(ids))}))", ids * 2).fetchall():
                take("message", r)
            for r in self.conn.execute(
                    sent_sql + f"s.outcome<>'FAILED' AND (s.smtp_message_id IN ({_marks(len(ids))}) "
                    f"OR s.about_message_id IN ({_marks(len(about))}))", ids + about).fetchall():
                take("sent", r)
            for r in self.conn.execute(
                    f"SELECT c.*, '' AS mailbox FROM sent_copies c WHERE {NOT_OURS} AND "
                    f"(c.message_id IN ({_marks(len(ids))}) OR c.thread_id IN ({_marks(len(ids))}) "
                    f"OR c.in_reply_to IN ({_marks(len(ids))}))", ids * 3).fetchall():
                take("copy", r)

        out: list[dict[str, Any]] = []
        delivered: set[str] = set()
        # One mail that reached two mailboxes is listed once: the one that is open.
        for mid, r in sorted(mails.items(), key=lambda kv: (kv[0] != message, kv[0])):
            key = str(r["message_id"] or "")
            if key and key in delivered:
                continue
            delivered.add(key)
            out.append({"kind": "message", "id": mid, "at": str(r["received_at"] or ""), "row": r})
        out += [{"kind": "sent", "id": i, "at": str(r["created_at"] or ""), "row": r} for i, r in ours.items()]
        out += [{"kind": "copy", "id": i, "at": str(r["created_at"] or ""), "row": r} for i, r in copies.items()
                if str(r["message_id"] or "-") not in delivered]
        out.sort(key=lambda e: (_instant(e["at"]), e["id"]))
        return out


def _instant(iso: str) -> datetime:
    try:
        at = datetime.fromisoformat(iso)
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)
