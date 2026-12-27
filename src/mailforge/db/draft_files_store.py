"""Stored files of drafts (see :mod:`mailforge.mail.draft_files`).

Mixed into :class:`mailforge.db.store.Store`. The bytes live in the database
next to the draft they belong to. Every write that has a rule (limits, owner
opened, agent ownership) puts that rule in the one SQL statement that writes.
"""

from __future__ import annotations

import hashlib
import mimetypes
import sqlite3
from datetime import datetime, timedelta, timezone

from ..mail import draft_files as _df
from ..mail.draft_files import (
    KEEP_DAYS,
    DraftFile,
    DraftFileError,
)

DRAFT_FILES_DDL = """
CREATE TABLE IF NOT EXISTS draft_attachments (
  id INTEGER PRIMARY KEY,
  draft_id INTEGER NOT NULL REFERENCES drafts(id) ON DELETE CASCADE,
  filename TEXT NOT NULL, size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL,
  added_by TEXT NOT NULL, created_at TEXT NOT NULL,
  allowed_at TEXT,
  content BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS draft_attachments_draft ON draft_attachments(draft_id);
"""

_OPEN_STATES = "('DRAFT','PENDING','BLOCKED','DEFERRED_NO_LLM')"
def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _draft_file(row: sqlite3.Row) -> DraftFile:
    return DraftFile(
        id=int(row["id"]),
        name=str(row["filename"]),
        size=int(row["size_bytes"]),
        sha256=str(row["sha256"]),
        added_by=str(row["added_by"]),
        allowed=bool(row["allowed_at"]),
    )


