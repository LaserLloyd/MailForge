"""Tables for learning from edits (see :mod:`mailforge.drafting`).

Mixed into :class:`mailforge.db.store.Store`. Everything is additive and local:

* ``draft_offers``: every draft that was OFFERED to the owner (written by the model, an
  agent or a template), with the text as offered.
* ``edit_pairs``: what the owner actually SENT for an offer. Written only after a
  successful send, and only when learning is on.
* ``style_notes``: short notes about the owner's wording, derived from the pairs by rules
  (``source = 'derived'``) or written by the owner (``'user'``). Each is visible and deletable.
* ``style_note_blocks``: a derived note the owner deleted, so the next pair does not
  bring the same note back.

Nothing here is ever sent anywhere by this module.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

LEARNING_DDL = """
CREATE TABLE IF NOT EXISTS draft_offers (
  id INTEGER PRIMARY KEY,
  draft_id INTEGER NOT NULL,
  message_id INTEGER,
  mailbox TEXT NOT NULL DEFAULT '',
  recipient TEXT NOT NULL DEFAULT '',
  recipient_domain TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT 'model',
  backend TEXT NOT NULL DEFAULT '',
  model TEXT NOT NULL DEFAULT '',
  offered_body TEXT NOT NULL,
  created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS draft_offers_draft ON draft_offers(draft_id, id);
CREATE TABLE IF NOT EXISTS edit_pairs (
  id INTEGER PRIMARY KEY,
  offer_id INTEGER NOT NULL UNIQUE REFERENCES draft_offers(id) ON DELETE CASCADE,
  sent_body TEXT NOT NULL,
  sent_at TEXT NOT NULL,
  similarity REAL NOT NULL DEFAULT 0,
  diff_json TEXT NOT NULL DEFAULT '{}',
  excluded INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS style_notes (
  id INTEGER PRIMARY KEY,
  scope TEXT NOT NULL CHECK (scope IN ('global','recipient','domain','kind')),
  scope_key TEXT NOT NULL DEFAULT '',
  rule TEXT NOT NULL DEFAULT '',
  sig TEXT NOT NULL DEFAULT '',
  text TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT 'derived',
  evidence INTEGER NOT NULL DEFAULT 0,
  pair_ids TEXT NOT NULL DEFAULT '[]',
  pinned INTEGER NOT NULL DEFAULT 0,
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS style_notes_scope ON style_notes(scope, scope_key);
CREATE TABLE IF NOT EXISTS style_note_blocks (
  scope TEXT NOT NULL,
  scope_key TEXT NOT NULL,
  rule TEXT NOT NULL,
  sig_sha TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(scope, scope_key, rule, sig_sha));
"""

#: Retention (plan section 4): pairs 180 days and at most 500; offers that never
#: became a pair, 60 days.
PAIR_DAYS = 180
PAIR_MAX = 500
UNUSED_OFFER_DAYS = 60

_SCOPE_RANK = {"recipient": 0, "domain": 1, "kind": 2, "global": 3}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sig_sha(sig: str) -> str:
    return hashlib.sha256(str(sig).encode("utf-8")).hexdigest()[:24]


class LearningStoreMixin:
    conn: sqlite3.Connection

    def _init_learning_schema(self) -> None:
        self.conn.executescript(LEARNING_DDL)
        self.conn.commit()

    # ------------------------------------------------------------- offers and pairs
    def learning_add_offer(self, *, draft_id: int, message_id: int | None, mailbox: str, recipient: str,
                           recipient_domain: str, kind: str, source: str, backend: str, model: str,
                           offered_body: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO draft_offers(draft_id,message_id,mailbox,recipient,recipient_domain,kind,source,"
            "backend,model,offered_body,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (int(draft_id), message_id, mailbox, recipient, recipient_domain, kind, source[:80], backend[:40],
             model[:80], offered_body, _now()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def learning_latest_offer(self, draft_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM draft_offers WHERE draft_id=? ORDER BY id DESC LIMIT 1", (int(draft_id),)
        ).fetchone()

    def learning_offers_for_draft(self, draft_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM draft_offers WHERE draft_id=? ORDER BY id", (int(draft_id),)
        ).fetchall()

    def learning_add_pair(self, offer_id: int, sent_body: str, similarity: float, diff: dict[str, Any]) -> int | None:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO edit_pairs(offer_id,sent_body,sent_at,similarity,diff_json) VALUES(?,?,?,?,?)",
            (int(offer_id), sent_body, _now(), float(similarity), json.dumps(diff, ensure_ascii=False)),
        )
        self.conn.commit()
        return int(cur.lastrowid) if cur.rowcount == 1 else None

    def learning_pairs(self, *, recipient: str | None = None, domain: str | None = None,
                       kind: str | None = None, limit: int = PAIR_MAX, since_id: int = 0,
                       allow_unscreened: bool = True) -> list[dict[str, Any]]:
        """Pairs that may be learned from (not excluded, source mail neither held nor quarantined).

        ``since_id`` keeps only newer pairs; ``allow_unscreened=False`` also drops pairs whose source
        mail screening has not looked at yet (what a hosted or platform model may be shown)."""
        from ..security.inbound_screening import ai_may_read, normalize_status

        sql = (
            "SELECT p.id AS pair_id, p.sent_body, p.sent_at, p.similarity, p.diff_json, p.excluded, "
            "o.id AS offer_id, o.draft_id, o.recipient, o.recipient_domain, o.kind, o.source, o.offered_body, "
            "o.message_id, m.quarantined AS m_quarantined, m.screening_status AS m_screening "
            "FROM edit_pairs p JOIN draft_offers o ON o.id=p.offer_id "
            "LEFT JOIN messages m ON m.id=o.message_id WHERE p.excluded=0 AND COALESCE(m.owner_private,0)=0 "
            "AND lower(COALESCE(o.recipient,'')) NOT IN (SELECT addr FROM private_people)"
        )
        args: list[Any] = []
        if recipient is not None:
            sql += " AND o.recipient=?"
            args.append(recipient)
        if domain is not None:
            sql += " AND o.recipient_domain=?"
            args.append(domain)
        if kind is not None:
            sql += " AND o.kind=?"
            args.append(kind)
        if since_id:
            sql += " AND p.id>?"
            args.append(int(since_id))
        sql += " ORDER BY p.id " + ("ASC" if since_id else "DESC") + " LIMIT ?"
        args.append(int(limit))
        out = []
        for r in self.conn.execute(sql, args).fetchall():
            d = dict(r)
            quarantined, status = d.pop("m_quarantined", 0), normalize_status(d.pop("m_screening", None))
            if d["message_id"] is not None and (
                quarantined or not ai_may_read(status) or (not allow_unscreened and status == "UNSCREENED")
            ):
                continue
            out.append(d)
        if not since_id:
            out.reverse()  # oldest first
        return out

    def learning_pair(self, pair_id: int) -> dict[str, Any] | None:
        r = self.conn.execute(
            "SELECT p.id AS pair_id, p.sent_body, p.sent_at, p.similarity, p.diff_json, p.excluded, "
            "o.recipient, o.recipient_domain, o.kind, o.source, o.offered_body "
            "FROM edit_pairs p JOIN draft_offers o ON o.id=p.offer_id WHERE p.id=?", (int(pair_id),)
        ).fetchone()
        return dict(r) if r else None

    def learning_exclude_pair(self, pair_id: int, excluded: bool = True) -> bool:
        cur = self.conn.execute("UPDATE edit_pairs SET excluded=? WHERE id=?", (1 if excluded else 0, int(pair_id)))
        self.conn.commit()
        return cur.rowcount == 1

    def learning_recent_sent(self, recipient: str, n: int = 2) -> list[str]:
        """The owner's own latest sent replies to this recipient (for examples)."""
        rows = self.conn.execute(
            "SELECT p.sent_body FROM edit_pairs p JOIN draft_offers o ON o.id=p.offer_id "
            "WHERE p.excluded=0 AND o.recipient=? ORDER BY p.id DESC LIMIT ?", (recipient, int(n))
        ).fetchall()
        return [str(r["sent_body"]) for r in rows]

    def learning_max_pair_id(self) -> int:
        return int(self.conn.execute("SELECT COALESCE(MAX(id),0) FROM edit_pairs").fetchone()[0])

    def learning_counts(self) -> dict[str, int]:
        c = self.conn
        return {
            "offers": c.execute("SELECT COUNT(*) FROM draft_offers").fetchone()[0],
            "pairs": c.execute("SELECT COUNT(*) FROM edit_pairs").fetchone()[0],
            "notes": c.execute("SELECT COUNT(*) FROM style_notes").fetchone()[0],
        }

    def learning_prune(self) -> None:
        """Retention: pairs 180 days and at most 500; unused offers 60 days."""
        cut = (datetime.now(timezone.utc) - timedelta(days=PAIR_DAYS)).isoformat()
        self.conn.execute("DELETE FROM edit_pairs WHERE sent_at < ?", (cut,))
        self.conn.execute(
            "DELETE FROM edit_pairs WHERE id NOT IN (SELECT id FROM edit_pairs ORDER BY id DESC LIMIT ?)",
            (PAIR_MAX,),
        )
        cut2 = (datetime.now(timezone.utc) - timedelta(days=UNUSED_OFFER_DAYS)).isoformat()
        self.conn.execute(
            "DELETE FROM draft_offers WHERE created_at < ? AND id NOT IN (SELECT offer_id FROM edit_pairs)", (cut2,)
        )
        self.conn.commit()

    # ------------------------------------------------------------------- notes
    def style_notes_all(self) -> list[sqlite3.Row]:
        rows = self.conn.execute("SELECT * FROM style_notes").fetchall()
        return sorted(rows, key=lambda r: (_SCOPE_RANK.get(r["scope"], 9), r["scope_key"], -int(r["pinned"]), int(r["id"])))

    def style_notes_for(self, scope: str, scope_key: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM style_notes WHERE scope=? AND scope_key=? ORDER BY id", (scope, scope_key)
        ).fetchall()

    def style_note(self, note_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM style_notes WHERE id=?", (int(note_id),)).fetchone()

    def style_note_blocked(self, scope: str, scope_key: str, rule: str, sig: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM style_note_blocks WHERE scope=? AND scope_key=? AND rule=? AND sig_sha=?",
            (scope, scope_key, rule, sig_sha(sig)),
        ).fetchone() is not None

    def style_note_insert(self, *, scope: str, scope_key: str, rule: str, sig: str, text: str, source: str,
                          evidence: int, pair_ids: list[int], pinned: bool = False) -> int:
        now = _now()
        cur = self.conn.execute(
            "INSERT INTO style_notes(scope,scope_key,rule,sig,text,source,evidence,pair_ids,pinned,enabled,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,1,?,?)",
            (scope, scope_key, rule, sig, text, source, int(evidence), json.dumps(list(pair_ids)),
             1 if pinned else 0, now, now),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def style_notes_by_source(self, source: str) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM style_notes WHERE source=? ORDER BY id", (source,)).fetchall()

    def style_note_refresh(self, note_id: int, *, sig: str, text: str, evidence: int, pair_ids: list[int]) -> None:
        self.conn.execute(
            "UPDATE style_notes SET sig=?, text=?, evidence=?, pair_ids=?, updated_at=? WHERE id=?",
            (sig, text, int(evidence), json.dumps(list(pair_ids)), _now(), int(note_id)),
        )
        self.conn.commit()

    def style_note_set_text(self, note_id: int, text: str) -> bool:
        """The owner's own wording: the note becomes his and derivation leaves it alone."""
        cur = self.conn.execute(
            "UPDATE style_notes SET text=?, source='user', updated_at=? WHERE id=?", (text, _now(), int(note_id))
        )
        self.conn.commit()
        return cur.rowcount == 1

    def style_note_set_flag(self, note_id: int, column: str, value: bool) -> bool:
        if column not in ("pinned", "enabled"):
            raise ValueError(column)
        cur = self.conn.execute(
            f"UPDATE style_notes SET {column}=?, updated_at=? WHERE id=?", (1 if value else 0, _now(), int(note_id))
        )
        self.conn.commit()
        return cur.rowcount == 1

    def style_note_delete(self, note_id: int, *, block: bool = True) -> bool:
        """Delete a note. A derived one is remembered as deleted so it does not come back."""
        row = self.style_note(note_id)
        if row is None:
            return False
        if block and row["rule"]:
            self.conn.execute(
                "INSERT OR IGNORE INTO style_note_blocks(scope,scope_key,rule,sig_sha,created_at) VALUES(?,?,?,?,?)",
                (row["scope"], row["scope_key"], row["rule"], sig_sha(row["sig"]), _now()),
            )
        self.conn.execute("DELETE FROM style_notes WHERE id=?", (int(note_id),))
        self.conn.commit()
        return True

    def style_note_remove(self, note_id: int) -> dict[str, Any] | None:
        """Delete a note the owner may still want back; returns what :meth:`style_note_put_back` needs."""
        row = self.style_note(note_id)
        if row is None:
            return None
        kept = {"row": dict(row), "was_blocked": bool(row["rule"]) and self.style_note_blocked(
            row["scope"], row["scope_key"], row["rule"], row["sig"])}
        return kept if self.style_note_delete(note_id) else None

    def style_note_put_back(self, kept: dict[str, Any]) -> bool:
        """Undo of :meth:`style_note_remove`: the same note, word for word, and no longer remembered as
        deleted (unless it already was before)."""
        row = kept["row"]
        if self.style_note(int(row["id"])) is not None:
            return False
        cols = list(row)
        self.conn.execute(f"INSERT INTO style_notes({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                          [row[c] for c in cols])
        if row["rule"] and not kept["was_blocked"]:
            self.conn.execute(
                "DELETE FROM style_note_blocks WHERE scope=? AND scope_key=? AND rule=? AND sig_sha=?",
                (row["scope"], row["scope_key"], row["rule"], sig_sha(row["sig"])),
            )
        self.conn.commit()
        return True

    def learning_forget_everything(self) -> None:
        for table in ("style_note_blocks", "style_notes", "edit_pairs", "draft_offers"):
            self.conn.execute(f"DELETE FROM {table}")
        self.conn.execute("DELETE FROM triage_meta WHERE key LIKE 'learnmodel:%'")
        self.conn.commit()
