"""The owner's work on open drafts: Cc/Bcc columns, autosave and the Drafts page.

Mixed into :class:`mailforge.db.store.Store`. Autosave writes only the *working copy*
(``draft_working_copies``), which no agent, API or bridge path reads: they keep seeing
what was saved by hand. ``drafts.edit_rev`` counts the owner's writes, and every one is
a compare-and-write on it, so two windows cannot silently overwrite each other.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from email.utils import getaddresses
from typing import Any, Iterable

from ..security.inbound_screening import AI_READABLE_STATUSES, ai_may_read, sql_status_list
from .sent_copies_store import NOT_OURS

DRAFT_WORK_COLUMNS = {
    "drafts": {
        "cc": "TEXT",
        "bcc": "TEXT",
        "compose_kind": "TEXT",  # new|reply|forward; NULL = written before this column
        "edit_rev": "INTEGER NOT NULL DEFAULT 0",
        "autosave_only": "INTEGER NOT NULL DEFAULT 0",  # never saved by hand: hidden from machines
        "files_purged": "INTEGER NOT NULL DEFAULT 0",  # files that went with the mail they came from
    },
    # owner_error: the mail server's own words when a mail had Bcc; error_text is for everybody
    "sent_messages": {"cc_addrs": "TEXT", "bcc_addrs": "TEXT", "owner_error": "TEXT"},
}

DRAFT_WORK_DDL = """
CREATE TABLE IF NOT EXISTS draft_working_copies (
  draft_id INTEGER PRIMARY KEY REFERENCES drafts(id) ON DELETE CASCADE,
  from_addr TEXT, recipient TEXT, cc TEXT, bcc TEXT, subject TEXT, body TEXT,
  saved_at TEXT NOT NULL);