class DraftFilesStoreMixin:
    conn: sqlite3.Connection

    def _init_draft_files_schema(self) -> None:
        self.conn.executescript(DRAFT_FILES_DDL)
        sent = {r["name"] for r in self.conn.execute("PRAGMA table_info(sent_messages)")}
        if "files_json" not in sent:
            self.conn.execute("ALTER TABLE sent_messages ADD COLUMN files_json TEXT")
        kept = {r["name"] for r in self.conn.execute("PRAGMA table_info(draft_attachments)")}
        if "source_message_id" not in kept:
            self.conn.execute("ALTER TABLE draft_attachments ADD COLUMN source_message_id INTEGER")
        self.conn.commit()

    # ------------------------------------------------------------------ reads
    def list_draft_attachments(self, draft_id: int) -> list[DraftFile]:
        rows = self.conn.execute(
            "SELECT id,filename,size_bytes,sha256,added_by,allowed_at "
            "FROM draft_attachments WHERE draft_id=? ORDER BY id",
            (int(draft_id),),
        ).fetchall()
        return [_draft_file(r) for r in rows]

    def draft_attachments_content(self, draft_id: int) -> list[tuple[DraftFile, bytes]]:
        rows = self.conn.execute(
            "SELECT id,filename,size_bytes,sha256,added_by,allowed_at,content "
            "FROM draft_attachments WHERE draft_id=? ORDER BY id",
            (int(draft_id),),
        ).fetchall()
        return [(_draft_file(r), bytes(r["content"])) for r in rows]

    def draft_attachment_content(
        self, draft_id: int, attachment_id: int
    ) -> tuple[DraftFile, bytes] | None:
        row = self.conn.execute(
            "SELECT id,filename,size_bytes,sha256,added_by,allowed_at,content "
            "FROM draft_attachments WHERE id=? AND draft_id=?",
            (int(attachment_id), int(draft_id)),
        ).fetchone()
        return None if row is None else (_draft_file(row), bytes(row["content"]))

    # ----------------------------------------------------------------- writes
    def add_draft_attachment(
        self, draft_id: int, name: str, content: bytes, *, added_by: str = "user",
        source_message_id: int | None = None,
    ) -> DraftFile:
        """``source_message_id`` = the mail this file was copied from; purged with it."""
        blob = bytes(content)
        if not blob:
            raise DraftFileError("An empty file cannot be added to a draft.")
        clean = _df.clean_name(name)
        by = str(added_by or "user")
        is_agent = 1 if by.startswith("agent:") else 0
        size = len(blob)
        sha = hashlib.sha256(blob).hexdigest()
        now = _now()
        max_files = _df.MAX_FILES
        max_total = _df.MAX_TOTAL_BYTES
        agent_total = _df.MAX_AGENT_STORED_BYTES
        # Not on the shared connection: undoing a refusal there would also undo what
        # another thread has written and not committed yet, such as a send record.
        with self._draft_lock:  # type: ignore[attr-defined]
            conn = self._work_conn  # type: ignore[attr-defined]
            try:
                cur = conn.execute(
                    "INSERT INTO draft_attachments(draft_id,filename,size_bytes,sha256,added_by,"
                    "created_at,allowed_at,content,source_message_id) "
                    "SELECT :d,:name,:size,:sha,:by,:now,"
                    "CASE WHEN :agent=1 THEN NULL ELSE :now END,:content,:source "
                    "WHERE EXISTS (SELECT 1 FROM drafts WHERE id=:d AND state IN "
                    f"{_OPEN_STATES} AND (:agent=0 OR (author=:by AND human_opened_at IS NULL "
                    "AND COALESCE(human_edited,0)=0))) "
                    "AND (SELECT COUNT(*) FROM draft_attachments WHERE draft_id=:d) < :max_files "
                    "AND (SELECT COALESCE(SUM(size_bytes),0) FROM draft_attachments WHERE draft_id=:d) "
                    "+ :size <= :max_total "
                    "AND (:agent=0 OR (SELECT COALESCE(SUM(size_bytes),0) FROM draft_attachments) "
                    "+ :size <= :agent_total)",
                    {
                        "d": int(draft_id),
                        "name": clean,
                        "size": size,
                        "sha": sha,
                        "by": by,
                        "now": now,
                        "agent": is_agent,
                        "content": sqlite3.Binary(blob),
                        "max_files": max_files,
                        "max_total": max_total,
                        "agent_total": agent_total,
                        "source": source_message_id,
                    },
                )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        if cur.rowcount == 1:
            return DraftFile(
                id=int(cur.lastrowid),
                name=clean,
                size=size,
                sha256=sha,
                added_by=by,
                allowed=not is_agent,
            )
        raise DraftFileError(self._draft_attachment_refusal(
            int(draft_id), by, size, max_files, max_total, agent_total,
        ))

    def _draft_attachment_refusal(
        self, draft_id: int, by: str, size: int, max_files: int, max_total: int,
        agent_total: int,
    ) -> str:
        draft = self.conn.execute(
            "SELECT state,author,human_opened_at,COALESCE(human_edited,0) AS human_edited "
            "FROM drafts WHERE id=?",
            (draft_id,),
        ).fetchone()
        is_agent = by.startswith("agent:")
        if draft is None or str(draft["state"] or "").upper() not in {
            "DRAFT", "PENDING", "BLOCKED", "DEFERRED_NO_LLM",
        }:
            return "This draft can no longer be changed."
        if is_agent and not (
            str(draft["author"] or "") == by
            and draft["human_opened_at"] is None
            and int(draft["human_edited"] or 0) == 0
        ):
            return "This draft can no longer be changed."
        count, total = self.conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(size_bytes),0) FROM draft_attachments "
            "WHERE draft_id=?",
            (draft_id,),
        ).fetchone()
        if int(count) >= max_files:
            return f"A draft can carry at most {max_files} files."
        if int(total) + size > max_total:
            return f"Files on one draft may be {max_total // (1024 * 1024)} MB together."
        if is_agent:
            stored = self.conn.execute(
                "SELECT COALESCE(SUM(size_bytes),0) FROM draft_attachments"
            ).fetchone()[0]
            if int(stored) + size > agent_total:
                return (
                    f"Agent-added files are limited to "
                    f"{agent_total // (1024 * 1024)} MB in total."
                )
        return "This file could not be added to the draft."

    def rename_draft_attachment(self, draft_id: int, attachment_id: int, name: str) -> bool:
        row = self.conn.execute(
            "SELECT filename FROM draft_attachments WHERE id=? AND draft_id=?",
            (int(attachment_id), int(draft_id)),
        ).fetchone()
        if row is None:
            return False
        clean = _df.clean_name(name)
        old_stem, dot, old_ext = str(row["filename"]).rpartition(".")
        stem, new_dot, ext = clean.rpartition(".")
        # "Offer v1.2" has no ending of its own: ".2" is not a kind of file.
        # A system mime.types may list bare digits (man pages): those are not endings.
        keeps = bool(stem and new_dot) and (
            ext.lower() == old_ext.lower()
            or (not ext.isdigit() and mimetypes.guess_type(f"x.{ext}") != (None, None)))
        if old_stem and dot and old_ext and not keeps:
            clean = _df.clean_name(f"{clean}.{old_ext}")
        cur = self.conn.execute(
            "UPDATE draft_attachments SET filename=? WHERE id=? AND draft_id=? "
            "AND EXISTS (SELECT 1 FROM drafts WHERE id=? AND state IN "
            f"{_OPEN_STATES})",
            (clean, int(attachment_id), int(draft_id), int(draft_id)),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def remove_draft_attachment(
        self, draft_id: int, attachment_id: int, *, by: str = "user"
    ) -> bool:
        actor = str(by or "user")
        is_agent = 1 if actor.startswith("agent:") else 0
        cur = self.conn.execute(
            "DELETE FROM draft_attachments WHERE id=:id AND draft_id=:d "
            "AND EXISTS (SELECT 1 FROM drafts WHERE id=:d AND state IN "
            f"{_OPEN_STATES} AND (:agent=0 OR (author=:by AND human_opened_at IS NULL "
            "AND COALESCE(human_edited,0)=0))) "
            "AND (:agent=0 OR added_by=:by)",
            {
                "id": int(attachment_id),
                "d": int(draft_id),
                "agent": is_agent,
                "by": actor,
            },
        )
        self.conn.commit()
        return cur.rowcount == 1

    def allow_draft_attachment(self, draft_id: int, attachment_id: int, sha256: str) -> bool:
        cur = self.conn.execute(
            "UPDATE draft_attachments SET allowed_at=:now WHERE id=:id AND draft_id=:d "
            "AND sha256=:sha AND EXISTS (SELECT 1 FROM drafts WHERE id=:d AND state IN "
            f"{_OPEN_STATES})",
            {
                "now": _now(),
                "id": int(attachment_id),
                "d": int(draft_id),
                "sha": str(sha256),
            },
        )
        self.conn.commit()
        return cur.rowcount == 1

    def prune_draft_attachments(self, days: int = KEEP_DAYS) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        cur = self.conn.execute(
            "DELETE FROM draft_attachments WHERE draft_id IN "
            "(SELECT id FROM drafts WHERE state IN ('SENT','REJECTED') AND updated_at < ?)",
            (cutoff,),
        )
        self.conn.commit()
        return int(cur.rowcount)
