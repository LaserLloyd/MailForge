"""Store methods for triage: tags, New/Later/Done states, the search index,
undoable quick actions, the server move queue and per-sender image consent.

Mixed into :class:`mailforge.db.store.Store`; every method uses ``self.conn``.

States (column ``messages.triage_state``):

* ``new``   - arrived and not looked at yet. Opening a mail moves it to Later.
* ``later`` - opened (here, or read in another mail app) but not decided.
* ``done``  - decided: saved/archived, marked done, spam, deleted, replied to.

Read state on the server (``\\Seen``) follows: New = not seen; Later and Done
= seen. Nothing else about the state is written to the mail server.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterable

log = logging.getLogger(__name__)

STATES = ("new", "later", "done")

TRIAGE_DDL = """
CREATE TABLE IF NOT EXISTS message_tags (
  message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
  tag TEXT NOT NULL,
  confidence REAL NOT NULL DEFAULT 1.0,
  source TEXT NOT NULL,              -- rule|model|user|sender_rule
  reason TEXT,
  removed INTEGER NOT NULL DEFAULT 0, -- 1 = the person removed it; never re-added
  created_at TEXT NOT NULL,
  PRIMARY KEY(message_id, tag));
CREATE INDEX IF NOT EXISTS message_tags_tag ON message_tags(tag, removed, confidence);
CREATE TABLE IF NOT EXISTS message_facts (
  message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
  amount TEXT, amount_value REAL, currency TEXT, due_date TEXT, vendor TEXT,
  source TEXT, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sender_tag_rules (
  sender TEXT NOT NULL, tag TEXT NOT NULL,
  action TEXT NOT NULL CHECK (action IN ('add','remove')),
  created_at TEXT NOT NULL, PRIMARY KEY(sender, tag));
CREATE TABLE IF NOT EXISTS tag_queue (
  message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','done','failed','skipped')),
  attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, next_try_at TEXT,
  updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ui_actions (
  id INTEGER PRIMARY KEY, action TEXT NOT NULL, message_ids TEXT NOT NULL,
  before_json TEXT NOT NULL, created_at TEXT NOT NULL, undone_at TEXT);
CREATE TABLE IF NOT EXISTS server_moves (
  id INTEGER PRIMARY KEY,
  message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
  account_id INTEGER NOT NULL, from_folder TEXT NOT NULL, from_uid INTEGER NOT NULL,
  to_role TEXT NOT NULL, to_folder TEXT, message_id_header TEXT,
  reason TEXT, action_id INTEGER,
  status TEXT NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending','done','failed','cancelled')),
  due_at TEXT NOT NULL, new_uid INTEGER, error TEXT, attempts INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, done_at TEXT);
CREATE INDEX IF NOT EXISTS server_moves_due ON server_moves(status, due_at);
CREATE TABLE IF NOT EXISTS private_people (addr TEXT PRIMARY KEY, why TEXT, added_at TEXT);
CREATE TABLE IF NOT EXISTS image_allow (sender TEXT PRIMARY KEY, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS triage_meta (key TEXT PRIMARY KEY, value TEXT);
"""

TRIAGE_COLUMNS = {
    "triage_state": "TEXT NOT NULL DEFAULT 'new'",
    "state_at": "TEXT",
    "preview": "TEXT",
    "tagged_version": "INTEGER",
    "unsubscribe": "TEXT",
    "found_in_trash": "INTEGER NOT NULL DEFAULT 0",
    "move_target": "TEXT",
    # S8: what the mail needs from its reader, who said so, and a model's one-line summary.
    "needs": "TEXT",
    "needs_source": "TEXT",
    "needs_conf": "REAL",
    "needs_reason": "TEXT",
    "needs_asks": "INTEGER NOT NULL DEFAULT 0",
    "summary": "TEXT",
    "summary_asks": "INTEGER NOT NULL DEFAULT 0",
    # Later until a day (local YYYY-MM-DD): the mail comes back in Today then.
    "remind_on": "TEXT",
    # Private to the owner (privacy.py): no agent and no model sees who wrote it.
    "owner_private": "INTEGER NOT NULL DEFAULT 0",
    "private_rule": "TEXT",
    # When a reply was seen: the server's \\Answered flag, or one written in Compose here.
    "answered_at": "TEXT",
    # Reply-To, when it is not the sender: shown to the owner only, never used by itself.
    "reply_to_addrs": "TEXT",
    # The owner's star: the server's \\Flagged, both ways.
    "starred": "INTEGER NOT NULL DEFAULT 0",
    "star_sync_pending": "INTEGER NOT NULL DEFAULT 0",
}

#: Draft states that count as "a draft is ready for you" on a list row.
DRAFT_READY_STATES = ("DRAFT", "PENDING")

#: Days of read mail that land in Later (not Done) when states are first introduced.
MIGRATE_LATER_DAYS = 14


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


#: A claimed (running) server move older than this is taken as abandoned by a
#: crashed worker and may be claimed again.
CLAIM_TTL_S = 600


class MoveInProgress(RuntimeError):
    """A server move of this action is running at the provider right now."""


class UndoRefused(RuntimeError):
    """Undo would overwrite something newer, or cannot bring the mail back."""


def _claim_cutoff() -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=CLAIM_TTL_S)).isoformat()


class TriageStoreMixin:
    conn: sqlite3.Connection
    fts_tokenizer: str = ""

    # ------------------------------------------------------------------ schema
    def _init_triage_schema(self) -> None:
        self.conn.executescript(TRIAGE_DDL)
        present = {r["name"] for r in self.conn.execute("PRAGMA table_info(messages)")}
        for name, ddl in TRIAGE_COLUMNS.items():
            if name not in present:
                self.conn.execute(f"ALTER TABLE messages ADD COLUMN {name} {ddl}")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS msg_triage_state ON messages(triage_state, received_at DESC)"
        )
        self.conn.execute("CREATE INDEX IF NOT EXISTS msg_needs ON messages(needs)")
        sent = {r["name"] for r in self.conn.execute("PRAGMA table_info(sent_messages)")}
        if "followup_off" not in sent:  # 1 = the owner stopped waiting for an answer
            self.conn.execute(
                "ALTER TABLE sent_messages ADD COLUMN followup_off INTEGER NOT NULL DEFAULT 0")
        if "about_message_id" not in sent:  # the mail it answers, quotes or forwards; outlives the draft
            self.conn.execute("ALTER TABLE sent_messages ADD COLUMN about_message_id INTEGER")
        self._init_fts()
        if self.triage_meta("states_migrated") is None:
            self.migrate_states()
        self.conn.commit()

    def _init_fts(self) -> None:
        row = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='message_fts'"
        ).fetchone()
        if row is not None:
            self.fts_tokenizer = "trigram" if "trigram" in (row["sql"] or "") else "unicode61"
            return
        # trigram matches inside words and in Japanese/Chinese text, which has
        # no spaces; older SQLite builds lack it and fall back to unicode61.
        for tokenizer in ("trigram", "unicode61 remove_diacritics 2"):
            try:
                self.conn.execute(
                    "CREATE VIRTUAL TABLE message_fts USING fts5("
                    "sender, recipients, subject, body, attachments, "
                    f"tokenize='{tokenizer}')"
                )
                self.fts_tokenizer = tokenizer.split()[0]
                return
            except sqlite3.OperationalError:
                continue
        raise RuntimeError("SQLite has no FTS5 support")

    def triage_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM triage_meta WHERE key=?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    def set_triage_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO triage_meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        self.conn.commit()

    def migrate_states(self) -> dict[str, int]:
        """One-time mapping of the old read flag onto New/Later/Done.

        Saved, deleted and spam mail = Done; unread = New; read in the last
        :data:`MIGRATE_LATER_DAYS` days = Later; older read mail = Done. Purely
        local: nothing is written to the mail server.
        """
        cutoff = (datetime.now(timezone.utc) - timedelta(days=MIGRATE_LATER_DAYS)).isoformat()
        now = _now()
        c = self.conn
        c.execute(
            "UPDATE messages SET triage_state='done', state_at=? WHERE archived=1 OR trashed=1 "
            "OR purged_at IS NOT NULL OR screening_status='SPAM'",
            (now,),
        )
        c.execute(
            "UPDATE messages SET triage_state='new', state_at=? WHERE seen=0 AND archived=0 "
            "AND trashed=0 AND purged_at IS NULL AND screening_status!='SPAM'",
            (now,),
        )
        c.execute(
            "UPDATE messages SET triage_state=CASE WHEN datetime(received_at)>=datetime(?) "
            "THEN 'later' ELSE 'done' END, state_at=? WHERE seen=1 AND archived=0 AND trashed=0 "
            "AND purged_at IS NULL AND screening_status!='SPAM'",
            (cutoff, now),
        )
        c.execute(
            "INSERT INTO triage_meta(key,value) VALUES('states_migrated',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (now,),
        )
        c.commit()
        return self.state_counts(include_hidden=True)

    def mark_replied(self, message_id: int) -> None:
        """A reply to this mail went out through Compose (Reply all, another address)."""
        self.mark_reply_source_seen(int(message_id))
        self.conn.execute("UPDATE messages SET answered_at=COALESCE(answered_at,?) WHERE id=?",
                          (_now(), int(message_id)))
        self.conn.commit()

    def adopt_answered(self, account_id: int, folder: str, uids: Iterable[int]) -> int:
        """Mail answered in another program is dealt with: Done, once, as one change with
        Undo. A mail put back afterwards, or put away until a day, stays where the person put it.
        The first look at a folder finds old answers: there a mail the person put in New or Later
        stays too, because nobody knows which came first."""
        first = f"answered_seen:{int(account_id)}:{folder}"
        started = self.triage_meta(first) is not None
        ids = [int(r["id"]) for r in self.conn.execute(
            "SELECT id FROM messages WHERE account_id=? AND folder=? AND answered_at IS NULL "
            "AND uid IN (SELECT value FROM json_each(?))",
            (int(account_id), folder, json.dumps([int(u) for u in uids])))]
        if not ids:
            if not started:
                self.set_triage_meta(first, _now())
            return 0
        open_ids = [int(r["id"]) for r in self.conn.execute(
            "SELECT id FROM messages WHERE id IN (SELECT value FROM json_each(?)) AND remind_on IS NULL "
            "AND triage_state!='done' AND trashed=0 AND purged_at IS NULL", (json.dumps(ids),))]
        if not started:
            put = {int(r["id"]) for r in self.conn.execute(
                "SELECT DISTINCT j.value AS id FROM ui_actions u, json_each(u.message_ids) j "
                "WHERE u.undone_at IS NULL AND u.action IN ('new','later')")}
            open_ids = [i for i in open_ids if i not in put]  # they are open now, so that still holds
        before = self.snapshot(open_ids)
        self.conn.execute(
            "UPDATE messages SET answered_at=? WHERE id IN (SELECT value FROM json_each(?))",
            (_now(), json.dumps(ids)))
        for i in range(0, len(open_ids), 500):
            self.set_triage_state(open_ids[i:i + 500], "done", commit=False)
        self.conn.commit()
        if open_ids:
            self.finish_action(self.record_action("answered_elsewhere", open_ids, before, actor="mailforge"), open_ids)
            log.info("%d mail(s) answered in another program are Done", len(open_ids))
        if not started:
            self.set_triage_meta(first, _now())
        return len(open_ids)

    # ------------------------------------------------------------------ states
    def set_triage_state(
        self, message_ids: Iterable[int], state: str, *, commit: bool = True
    ) -> int:
        """Set New/Later/Done. New clears the read flag, Later/Done set it; the
        listener pushes the flag to the server (``seen_sync_pending``)."""
        if state not in STATES:
            raise ValueError(f"unknown state {state!r}")
        ids = [int(i) for i in message_ids]
        if not ids:
            return 0
        seen = 0 if state == "new" else 1
        ph = ",".join("?" for _ in ids)
        cur = self.conn.execute(
            "UPDATE messages SET triage_state=?, state_at=?, remind_on=NULL, "
            "seen_sync_pending=CASE WHEN seen!=? THEN 1 ELSE seen_sync_pending END, "
            "seen=? "
            f"WHERE id IN ({ph})",
            (state, _now(), seen, seen, *ids),
        )
        if commit:
            self.conn.commit()
            poke = getattr(self, "_poke_seen_sync", None)
            if poke:
                poke()
        return int(cur.rowcount)

    def set_reminder(self, message_ids: Iterable[int], day: str) -> int:
        """Later, until ``day`` (a local date, YYYY-MM-DD): out of the way now, back in
        Today on that day. Works from any place but Trash; the mail returns to the inbox."""
        when = date.fromisoformat(str(day)).isoformat()  # a bad date raises before any write
        given = [int(i) for i in message_ids]
        ids = [int(r["id"]) for r in self.conn.execute(
            "SELECT id FROM messages WHERE id IN (SELECT value FROM json_each(?)) AND trashed=0 "
            "AND purged_at IS NULL AND screening_status!='SPAM'", (json.dumps(given),))]
        if given and not ids:
            raise ValueError("mail in Trash or Spam cannot come back in Today; restore it first")
        if not ids:
            return 0
        self.set_triage_state(ids, "later", commit=False)
        ph = ",".join("?" for _ in ids)
        cur = self.conn.execute(
            f"UPDATE messages SET remind_on=?, archived=0 WHERE id IN ({ph})", (when, *ids))
        self.conn.commit()
        poke = getattr(self, "_poke_seen_sync", None)
        if poke:
            poke()
        return int(cur.rowcount)

    def stop_followup(self, sent_id: int, off: bool = True) -> None:
        """Stop (or resume) listing a sent mail as "no answer yet"."""
        self.conn.execute("UPDATE sent_messages SET followup_off=? WHERE id=?",
                          (1 if off else 0, int(sent_id)))
        self.conn.commit()

    def retag_outdated(self, limit: int = 50) -> int:
        """Re-run the tag rules on up to ``limit`` mails tagged by an older rules version
        (local, no model; your own tags and labels are never replaced). Returns how many."""
        from ..triage.tags import RULES_VERSION

        ids = [int(r["id"]) for r in self.conn.execute(
            "SELECT id FROM messages WHERE purged_at IS NULL AND tagged_version IS NOT NULL "
            "AND tagged_version<? ORDER BY id DESC LIMIT ?", (RULES_VERSION, int(limit)))]
        for mid in ids:
            self.apply_rule_tags(mid, commit=False)
        self.conn.commit()
        return len(ids)

    def _states_after_seen(self, ids: list[int], seen: bool) -> None:
        """Keep states in step with a read-flag change (no commit)."""
        if not ids:
            return
        ph = ",".join("?" for _ in ids)
        if seen:
            self.conn.execute(
                "UPDATE messages SET triage_state='later', state_at=? "
                f"WHERE triage_state='new' AND id IN ({ph})",
                (_now(), *ids),
            )
        else:
            self.conn.execute(
                "UPDATE messages SET triage_state='new', state_at=? "
                f"WHERE triage_state!='new' AND archived=0 AND trashed=0 AND id IN ({ph})",
                (_now(), *ids),
            )

    def state_counts(
        self, account_name: str | None = None, *, include_hidden: bool = False
    ) -> dict[str, int]:
        from .store import _INBOX_VISIBLE_SQL

        sql = (
            "SELECT m.triage_state AS s, COUNT(*) AS n FROM messages m "
            "JOIN accounts a ON a.id=m.account_id WHERE m.purged_at IS NULL "
            "AND m.found_in_trash=0 "
        )
        params: list[Any] = []
        if not include_hidden:
            sql += f"AND m.archived=0 AND m.trashed=0 AND {_INBOX_VISIBLE_SQL} "
        if account_name:
            sql += "AND a.name=? "
            params.append(account_name)
        sql += "GROUP BY m.triage_state"
        out = {s: 0 for s in STATES}
        for row in self.conn.execute(sql, params):
            out[str(row["s"])] = int(row["n"])
        return out

    # ------------------------------------------------------------------ index
    def index_message(self, message_id: int, *, commit: bool = True) -> None:
        """(Re)build one message's search-index row and its preview."""
        from ..mail.html_render import preview

        row = self.conn.execute(
            "SELECT id, from_addr, from_name, to_addrs, cc_addrs, subject, sanitized_text, "
            "purged_at FROM messages WHERE id=?",
            (int(message_id),),
        ).fetchone()
        self.conn.execute("DELETE FROM message_fts WHERE rowid=?", (int(message_id),))
        if row is None or row["purged_at"]:
            if commit:
                self.conn.commit()
            return
        names = [
            str(r["filename"] or "")
            for r in self.conn.execute(
                "SELECT filename FROM attachments WHERE message_id=?", (int(message_id),)
            )
        ]
        body = str(row["sanitized_text"] or "")
        self.conn.execute(
            "INSERT INTO message_fts(rowid, sender, recipients, subject, body, attachments) "
            "VALUES(?,?,?,?,?,?)",
            (
                int(message_id),
                f"{row['from_name'] or ''} {row['from_addr'] or ''}".strip(),
                f"{row['to_addrs'] or ''} {row['cc_addrs'] or ''}".strip(),
                str(row["subject"] or ""),
                body[:200_000],
                " ".join(names),
            ),
        )
        self.conn.execute(
            "UPDATE messages SET preview=? WHERE id=?", (preview(body, 160), int(message_id))
        )
        if commit:
            self.conn.commit()

    def unindex_messages(self, message_ids: Iterable[int]) -> None:
        """Remove purged mail from the index and its derived data (no commit)."""
        for mid in message_ids:
            self.conn.execute("DELETE FROM message_fts WHERE rowid=?", (int(mid),))
            self.conn.execute("DELETE FROM message_facts WHERE message_id=?", (int(mid),))
            self.conn.execute("DELETE FROM tag_queue WHERE message_id=?", (int(mid),))
            self.conn.execute("UPDATE messages SET preview=NULL WHERE id=?", (int(mid),))

    # ------------------------------------------------------------------ tags
    def sender_rules(self, sender: str) -> dict[str, str]:
        rows = self.conn.execute(
            "SELECT tag, action FROM sender_tag_rules WHERE sender=?",
            (str(sender or "").strip().lower(),),
        ).fetchall()
        return {str(r["tag"]): str(r["action"]) for r in rows}

    def write_auto_tags(
        self,
        message_id: int,
        hits: Iterable[tuple[str, float, str]],
        *,
        source: str,
        commit: bool = True,
    ) -> list[str]:
        """Store automatic tags. Never overrides a tag the person set or
        removed, and replaces only earlier tags of the same ``source``."""
        mid = int(message_id)
        msg = self.conn.execute("SELECT from_addr FROM messages WHERE id=?", (mid,)).fetchone()
        rules = self.sender_rules(msg["from_addr"] if msg else "")
        human = {
            str(r["tag"])
            for r in self.conn.execute(
                "SELECT tag FROM message_tags WHERE message_id=? AND (source IN ('user','sender_rule') "
                "OR removed=1)",
                (mid,),
            )
        }
        self.conn.execute(
            "DELETE FROM message_tags WHERE message_id=? AND source=? AND removed=0",
            (mid, source),
        )
        written: list[str] = []
        now = _now()
        for tag, confidence, reason in hits:
            if tag in human or rules.get(tag) == "remove":
                continue
            existing = self.conn.execute(
                "SELECT confidence, source FROM message_tags WHERE message_id=? AND tag=?",
                (mid, tag),
            ).fetchone()
            # An agent's tag (capped at 0.79, never counted by Taxes) must not
            # block a rule's tag; a rule or the owner's tag outranks it.
            agent_row = existing is not None and str(existing["source"] or "").startswith("agent:")
            if (existing is not None and float(existing["confidence"]) >= float(confidence)
                    and not (agent_row and not source.startswith("agent:"))):
                continue
            self.conn.execute(
                "INSERT INTO message_tags(message_id,tag,confidence,source,reason,removed,created_at) "
                "VALUES(?,?,?,?,?,0,?) ON CONFLICT(message_id,tag) DO UPDATE SET "
                "confidence=excluded.confidence, source=excluded.source, reason=excluded.reason",
                (mid, tag, float(confidence), source, str(reason)[:300], now),
            )
            written.append(tag)
        for tag, action in rules.items():
            if action == "add" and tag not in human:
                self.conn.execute(
                    "INSERT INTO message_tags(message_id,tag,confidence,source,reason,removed,created_at) "
                    "VALUES(?,?,1.0,'sender_rule',?,0,?) ON CONFLICT(message_id,tag) DO UPDATE SET "
                    "confidence=1.0, source='sender_rule', reason=excluded.reason, removed=0",
                    (mid, tag, "you tagged this sender", now),
                )
        if commit:
            self.conn.commit()
        return written

    def set_user_tag(
        self, message_id: int, tag: str, on: bool, *, remember_sender: bool = True
    ) -> None:
        """A person adds or removes a tag. Remembered as a sender rule, and never
        overwritten by a later automatic pass."""
        from ..triage.tags import TAGS

        if tag not in TAGS:
            raise ValueError(f"unknown tag {tag!r}")
        mid = int(message_id)
        now = _now()
        self.conn.execute(
            "INSERT INTO message_tags(message_id,tag,confidence,source,reason,removed,created_at) "
            "VALUES(?,?,1.0,'user',?,?,?) ON CONFLICT(message_id,tag) DO UPDATE SET "
            "confidence=1.0, source='user', reason=excluded.reason, removed=excluded.removed",
            (mid, tag, "set by you" if on else "removed by you", 0 if on else 1, now),
        )
        if remember_sender:
            row = self.conn.execute("SELECT from_addr FROM messages WHERE id=?", (mid,)).fetchone()
            sender = str(row["from_addr"] or "").strip().lower() if row else ""
            if sender:
                self.conn.execute(
                    "INSERT INTO sender_tag_rules(sender,tag,action,created_at) VALUES(?,?,?,?) "
                    "ON CONFLICT(sender,tag) DO UPDATE SET action=excluded.action, "
                    "created_at=excluded.created_at",
                    (sender, tag, "add" if on else "remove", now),
                )
        from ..triage import needs as N

        N.refresh_rule_needs(self, mid, commit=False)
        self.conn.commit()

    def tags_for(self, message_ids: Iterable[int]) -> dict[int, list[dict[str, Any]]]:
        ids = [int(i) for i in message_ids]
        out: dict[int, list[dict[str, Any]]] = {i: [] for i in ids}
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            ph = ",".join("?" for _ in chunk)
            for r in self.conn.execute(
                "SELECT message_id, tag, confidence, source, reason FROM message_tags "
                f"WHERE removed=0 AND message_id IN ({ph}) ORDER BY confidence DESC, tag",
                chunk,
            ):
                out[int(r["message_id"])].append(dict(r))
        return out

    def facts_for(self, message_ids: Iterable[int]) -> dict[int, dict[str, Any]]:
        ids = [int(i) for i in message_ids]
        out: dict[int, dict[str, Any]] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            ph = ",".join("?" for _ in chunk)
            for r in self.conn.execute(
                f"SELECT * FROM message_facts WHERE message_id IN ({ph})", chunk
            ):
                out[int(r["message_id"])] = dict(r)
        return out

    def tag_totals(self, account_name: str | None = None) -> dict[str, int]:
        """Live (not deleted) mail per tag, for the chips. Spam-screened mail is
        counted only under Likely spam."""
        sql = (
            "SELECT t.tag, COUNT(*) AS n FROM message_tags t JOIN messages m ON m.id=t.message_id "
            "JOIN accounts a ON a.id=m.account_id WHERE t.removed=0 AND m.trashed=0 "
            "AND m.purged_at IS NULL AND m.found_in_trash=0 "
            "AND (t.tag='spam' OR m.screening_status!='SPAM') "
            "AND (t.confidence>=0.6 OR t.source IN ('user','sender_rule')) "
        )
        params: list[Any] = []
        if account_name:
            sql += "AND a.name=? "
            params.append(account_name)
        sql += "GROUP BY t.tag"
        return {str(r["tag"]): int(r["n"]) for r in self.conn.execute(sql, params)}

    def apply_rule_tags(self, message_id: int, *, commit: bool = True) -> Any:
        """Run the deterministic tagger on one stored message and save the
        tags, the extracted facts and the rules version."""
        from ..mail import header_facts
        from ..triage import tags as T

        mid = int(message_id)
        row = self.conn.execute(
            "SELECT m.*, c.category FROM messages m LEFT JOIN classifications c "
            "ON c.message_id=m.id WHERE m.id=?",
            (mid,),
        ).fetchone()
        if row is None or row["purged_at"]:
            return None
        names = [
            str(r["filename"] or "")
            for r in self.conn.execute("SELECT filename FROM attachments WHERE message_id=?", (mid,))
        ]
        allow = getattr(self, "is_allowlisted", None)
        result = T.tag_message(
            subject=str(row["subject"] or ""),
            text=str(row["sanitized_text"] or ""),
            from_addr=str(row["from_addr"] or ""),
            from_name=str(row["from_name"] or ""),
            attachments=names,
            header_meta=header_facts.loads(row["header_meta"]),
            screening_status=str(row["screening_status"] or ""),
            category=str(row["category"] or ""),
            allowlisted=bool(allow(str(row["from_addr"] or "").lower())) if allow else False,
        )
        self.write_auto_tags(
            mid,
            [(h.tag, h.confidence, h.reason) for h in result.hits.values()],
            source="rule",
            commit=False,
        )
        if result.amount or result.due_date or result.vendor:
            self.conn.execute(
                "INSERT INTO message_facts(message_id,amount,amount_value,currency,due_date,vendor,"
                "source,updated_at) VALUES(?,?,?,?,?,?,'rule',?) ON CONFLICT(message_id) DO UPDATE "
                "SET amount=excluded.amount, amount_value=excluded.amount_value, "
                "currency=excluded.currency, due_date=excluded.due_date, vendor=excluded.vendor, "
                "source='rule', updated_at=excluded.updated_at WHERE message_facts.source!='user'",
                (mid, result.amount or None, result.amount_value, result.currency or None,
                 result.due_date or None, result.vendor or None, _now()),
            )
        self.conn.execute(
            "UPDATE messages SET tagged_version=? WHERE id=?", (T.RULES_VERSION, mid)
        )
        from ..triage import needs as N

        N.refresh_rule_needs(self, mid, commit=False)
        if result.uncertain():
            self.conn.execute(
                "INSERT INTO tag_queue(message_id,status,attempts,updated_at) VALUES(?, 'pending', 0, ?) "
                "ON CONFLICT(message_id) DO NOTHING",
                (mid, _now()),
            )
        if commit:
            self.conn.commit()
        return result

    # ------------------------------------------------------------------ needs
    def set_needs(
        self, message_id: int, label: str, confidence: float, source: str, reason: str = "",
        *, commit: bool = True,
    ) -> bool:
        """Store what a mail needs. A label from a lower source (rule < model <
        agent < the person) never replaces one from a higher source. Returns
        True when the label was written."""
        from ..triage import needs as N

        key = N.valid_label(label)
        if key is None:
            raise ValueError(f"unknown needs label {label!r}")
        src = str(source or "rule")[:80]
        mid = int(message_id)
        row = self.conn.execute("SELECT needs, needs_source FROM messages WHERE id=?", (mid,)).fetchone()
        if row is None:
            return False
        if row["needs"] and N.source_rank(row["needs_source"]) > N.source_rank(src):
            return False
        conf = max(0.0, min(float(confidence), 1.0))
        if N.source_rank(src) == 1:
            conf = min(conf, N.MODEL_MAX_CONFIDENCE)
        self.conn.execute(
            "UPDATE messages SET needs=?, needs_source=?, needs_conf=?, needs_reason=? WHERE id=?",
            (key, src, conf, str(reason or "")[:200], mid),
        )
        if commit:
            self.conn.commit()
        return True

    def needs_counts(self, state: str = "new", account_name: str | None = None) -> dict[str, int]:
        """Mail per needs label (and ``ready``: a draft is waiting) in one state,
        for the chips above the list. Mail with no stored label counts as FYI
        until the backfill labels it."""
        from .store import _INBOX_VISIBLE_SQL

        sql = (
            "SELECT COALESCE(m.needs,'fyi') AS n, COUNT(*) AS c FROM messages m "
            "JOIN accounts a ON a.id=m.account_id WHERE m.purged_at IS NULL AND m.found_in_trash=0 "
            f"AND m.archived=0 AND m.trashed=0 AND {_INBOX_VISIBLE_SQL} AND m.triage_state=? "
        )
        params: list[Any] = [state]
        if account_name:
            sql += "AND a.name=? "
            params.append(account_name)
        out = {k: 0 for k in ("reply", "pay", "file", "fyi", "junk")}
        for r in self.conn.execute(sql + "GROUP BY COALESCE(m.needs,'fyi')", params):
            if r["n"] in out:
                out[str(r["n"])] = int(r["c"])
        ph = ",".join("?" for _ in DRAFT_READY_STATES)
        ready_sql = (
            "SELECT COUNT(*) FROM messages m JOIN accounts a ON a.id=m.account_id WHERE "
            "m.purged_at IS NULL AND m.found_in_trash=0 AND m.archived=0 AND m.trashed=0 "
            f"AND {_INBOX_VISIBLE_SQL} AND m.triage_state=? "
            + ("AND a.name=? " if account_name else "")
            + f"AND (SELECT d.state FROM drafts d WHERE d.message_id=m.id ORDER BY d.id DESC LIMIT 1) IN ({ph})"
        )
        out["ready"] = int(self.conn.execute(
            ready_sql, [state] + ([account_name] if account_name else []) + list(DRAFT_READY_STATES)
        ).fetchone()[0])
        return out

    def ready_draft_for(self, message_id: int) -> Any | None:
        """The newest draft of a mail when it is ready for the person to open."""
        row = self.conn.execute(
            "SELECT d.* FROM drafts d JOIN messages m ON m.id=d.message_id WHERE d.message_id=? "
            "AND m.trashed=0 AND m.purged_at IS NULL ORDER BY d.id DESC LIMIT 1", (int(message_id),)
        ).fetchone()
        return row if row is not None and row["state"] in DRAFT_READY_STATES else None

    # ---- model passes: the queue, the daily count, the one-line summary
    def ai_calls_today(self, feature: str, today: str | None = None) -> int:
        key = f"aicalls:{feature}:{today or datetime.now().date().isoformat()}"
        value = self.triage_meta(key)
        try:
            return int(value or 0)
        except ValueError:
            return 0

    def note_ai_calls(self, feature: str, count: int, today: str | None = None) -> int:
        """Add ``count`` model requests to today's tally; older days are dropped."""
        day = today or datetime.now().date().isoformat()
        key = f"aicalls:{feature}:{day}"
        self.conn.execute(
            "INSERT INTO triage_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET "
            "value=CAST(COALESCE(value,0) AS INTEGER)+?",
            (key, str(int(count)), int(count)),
        )
        self.conn.execute(
            "DELETE FROM triage_meta WHERE key LIKE ? AND key<?", (f"aicalls:{feature}:%", key)
        )
        self.conn.commit()
        return self.ai_calls_today(feature, day)

    def _model_candidates(self, where: str, limit: int, *, allow_unscreened: bool = True) -> list[sqlite3.Row]:
        """Mail a model may be asked about. The screening gate is applied in SQL, before
        the LIMIT, so withheld mail can never crowd the pass out."""
        from ..security.inbound_screening import AI_READABLE_STATUSES, sql_status_list
        from .store import _INBOX_VISIBLE_SQL, _SCREEN

        statuses = set(AI_READABLE_STATUSES)
        if not allow_unscreened:
            statuses.discard("UNSCREENED")
        if not statuses:
            return []
        return self.conn.execute(
            "SELECT m.id, m.from_addr, m.subject, m.sanitized_text, m.screening_status, m.quarantined "
            "FROM messages m WHERE m.purged_at IS NULL AND m.found_in_trash=0 AND m.archived=0 "
            f"AND m.trashed=0 AND m.triage_state='new' AND m.quarantined=0 AND m.owner_private=0 AND {_INBOX_VISIBLE_SQL} "
            f"AND UPPER({_SCREEN}) IN ({sql_status_list(statuses)}) "
            f"AND {where} ORDER BY datetime(m.received_at) DESC LIMIT ?",
            (int(limit),),
        ).fetchall()

    def needs_candidates(self, limit: int = 8, *, allow_unscreened: bool = True) -> list[sqlite3.Row]:
        """New mail whose rule label is a guess and a model has not been asked
        about it too often. Withheld and held mail never qualifies; unscreened mail
        only when ``allow_unscreened`` (a local model), never for a hosted one."""
        from ..triage import needs as N

        return self._model_candidates(
            f"m.needs_source='rule' AND m.needs_conf<{N.SURE} AND m.needs_asks<{N.MAX_ASKS}", limit,
            allow_unscreened=allow_unscreened,
        )

    def summary_candidates(self, limit: int = 8, *, allow_unscreened: bool = True) -> list[sqlite3.Row]:
        """New mail worth a model summary: not junk, no extracted fact to show
        instead, no summary yet."""
        from ..triage import needs as N

        return self._model_candidates(
            "m.summary IS NULL AND m.summary_asks<" + str(N.MAX_ASKS)
            + " AND COALESCE(m.needs,'fyi')!='junk' "
            "AND NOT EXISTS (SELECT 1 FROM message_facts f WHERE f.message_id=m.id AND f.amount IS NOT NULL)",
            limit, allow_unscreened=allow_unscreened,
        )

    def bump_asks(self, column: str, message_ids: Iterable[int]) -> None:
        if column not in {"needs_asks", "summary_asks"}:
            raise ValueError(column)
        for mid in message_ids:
            self.conn.execute(f"UPDATE messages SET {column}={column}+1 WHERE id=?", (int(mid),))
        self.conn.commit()

    def set_summary(self, message_id: int, summary: str) -> None:
        from ..triage import needs as N

        text = N.clean_line(summary, 140)
        if text:
            self.conn.execute("UPDATE messages SET summary=? WHERE id=?", (text, int(message_id)))
            self.conn.commit()

    def on_ingested(self, message_id: int) -> None:
        """Everything triage needs once a message and its attachments are stored:
        index it, tag it, set its state from the read flag."""
        try:
            self.index_message(message_id, commit=False)
            self.apply_rule_tags(message_id, commit=False)
            self.conn.execute(
                "UPDATE messages SET triage_state=CASE WHEN seen=1 THEN 'later' ELSE 'new' END, "
                "state_at=? WHERE id=? AND state_at IS NULL",
                (_now(), int(message_id)),
            )
            self.conn.commit()
        except Exception:  # noqa: BLE001 — triage must never lose mail
            self.conn.rollback()
            log.exception("triage indexing failed for message %s", message_id)

    # ------------------------------------------------------------------ undo
    def snapshot(self, message_ids: Iterable[int]) -> list[dict[str, Any]]:
        ids = [int(i) for i in message_ids]
        out: list[dict[str, Any]] = []
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            ph = ",".join("?" for _ in chunk)
            for r in self.conn.execute(
                "SELECT id, seen, archived, trashed, trashed_at, triage_state, screening_status, "
                "screening_reason, screening_source, found_in_trash, server_deleted_at, "
                "spam_actor, trashed_by, remind_on "
                f"FROM messages WHERE id IN ({ph})",
                chunk,
            ):
                d = dict(r)
                d["tags"] = [
                    dict(t) for t in self.conn.execute(
                        "SELECT tag, confidence, source, reason, removed, created_at FROM "
                        "message_tags WHERE message_id=?", (int(r["id"]),)
                    )
                ]
                d["feedback_max"] = int(self.conn.execute(
                    "SELECT COALESCE(MAX(id),0) FROM message_screening_feedback WHERE message_id=?",
                    (int(r["id"]),),
                ).fetchone()[0])
                # Marking spam rejects open drafts; Undo brings them back.
                d["drafts"] = [
                    dict(x) for x in self.conn.execute(
                        "SELECT id, state, guardrail_flags FROM drafts WHERE message_id=? "
                        "AND state IN ('DRAFT','PENDING','BLOCKED','DEFERRED_NO_LLM')",
                        (int(r["id"]),),
                    )
                ]
                out.append(d)
        return out

    def record_action(
        self, action: str, message_ids: list[int], before: list[dict[str, Any]],
        *, actor: str = "user",
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO ui_actions(action,message_ids,before_json,created_at,actor) "
            "VALUES(?,?,?,?,?)",
            (action, json.dumps([int(i) for i in message_ids]), json.dumps(before), _now(),
             str(actor or "user")[:80]),
        )
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def finish_action(self, action_id: int, message_ids: Iterable[int]) -> None:
        """Remember how the action left the mail, so an Undo days later can tell whether
        anything was decided about it since."""
        self.conn.execute("UPDATE ui_actions SET after_json=? WHERE id=?",
                          (json.dumps(self.snapshot(message_ids)), int(action_id)))
        self.conn.commit()

    @staticmethod
    def _decided(snap: dict[str, Any]) -> tuple[Any, ...]:
        """What a person or an agent decided about a mail (not what a sync or a rule adds)."""
        return (snap["trashed"], snap["archived"], snap["screening_status"], snap["screening_source"], snap.get("remind_on"),
                int(snap.get("feedback_max", 0)),
                sorted((t["tag"], int(t["removed"])) for t in snap.get("tags", []) if t["source"] == "user"))

    def _changed_since(self, after: list[dict[str, Any]]) -> bool:
        now = {int(s["id"]): s for s in self.snapshot([int(s["id"]) for s in after])}
        for then in after:
            cur = now.get(int(then["id"]))
            if cur is None or self._decided(cur) != self._decided(then):
                return True
            if cur["triage_state"] != then["triage_state"] and (then["triage_state"], cur["triage_state"]) != (
                    "new", "later"):  # opening a new mail puts it in Later: no decision
                return True
        return False

    #: Test seam: called between the "is a move running" check and the cancel.
    _undo_gap_hook: Callable[[], None] | None = None

    def undo_action(self, action_id: int) -> int:
        """Put every message of one quick action back as it was, cancel its
        pending server moves and drop the spam rule it taught. Returns the
        number of messages restored (0 when already undone). Raises
        :class:`MoveInProgress` when a move of the action is running at the
        provider, and :class:`UndoRefused` when a later action changed the same
        mail, or a finished move cannot be reversed. (An agent's action skips
        those two checks here: :mod:`mailforge.agents.undo` compares the mail
        and reverses finished moves itself.) The whole undo holds the write
        lock (BEGIN IMMEDIATE), so a worker cannot claim a move between the
        check and the cancel."""
        self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            moved = self._undo_checks(int(action_id))
            restored = self._undo_locked(action_id)
        except BaseException:
            self.conn.rollback()
            raise
        for mid, folder in moved if restored else []:
            self.queue_server_move(mid, f"restore:{folder}", delay_s=0, reason="undo")
        return restored

    def _undo_checks(self, action_id: int) -> list[tuple[int, str]]:
        """Refuse an undo that would roll back newer work. Returns the finished server
        moves to reverse: ``(message id, folder it came from)``."""
        row = self.conn.execute(
            "SELECT message_ids, after_json FROM ui_actions WHERE id=? AND undone_at IS NULL "
            "AND actor NOT LIKE 'agent:%'", (action_id,)
        ).fetchone()
        if row is None:
            return []
        if self.conn.execute(
            "SELECT 1 FROM ui_actions u, json_each(u.message_ids) j WHERE u.id>? "
            "AND u.undone_at IS NULL AND j.value IN (SELECT value FROM json_each(?)) LIMIT 1",
            (action_id, row["message_ids"]),
        ).fetchone():
            raise UndoRefused("the mail was changed again after this, so nothing was put back")
        if row["after_json"] and self._changed_since(json.loads(row["after_json"])):
            raise UndoRefused("the mail was changed again after this, so nothing was put back")
        if self.conn.execute(
            "SELECT 1 FROM messages WHERE purged_at IS NOT NULL "
            "AND id IN (SELECT value FROM json_each(?)) LIMIT 1", (row["message_ids"],),
        ).fetchone():
            raise UndoRefused("the mail was permanently deleted and cannot be brought back")
        moved: list[tuple[int, str]] = []
        for mv in self.conn.execute(
            "SELECT v.message_id, v.from_folder, m.uid FROM server_moves v "
            "LEFT JOIN messages m ON m.id=v.message_id WHERE v.action_id=? AND v.status='done'",
            (action_id,),
        ).fetchall():
            if mv["message_id"] is None or mv["uid"] is None or int(mv["uid"]) <= 0:
                raise UndoRefused("the mail server did not say where it put the mail; "
                                  "move it back in your mail app")
            moved.append((int(mv["message_id"]), str(mv["from_folder"])))
        return moved

    def _undo_locked(self, action_id: int) -> int:
        row = self.conn.execute(
            "SELECT * FROM ui_actions WHERE id=? AND undone_at IS NULL", (int(action_id),)
        ).fetchone()
        if row is None:
            self.conn.rollback()
            return 0
        if self.conn.execute(
            "SELECT 1 FROM server_moves WHERE action_id=? AND status='pending' "
            "AND claimed_at IS NOT NULL AND claimed_at>=?", (int(action_id), _claim_cutoff()),
        ).fetchone():
            raise MoveInProgress("a move of this action is running at the provider; "
                                 "try again in a moment")
        if self._undo_gap_hook is not None:
            self._undo_gap_hook()
        before = json.loads(row["before_json"])
        after = {int(s["id"]): s.get("tags", []) for s in json.loads(row["after_json"] or "[]")}
        try:
            for snap in before:
                mid = int(snap["id"])
                self.conn.execute(
                    "UPDATE messages SET seen=?, seen_sync_pending=CASE WHEN seen!=? THEN 1 "
                    "ELSE seen_sync_pending END, archived=?, trashed=?, trashed_at=?, "
                    "triage_state=?, state_at=?, screening_status=?, screening_reason=?, "
                    "screening_source=?, found_in_trash=?, server_deleted_at=?, spam_actor=?, "
                    "trashed_by=?, remind_on=? WHERE id=? AND purged_at IS NULL",
                    (snap["seen"], snap["seen"], snap["archived"], snap["trashed"],
                     snap["trashed_at"], snap["triage_state"], _now(), snap["screening_status"],
                     snap["screening_reason"], snap["screening_source"],
                     snap.get("found_in_trash", 0), snap.get("server_deleted_at"),
                     snap.get("spam_actor"), snap.get("trashed_by"), snap.get("remind_on"), mid),
                )
                kept = after.get(mid) == snap.get("tags", [])  # the action touched no tag: leave newer ones
                if not kept:
                    self.conn.execute("DELETE FROM message_tags WHERE message_id=?", (mid,))
                for t in [] if kept else snap.get("tags", []):
                    self.conn.execute(
                        "INSERT INTO message_tags(message_id,tag,confidence,source,reason,removed,"
                        "created_at) VALUES(?,?,?,?,?,?,?)",
                        (mid, t["tag"], t["confidence"], t["source"], t["reason"], t["removed"],
                         t["created_at"]),
                    )
                self.conn.execute(
                    "DELETE FROM message_screening_feedback WHERE message_id=? AND id>?",
                    (mid, int(snap.get("feedback_max", 0))),
                )
                for d in snap.get("drafts", []):  # only those the spam mark rejected
                    self.conn.execute(
                        "UPDATE drafts SET state=?, guardrail_flags=?, updated_at=? WHERE id=? "
                        "AND state='REJECTED' AND json_valid(guardrail_flags) "
                        "AND json_extract(guardrail_flags,'$.reason')='human_screening'",
                        (d["state"], d["guardrail_flags"], _now(), int(d["id"])),
                    )
            self.conn.execute(
                "UPDATE server_moves SET status='cancelled', done_at=? WHERE action_id=? "
                "AND status='pending' AND (claimed_at IS NULL OR claimed_at<?)",
                (_now(), int(action_id), _claim_cutoff()),
            )
            self.conn.execute(
                "UPDATE ui_actions SET undone_at=? WHERE id=?", (_now(), int(action_id))
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        poke = getattr(self, "_poke_seen_sync", None)
        if poke:
            poke()
        return len(before)

    # ------------------------------------------------------------------ moves
    def queue_server_move(
        self,
        message_id: int,
        to_role: str,
        *,
        delay_s: float = 15.0,
        reason: str = "",
        action_id: int | None = None,
        undo_of_action: int | None = None,
    ) -> int | None:
        """Schedule moving a stored message to another folder at the provider
        (``receipts`` / ``payments`` / ``inbox``). Runs after ``delay_s`` so an
        Undo in the meantime cancels it without touching the server."""
        row = self.conn.execute(
            "SELECT account_id, folder, uid, message_id FROM messages WHERE id=? "
            "AND purged_at IS NULL AND uid IS NOT NULL",
            (int(message_id),),
        ).fetchone()
        if row is None:
            return None
        self.conn.execute(
            "UPDATE server_moves SET status='cancelled', done_at=? WHERE message_id=? "
            "AND status='pending' AND (claimed_at IS NULL OR claimed_at<?)",
            (_now(), int(message_id), _claim_cutoff()),
        )
        due = (datetime.now(timezone.utc) + timedelta(seconds=max(0.0, delay_s))).isoformat()
        cur = self.conn.execute(
            "INSERT INTO server_moves(message_id,account_id,from_folder,from_uid,to_role,"
            "message_id_header,reason,action_id,status,due_at,created_at,undo_of_action) "
            "VALUES(?,?,?,?,?,?,?,?, 'pending', ?, ?, ?)",
            (int(message_id), int(row["account_id"]), row["folder"], int(row["uid"]), to_role,
             row["message_id"], reason[:200], action_id, due, _now(), undo_of_action),
        )
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def due_server_moves(self, now_iso: str | None = None) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM server_moves WHERE status='pending' AND due_at<=? AND attempts<5 "
            "AND (claimed_at IS NULL OR claimed_at<?) ORDER BY account_id, id",
            (now_iso or _now(), _claim_cutoff()),
        ).fetchall()

    def claim_server_move(self, move_id: int) -> bool:
        """The worker takes a pending move (it is now 'running') before it
        touches the provider. False when it was cancelled, finished or claimed
        meanwhile: the worker must then leave it alone."""
        cur = self.conn.execute(
            "UPDATE server_moves SET claimed_at=? WHERE id=? AND status='pending' "
            "AND (claimed_at IS NULL OR claimed_at<?)",
            (_now(), int(move_id), _claim_cutoff()),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def record_server_move(
        self, move_id: int, *, ok: bool, to_folder: str = "", new_uid: int | None = None,
        error: str = "",
    ) -> None:
        """Finish a CLAIMED move. A move that is not running (cancelled by an
        Undo, already finished) is left exactly as it is."""
        move = self.conn.execute("SELECT * FROM server_moves WHERE id=?", (int(move_id),)).fetchone()
        if move is None or move["status"] != "pending" or move["claimed_at"] is None:
            return
        if ok:
            self.conn.execute(
                "UPDATE server_moves SET status='done', to_folder=?, new_uid=?, done_at=?, "
                "error=NULL, claimed_at=NULL WHERE id=? AND status='pending'",
                (to_folder, new_uid, _now(), int(move_id)),
            )
            if move["message_id"] is not None:
                try:
                    self.relocate_message(int(move["message_id"]), to_folder, new_uid, commit=False)
                except Exception as e:  # the server move happened: never claim it again
                    self.conn.rollback()
                    self.conn.execute(
                        "UPDATE server_moves SET status='done', to_folder=?, new_uid=?, done_at=?, "
                        "error=?, claimed_at=NULL WHERE id=? AND status='pending'",
                        (to_folder, new_uid, _now(),
                         f"moved at the server; the stored copy could not be updated: {e}"[:300],
                         int(move_id)),
                    )
                    self.conn.execute(
                        "UPDATE messages SET folder=?, uid=-id, move_target=NULL WHERE id=?",
                        (to_folder, int(move["message_id"])),
                    )
        else:
            self.conn.execute(
                "UPDATE server_moves SET attempts=attempts+1, error=?, claimed_at=NULL, "
                "status=CASE WHEN attempts+1>=5 THEN 'failed' ELSE status END "
                "WHERE id=? AND status='pending'",
                (error[:300], int(move_id)),
            )
            if int(move["attempts"]) + 1 >= 5:
                ref = move["undo_of_action"] if move["undo_of_action"] is not None else move["action_id"]
                if ref is not None:
                    self._record_undo_move_failed(
                        int(ref), error, undo=move["undo_of_action"] is not None)
                if move["undo_of_action"] is None and move["reason"] == "agent move" \
                        and move["message_id"] is not None:
                    # the mail did not move: it is not filed, so it is shown again
                    self.conn.execute(
                        "UPDATE messages SET archived=0, move_target=NULL WHERE id=? AND folder=?",
                        (int(move["message_id"]), move["from_folder"]),
                    )
        self.conn.commit()

    def _record_undo_move_failed(self, action_id: int, error: str, *, undo: bool = True) -> None:
        """A server move ran out of tries: say so as an ``error`` row in the
        owner's activity (for an Undo's move back, and for an agent's move)."""
        act = self.conn.execute("SELECT * FROM agent_actions WHERE id=?", (action_id,)).fetchone()
        if act is None:
            return
        reason = (
            ("the server move back failed after 5 tries; the mail is still where the action "
             f"left it: {error}") if undo else
            f"the server move failed after 5 tries; the mail was not moved: {error}"
        )
        self.conn.execute(
            "INSERT INTO agent_actions(ts,agent_id,key_id,op,capability,mailbox,message_ids,"
            "outcome,reason,after_json) VALUES(?,?,?,?,?,?,?,'error',?,?)",
            (_now(), act["agent_id"], None, "undo" if undo else act["op"],
             "implicit" if undo else act["capability"], act["mailbox"], act["message_ids"],
             reason[:500],
             json.dumps({"undo_of": action_id, "move_back": "failed"} if undo
                        else {"move_of": action_id, "move": "failed"})),
        )

    def relocate_message(
        self, message_id: int, folder: str, uid: int | None, *, commit: bool = True
    ) -> None:
        """The provider now holds this message at ``(folder, uid)``. ``uid`` is
        None when the server did not report it (no UIDPLUS): the row then keeps
        no UID, so nothing can ever act on a stale one. A different stored row that
        already holds ``(folder, uid)`` is resolved, never an error: the server's
        UID is the truth, so that row is a stale copy (same Message-ID: the
        duplicate is retired as purged; otherwise it only loses its UID)."""
        if uid is not None:
            me = self.conn.execute(
                "SELECT account_id, message_id FROM messages WHERE id=?", (int(message_id),)
            ).fetchone()
            if me is not None:
                for o in self.conn.execute(
                    "SELECT id, message_id FROM messages WHERE account_id=? AND folder=? AND uid=? "
                    "AND id!=?", (me["account_id"], folder, int(uid), int(message_id))
                ).fetchall():
                    dup = bool(me["message_id"]) and o["message_id"] == me["message_id"]
                    self.conn.execute(
                        "UPDATE messages SET uid=-id" + (", purged_at=COALESCE(purged_at, ?)" if dup else "")
                        + " WHERE id=?",
                        ((_now(), int(o["id"])) if dup else (int(o["id"]),)),
                    )
        self.conn.execute(
            "UPDATE messages SET folder=?, uid=?, move_target=NULL, seen_sync_pending=0 "
            "WHERE id=?",
            (folder, uid if uid is not None else -int(message_id), int(message_id)),
        )
        if commit:
            self.conn.commit()

    def find_moved_row(self, account_id: int, folder: str, message_id_header: str | None) -> int | None:
        """A stored row that is being moved INTO ``folder`` right now (so the
        listener must not ingest the arriving copy as new mail)."""
        if not message_id_header:
            return None
        row = self.conn.execute(
            "SELECT id FROM messages WHERE account_id=? AND message_id=? AND move_target=? "
            "AND purged_at IS NULL ORDER BY id DESC LIMIT 1",
            (int(account_id), message_id_header, folder),
        ).fetchone()
        return int(row["id"]) if row else None

    # ------------------------------------------------------------------ images
    def images_allowed(self, sender: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM image_allow WHERE sender=?", (str(sender or "").strip().lower(),)
        ).fetchone()
        return row is not None

    def set_images_allowed(self, sender: str, allowed: bool) -> None:
        s = str(sender or "").strip().lower()
        if not s:
            return
        if allowed:
            self.conn.execute(
                "INSERT OR IGNORE INTO image_allow(sender,created_at) VALUES(?,?)", (s, _now())
            )
        else:
            self.conn.execute("DELETE FROM image_allow WHERE sender=?", (s,))
        self.conn.commit()

    # ------------------------------------------------------------------ backfill
    def triage_backfill(
        self, progress: Callable[[str, int, int], None] | None = None, *, batch: int = 200
    ) -> dict[str, int]:
        """One-time (idempotent) catch-up for mail stored before triage existed:
        re-extract HTML bodies the old converter mangled, build previews and the
        search index, run the rule tagger. Local only; no network, no model."""
        from ..mail.html_render import extract_text
        from ..mail.normalize import normalize_email
        from ..triage.tags import RULES_VERSION

        stats = {"reextracted": 0, "indexed": 0, "tagged": 0}
        ids = [
            int(r["id"]) for r in self.conn.execute(
                "SELECT id FROM messages WHERE purged_at IS NULL ORDER BY id"
            )
        ]
        total = len(ids)
        for n, mid in enumerate(ids, 1):
            row = self.conn.execute(
                "SELECT raw_html, sanitized_text, tagged_version, quarantined FROM messages "
                "WHERE id=?", (mid,)
            ).fetchone()
            text = str(row["sanitized_text"] or "")
            html = row["raw_html"]
            # Text the old Markdown converter produced from HTML: table
            # scaffolding or bold markers. Plain-text mail is left alone.
            if html and ("| ---" in text or "|---" in text or "| |" in text or "**" in text):
                fresh = extract_text(html)
                if fresh:
                    ne = normalize_email(fresh, is_html=False)
                    self.conn.execute(
                        "UPDATE messages SET sanitized_text=?, link_count=? WHERE id=?",
                        (ne.text, len(ne.links), mid),
                    )
                    self.conn.execute("DELETE FROM message_links WHERE message_id=?", (mid,))
                    for symbol, target, display in ne.links:
                        self.conn.execute(
                            "INSERT INTO message_links(message_id,symbol,target,display_text) "
                            "VALUES(?,?,?,?)", (mid, symbol, target, display),
                        )
                    stats["reextracted"] += 1
            self.index_message(mid, commit=False)
            stats["indexed"] += 1
            if row["tagged_version"] != RULES_VERSION:
                self.apply_rule_tags(mid, commit=False)
                stats["tagged"] += 1
            if n % batch == 0 or n == total:
                self.conn.commit()
                if progress:
                    progress("backfill", n, total)
        self.set_triage_meta("backfill_done", _now())
        return stats