"""

_REPLY_OPEN = ("DRAFT", "PENDING", "BLOCKED", "DEFERRED_NO_LLM")
_REPLY_OPEN_SQL = "('DRAFT','PENDING','BLOCKED','DEFERRED_NO_LLM')"
#: A manual draft is open while DRAFT, a reply draft in any state a person may edit.
_OPEN_SQL = (f"((message_id IS NULL AND state='DRAFT') OR "
             f"(message_id IS NOT NULL AND state IN {_REPLY_OPEN_SQL}))")
_KINDS = ("new", "reply", "forward")


class DraftConflict(RuntimeError):
    """A write refused and nothing written. ``reason``: ``changed`` (another window
    wrote first) or ``closed`` (sent, discarded or gone)."""

    def __init__(self, reason: str, message: str = ""):
        self.reason = reason
        super().__init__(
            message if message else
            "This draft was changed somewhere else, so nothing was saved."
            if reason == "changed" else
            "This draft was already sent or deleted, so nothing was saved."
        )


def draft_author(row: Any) -> str | None:
    """Who wrote a draft: its author column, else what the guardrail flags say
    (an agent that revised or wrote it through the bridge left its name there)."""

    def _get(key: str) -> Any:
        try:
            return row[key]
        except (KeyError, IndexError, TypeError):
            return None

    author = str(_get("author") or "").strip()
    if author:
        return author
    flags = _flags(_get("guardrail_flags"))
    revised = str(flags.get("revised_by") or "").strip()
    if revised:
        return f"agent:{revised}"
    if flags.get("agent_written"):
        return f"agent:{str(flags.get('author') or 'agent').strip() or 'agent'}"
    return None


def _flags(raw: Any) -> dict[str, Any]:
    try:
        flags = json.loads(raw) if isinstance(raw, str) and raw else (raw or {})
    except ValueError:
        return {}
    return flags if isinstance(flags, dict) else {}


def _prepared(row: Any) -> bool:
    """Written by an agent, or by MailForge's AI: a reply nobody started by hand that is
    waiting for review (or that the AI revised)."""
    if draft_author(row) is not None:
        return True
    if row["message_id"] is None or row["compose_kind"] is not None:
        return False
    return row["state"] in ("PENDING", "BLOCKED", "DEFERRED_NO_LLM") or bool(
        _flags(row["guardrail_flags"]).get("revision"))


def _addresses(value: Any) -> list[str]:
    return [a.strip() for _n, a in getaddresses([str(value or "").replace(";", ",")]) if "@" in a]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class DraftWorkStoreMixin:
    conn: sqlite3.Connection
    db_path: Any
    _draft_lock: Any  # threading.RLock around every use of the connection below
    _draft_conn: sqlite3.Connection | None

    def _init_draft_work_schema(self) -> None:
        for table, wanted in DRAFT_WORK_COLUMNS.items():
            present = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for name, ddl in wanted.items():
                if name not in present:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
        self.conn.executescript(DRAFT_WORK_DDL)
        self.conn.commit()

    AUTOSAVE_WAIT_MS = 200

    # ------------------------------------------------------------------ writes
    @property
    def _work_conn(self) -> sqlite3.Connection:
        """Autosave's own connection. ``self.conn`` is shared with the thread that is
        sending: a rollback there would take that thread's send record or audit row with it."""
        with self._draft_lock:
            if self._draft_conn is None:
                conn = sqlite3.connect(
                    self.db_path, check_same_thread=False, timeout=5, factory=type(self.conn))
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA synchronous=NORMAL")
                self._draft_conn = conn
            return self._draft_conn

    def _close_draft_work(self) -> None:
        with self._draft_lock:
            conn, self._draft_conn = self._draft_conn, None
            if conn is not None:
                conn.close()

    def ensure_blank_draft(
        self, from_addr: str, site_id: str, *, kind: str = "new", about: int | None = None
    ) -> int:
        """An empty draft for autosave or an upload to live on. Hidden from every
        machine path until it is saved by hand."""
        from .store import validate_site_id

        if kind not in _KINDS:
            raise ValueError("kind must be new, reply or forward")
        site = validate_site_id(site_id)
        now = _now()
        with self._draft_lock:
            cur = self._work_conn.execute(
                "INSERT INTO drafts(message_id,thread_id,recipient,subject,body,sender_addr,"
                "site_id,state,guardrail_flags,created_at,updated_at,about_message_id,"
                "compose_kind,autosave_only) VALUES(NULL,?,'','','',?,?,'DRAFT','{}',?,?,?,?,1)",
                (f"manual:{uuid.uuid4().hex}", str(from_addr).strip(), site, now, now, about, kind),
            )
            self._work_conn.commit()
        return int(cur.lastrowid or 0)

    def carry_author(self, draft_id: int, author: str | None) -> None:
        """The owner kept an agent's (edited) text as a new draft: the Send confirm must still
        say who wrote it and ask for the read tick. Opened and edited, so no agent owns it."""
        if not author:
            return
        with self._draft_lock:
            now = _now()
            self._work_conn.execute(
                "UPDATE drafts SET author=?, human_opened_at=?, human_edited=1 WHERE id=?",
                (str(author), now, int(draft_id)),
            )
            self._work_conn.commit()

    def _keep_own_words(self, ids: list[int]) -> None:
        """For a purge, inside its transaction: a reply the owner wrote in becomes a mail of
        its own in Drafts (hidden from machines until saved by hand), and files copied from the
        purged mail leave every draft, which then says so. Does NOT commit."""
        marks = ",".join("?" for _ in ids)
        mine = [int(r["id"]) for r in self.conn.execute(
            f"SELECT id FROM drafts d WHERE message_id IN ({marks}) AND state IN {_REPLY_OPEN_SQL} AND ("
            "EXISTS (SELECT 1 FROM draft_working_copies w WHERE w.draft_id=d.id) "
            "OR COALESCE(human_edited,0)=1 OR (compose_kind='reply' AND (edit_rev>0 OR updated_at<>created_at)))",
            tuple(ids))]
        for did in mine:
            self.conn.execute(
                "UPDATE drafts SET sender_addr=COALESCE(NULLIF(sender_addr,''),(SELECT a.username "
                "FROM messages m JOIN accounts a ON a.id=m.account_id WHERE m.id=drafts.message_id)), "
                "about_message_id=message_id, message_id=NULL, compose_kind='reply', state='DRAFT', "
                "autosave_only=1, edit_rev=edit_rev+1, "
                # empty for machines anyway; the owner's page lists it by its working copy
                "human_opened_at=COALESCE(human_opened_at, ?) WHERE id=?", (_now(), did))
            self.conn.execute(
                "INSERT OR IGNORE INTO draft_working_copies"
                "(draft_id,from_addr,recipient,cc,bcc,subject,body,saved_at) "
                "SELECT id,sender_addr,recipient,COALESCE(cc,''),COALESCE(bcc,''),subject,body,updated_at "
                "FROM drafts WHERE id=?", (did,))
            self.conn.execute(
                "UPDATE draft_working_copies SET from_addr=(SELECT sender_addr FROM drafts WHERE id=?) "
                "WHERE draft_id=? AND COALESCE(from_addr,'')=''", (did, did))
        self._revoke_authorizations(mine, commit=False)  # type: ignore[attr-defined]
        self.conn.execute(
            "UPDATE drafts SET files_purged=files_purged+(SELECT COUNT(*) FROM draft_attachments f "
            f"WHERE f.draft_id=drafts.id AND f.source_message_id IN ({marks})) WHERE id IN "
            f"(SELECT draft_id FROM draft_attachments WHERE source_message_id IN ({marks}))",
            (*ids, *ids))
        self.conn.execute(
            f"DELETE FROM draft_attachments WHERE source_message_id IN ({marks})", tuple(ids))

    def _refused(self, draft_id: int) -> DraftConflict:
        row = self._work_conn.execute(
            f"SELECT 1 FROM drafts WHERE id=? AND {_OPEN_SQL}", (int(draft_id),)
        ).fetchone()
        return DraftConflict("changed" if row is not None else "closed")

    def autosave_draft(
        self, draft_id: int, *, from_addr: str, recipient: str, cc: str, bcc: str,
        subject: str, body: str, expect_rev: int,
    ) -> int:
        """Keep the editor's text in the working copy; returns the new ``edit_rev``.
        The draft itself (state, author, text, files) is not touched. A reply draft keeps
        its own sender, recipient and subject."""
        did = int(draft_id)
        with self._draft_lock:
            try:
                # Runs on the page's event loop: a short wait, and the editor tries again.
                self._work_conn.execute(f"PRAGMA busy_timeout={self.AUTOSAVE_WAIT_MS}")
                cur = self._work_conn.execute(
                    f"UPDATE drafts SET edit_rev=edit_rev+1 WHERE id=? AND edit_rev=? AND {_OPEN_SQL}",
                    (did, int(expect_rev)),
                )
                if cur.rowcount != 1:
                    raise self._refused(did)
                row = self._work_conn.execute(
                    "SELECT message_id, sender_addr, recipient, subject FROM drafts WHERE id=?", (did,)
                ).fetchone()
                if row["message_id"] is not None:
                    if str(cc or "").strip() or str(bcc or "").strip():
                        raise ValueError("a reply under its mail has no Cc or Bcc")
                    from_addr, recipient, subject = row["sender_addr"], row["recipient"], row["subject"]
                self._work_conn.execute(
                    "INSERT OR REPLACE INTO draft_working_copies"
                    "(draft_id,from_addr,recipient,cc,bcc,subject,body,saved_at) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (did, str(from_addr or ""), str(recipient or ""), str(cc or ""), str(bcc or ""),
                     str(subject or ""), str(body or ""), _now()),
                )
                self._work_conn.commit()
            except BaseException:
                self._work_conn.rollback()
                raise
            finally:
                self._work_conn.execute("PRAGMA busy_timeout=5000")
        return int(expect_rev) + 1

    def save_draft_by_hand(
        self, draft_id: int, *, from_addr: str, recipient: str, cc: str, bcc: str,
        subject: str, body: str, expect_rev: int, new_state: str | None = None,
        guardrail_flags: dict | None = None, kind: str | None = None,
    ) -> int:
        """The owner's Save: write the text into the draft, drop the working copy and
        return the new ``edit_rev``. A reply draft keeps sender, recipient and subject."""
        did = int(draft_id)
        if kind is not None and kind not in _KINDS:
            raise ValueError("kind must be new, reply or forward")
        with self._draft_lock:
            try:
                row = self._work_conn.execute(
                    "SELECT message_id FROM drafts WHERE id=?", (did,)
                ).fetchone()
                if row is None:
                    raise DraftConflict("closed")
                reply = row["message_id"] is not None
                if new_state is not None and new_state not in (_REPLY_OPEN if reply else ("DRAFT",)):
                    raise ValueError("a saved draft stays open")
                sets = ["body=?", "edit_rev=edit_rev+1", "autosave_only=0", "updated_at=?"]
                vals: list[Any] = [str(body or ""), _now()]
                if reply:
                    if str(cc or "").strip() or str(bcc or "").strip():
                        raise ValueError("a reply under its mail has no Cc or Bcc")
                else:
                    sets += ["sender_addr=?", "recipient=?", "cc=?", "bcc=?", "subject=?"]
                    vals += [str(from_addr or "").strip(), str(recipient or "").strip(),
                             str(cc or "").strip(), str(bcc or "").strip(), str(subject or "")]
                    if kind is not None:
                        sets.append("compose_kind=?")
                        vals.append(kind)
                if new_state is not None:
                    sets.append("state=?")
                    vals.append(new_state)
                if guardrail_flags is not None:
                    sets.append("guardrail_flags=?")
                    vals.append(json.dumps(guardrail_flags))
                cur = self._work_conn.execute(
                    f"UPDATE drafts SET {','.join(sets)} WHERE id=? AND edit_rev=? AND {_OPEN_SQL}",
                    (*vals, did, int(expect_rev)),
                )
                if cur.rowcount != 1:
                    raise self._refused(did)
                self._work_conn.execute("DELETE FROM draft_working_copies WHERE draft_id=?", (did,))
                self._work_conn.commit()
            except BaseException:
                self._work_conn.rollback()
                raise
        return int(expect_rev) + 1

    def reply_to_full_editor(self, draft_id: int, from_addr: str, *, expect_rev: int) -> bool:
        """The reply under a mail goes on in the new-mail editor, where people can be added:
        the same draft, with its text, files and author, still an answer to that mail. It is
        hidden from machines until it is saved by hand (what they may read of a reply hangs on
        its mail), and a window still open on the old reply cannot write into it any more."""
        with self._draft_lock:
            with self._work_conn as conn:  # commits, or rolls back when it raises
                cur = conn.execute(
                    "UPDATE drafts SET about_message_id=message_id, message_id=NULL, compose_kind='reply', "
                    "sender_addr=?, state='DRAFT', updated_at=?, autosave_only=1, edit_rev=edit_rev+1, "
                    "human_opened_at=COALESCE(human_opened_at, ?) "
                    f"WHERE id=? AND message_id IS NOT NULL AND edit_rev=? AND state IN {_REPLY_OPEN_SQL}",
                    (from_addr, _now(), _now(), int(draft_id), int(expect_rev)))
        if cur.rowcount != 1:
            return False
        self.revoke_send_authorizations([int(draft_id)])  # type: ignore[attr-defined]
        return True

    def delete_open_draft(self, draft_id: int) -> bool:
        """The owner discards an open draft: a mail of their own is deleted, a reply
        is rejected. False (nothing changed) when it is not open any more."""
        did = int(draft_id)
        with self._draft_lock:
            row = self._work_conn.execute("SELECT message_id FROM drafts WHERE id=?", (did,)).fetchone()
            if row is None:
                return False
            try:
                if row["message_id"] is None:
                    done = self._work_conn.execute(
                        "DELETE FROM drafts WHERE id=? AND message_id IS NULL AND state='DRAFT'", (did,)
                    ).rowcount == 1
                else:
                    done = self._work_conn.execute(
                        f"UPDATE drafts SET state='REJECTED', updated_at=? "
                        f"WHERE id=? AND state IN {_REPLY_OPEN_SQL}", (_now(), did)
                    ).rowcount == 1
                if done:
                    self._work_conn.execute("DELETE FROM draft_working_copies WHERE draft_id=?", (did,))
                self._work_conn.commit()
            except BaseException:
                self._work_conn.rollback()
                raise
        return done

    # ------------------------------------------------------------------ reads
    def working_copy(self, draft_id: int) -> sqlite3.Row | None:
        """The autosaved text of a draft. Owner pages only: never a machine path."""
        with self._draft_lock:
            return self._work_conn.execute(
                "SELECT * FROM draft_working_copies WHERE draft_id=?", (int(draft_id),)
            ).fetchone()

    def draft_for_editor(self, draft_id: int) -> dict[str, Any] | None:
        """The draft as the owner's editor shows it (working copy over saved text)."""
        with self._draft_lock:
            row = self._work_conn.execute(
                f"SELECT *, {_OPEN_SQL} AS is_open FROM drafts WHERE id=?", (int(draft_id),)
            ).fetchone()
            if row is None:
                return None
            copy = self.working_copy(draft_id) if row["is_open"] else None
        out = dict(row)
        del out["is_open"]
        if copy is not None:
            for key in ("recipient", "cc", "bcc", "subject", "body"):
                out[key] = copy[key]
            out["sender_addr"] = copy["from_addr"]
        out["cc"], out["bcc"] = out["cc"] or "", out["bcc"] or ""
        out["from_addr"] = out["sender_addr"] or ""
        out["unsaved"] = copy is not None
        out["kind"] = out["compose_kind"] or ("reply" if out["message_id"] is not None else "new")
        out["about_message_id"] = out["about_message_id"] or out["message_id"]
        return out

    def list_open_drafts(self, view: str = "all", account: str = "", q: str = "") -> list[dict[str, Any]]:
        """Every open draft for the Drafts page, newest change first. ``view``: ``all``,
        ``yours`` or ``prepared`` (by an agent or MailForge's AI). A reply nobody typed in
        is left out; only the newest draft of a mail counts, the one its reader opens.
        ``account`` is a mailbox name; ``q`` finds its words in the addresses, subject and text."""
        if view not in ("all", "yours", "prepared"):
            raise ValueError("view must be all, yours or prepared")
        rows = self.conn.execute(
            "SELECT d.*, m.trashed AS m_trashed, m.purged_at AS m_purged, "
            "m.quarantined AS m_quarantined, m.screening_status AS m_screening, "
            "a.name AS m_mailbox, a.username AS m_username, "
            "w.draft_id AS w_id, w.from_addr AS w_from, w.recipient AS w_recipient, w.cc AS w_cc, "
            "w.bcc AS w_bcc, w.subject AS w_subject, w.body AS w_body, w.saved_at AS w_saved, "
            "(SELECT COUNT(*) FROM draft_attachments f WHERE f.draft_id=d.id) AS files, "
            "(SELECT outcome FROM sent_messages s WHERE s.draft_id=d.id ORDER BY s.id DESC LIMIT 1) AS tried "
            "FROM drafts d "
            "LEFT JOIN messages m ON m.id=COALESCE(d.message_id, d.about_message_id) "
            "LEFT JOIN accounts a ON a.id=m.account_id "
            "LEFT JOIN draft_working_copies w ON w.draft_id=d.id "
            "WHERE (d.message_id IS NULL AND d.state='DRAFT') OR "
            f"(d.message_id IS NOT NULL AND d.state IN {_REPLY_OPEN_SQL} "
            "AND d.id=(SELECT MAX(x.id) FROM drafts x WHERE x.message_id=d.message_id))"
        ).fetchall()
        accounts = {str(r["username"] or "").lower(): str(r["name"])
                    for r in self.conn.execute("SELECT name, username FROM accounts")}
        out: list[dict[str, Any]] = []
        for r in rows:
            copied = r["w_id"] is not None
            author = draft_author(r)
            untouched = not copied and not r["files"]
            if untouched and r["autosave_only"]:
                continue
            if (untouched and r["message_id"] is not None and author is None
                    and r["state"] == "DRAFT" and not r["edit_rev"] and r["updated_at"] == r["created_at"]):
                continue
            prepared = _prepared(r)
            if view != "all" and prepared != (view == "prepared"):
                continue

            def text(name: str, copy_name: str | None = None) -> str:
                return str(r[copy_name or f"w_{name}"] if copied else r[name] or "")

            sender = text("sender_addr", "w_from") or str(r["m_username"] or "")
            if r["message_id"] is not None:
                mailbox = str(r["m_mailbox"] or "")
            else:
                mailbox = accounts.get(sender.lower(), "")
            source = ""
            if r["m_trashed"] or r["m_purged"]:
                source = "trashed"
            elif r["m_screening"] is not None and (
                    r["m_quarantined"] or not ai_may_read(r["m_screening"])):
                source = "held"
            did = int(r["id"])
            out.append({
                "id": did,
                "message_id": r["message_id"],
                "kind": r["compose_kind"] or ("reply" if r["message_id"] is not None else "new"),
                "recipient": text("recipient"),
                "cc": text("cc"),
                "bcc": text("bcc"),
                "subject": text("subject"),
                "body": text("body"),
                "from_addr": sender,
                "mailbox": mailbox,
                "changed_at": max(str(r["w_saved"] or ""), str(r["updated_at"] or "")),
                "files": int(r["files"]),
                "author": author or "",
                "state": r["state"],
                "unsaved": copied,
                "source_state": source,
                "tried": str(r["tried"] or ""),  # FAILED or UNKNOWN: a send that did not end well
                "url": (f"/compose?draft_id={did}" if r["message_id"] is None
                        else f"/mail/{int(r['message_id'])}?draft=open"),
            })
        words = str(q or "").lower().split()
        if account or words:
            out = [d for d in out if (not account or d["mailbox"] == account) and all(
                w in " ".join((d["recipient"], d["cc"], d["bcc"], d["subject"], d["body"])).lower()
                for w in words)]
        out.sort(key=lambda d: (d["changed_at"], d["id"]), reverse=True)
        return out

    def open_draft_counts(self, account: str = "", q: str = "") -> dict[str, int]:
        rows = self.list_open_drafts("all", account, q)
        prepared = len(self.list_open_drafts("prepared", account, q))
        return {"all": len(rows), "yours": len(rows) - prepared, "prepared": prepared}

    def suggest_recipients(
        self, text: str, limit: int = 6, exclude: Iterable[str] = ()
    ) -> list[tuple[str, str]]:
        """``(address, name)`` to complete To/Cc/Bcc: the owner's contacts, then people the owner wrote to (from here or another program),
        then senders of readable mail the owner answered. Never an address only seen in
        incoming mail (a look-alike sender would be offered)."""
        needle = str(text or "").strip().lower()
        if not needle or limit < 1:
            return []
        answered = self.conn.execute(
            "SELECT from_addr, from_name FROM messages WHERE answered_at IS NOT NULL "
            "AND trashed=0 AND purged_at IS NULL AND quarantined=0 AND found_in_trash=0 "
            "AND COALESCE(NULLIF(TRIM(screening_status),''),'UNSCREENED') IN "
            f"({sql_status_list(AI_READABLE_STATUSES)}) ORDER BY answered_at DESC, id DESC"
        ).fetchall()
        names: dict[str, str] = {}
        senders: dict[str, str] = {}
        for r in answered:
            for addr in _addresses(r["from_addr"])[:1]:
                senders.setdefault(addr.lower(), addr)
                name = " ".join("".join(c for c in str(r["from_name"] or "") if c.isprintable()).split())
                if name:
                    names.setdefault(addr.lower(), name[:80])
        written: dict[str, list[Any]] = {}  # lower -> [last used, count, address]
        for r in self.conn.execute(
            "SELECT to_addrs, cc_addrs, bcc_addrs, created_at FROM sent_messages WHERE outcome='SENT' "
            f"UNION ALL SELECT to_addrs, cc_addrs, bcc_addrs, created_at FROM sent_copies c WHERE {NOT_OURS}"
        ):
            for field in ("to_addrs", "cc_addrs", "bcc_addrs"):
                for addr in _addresses(r[field]):
                    seen = written.setdefault(addr.lower(), ["", 0, addr])
                    seen[0] = max(seen[0], str(r["created_at"]))
                    seen[1] += 1
        book = {str(c["email"]).lower(): c for c in self.list_contacts()}  # type: ignore[attr-defined]
        names.update({k: str(c["name"]) for k, c in book.items() if c["name"]})
        ordered = [(str(c["email"]), k) for k, c in book.items()]
        ordered += [(v[2], k) for k, v in sorted(
            written.items(), key=lambda kv: (kv[1][0], kv[1][1]), reverse=True) if k not in book]
        ordered += [(addr, k) for k, addr in senders.items() if k not in written and k not in book]
        skip = {str(a).strip().lower() for a in exclude}
        out = [(addr, names.get(k, "")) for addr, k in ordered
               if k not in skip and (needle in k or needle in names.get(k, "").lower())]
        # What starts with the typed part comes before what only contains it.
        out.sort(key=lambda item: not (
            item[0].lower().startswith(needle)
            or any(w.startswith(needle) for w in (item[1].lower(), *item[1].lower().split()))))
        return out[: int(limit)]
