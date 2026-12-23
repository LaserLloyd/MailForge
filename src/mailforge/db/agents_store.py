"""Tables and columns for keyed agents (see :mod:`mailforge.agents`).

Mixed into :class:`mailforge.db.store.Store`. Every change is additive, so an
older MailForge ignores these tables and columns.

* ``agents`` / ``agent_keys`` / ``agent_grants``: who may call, with which key,
  on which mailbox, for which capability. Keys are stored only as a SHA-256 of
  the whole key; the key itself is shown once when issued.
* ``agent_actions``: one row per agent call (reads and writes), with the state
  before and after for writes and what undoes them.
* ``drafts.author`` (``agent:<id>``), ``drafts.human_opened_at``,
  ``drafts.human_edited``: who wrote a draft and whether the owner has opened it
  (an agent may no longer edit it after that).
* ``messages.spam_actor`` / ``messages.trashed_by``: who marked spam or trashed a
  message. An agent's mark never puts mail on the immediate purge path.
* ``ui_actions.actor``: ``user`` or ``agent:<id>``.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

AGENTS_DDL = """
CREATE TABLE IF NOT EXISTS agents (
  id TEXT PRIMARY KEY,
  display_name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  disabled_at TEXT,
  limits_json TEXT);
CREATE TABLE IF NOT EXISTS agent_keys (
  id INTEGER PRIMARY KEY,
  agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
  key_id TEXT NOT NULL UNIQUE,
  secret_sha256 TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT, revoked_at TEXT, grace_until TEXT,
  last_used_at TEXT, last_used_peer TEXT);
CREATE TABLE IF NOT EXISTS agent_grants (
  agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
  mailbox TEXT NOT NULL,
  capability TEXT NOT NULL,
  granted_at TEXT NOT NULL,
  granted_by TEXT NOT NULL,
  scope_json TEXT,
  PRIMARY KEY(agent_id, mailbox, capability));
CREATE TABLE IF NOT EXISTS agent_actions (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  agent_id TEXT,
  key_id TEXT,
  op TEXT NOT NULL,
  capability TEXT,
  mailbox TEXT,
  message_ids TEXT,
  draft_id INTEGER,
  request_id TEXT,
  outcome TEXT NOT NULL CHECK (outcome IN ('ok','refused','error')),
  reason TEXT,
  before_json TEXT,
  after_json TEXT,
  undo_ref TEXT,
  undone_at TEXT,
  undone_by TEXT);
CREATE INDEX IF NOT EXISTS agent_actions_agent ON agent_actions(agent_id, ts);
"""

AGENT_COLUMNS = {
    "drafts": {
        "author": "TEXT",
        "human_opened_at": "TEXT",
        "human_edited": "INTEGER NOT NULL DEFAULT 0",
        "about_message_id": "INTEGER",  # Compose text that quotes or forwards this mail
    },
    "messages": {
        "spam_actor": "TEXT",
        "trashed_by": "TEXT",
    },
    "server_moves": {
        "claimed_at": "TEXT",
        "undo_of_action": "INTEGER",
    },
    "ui_actions": {
        "actor": "TEXT NOT NULL DEFAULT 'user'",
        "after_json": "TEXT",  # the same mail just after the action: a later Undo compares
    },
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class AgentsStoreMixin:
    conn: sqlite3.Connection

    def _init_agents_schema(self) -> None:
        self.conn.executescript(AGENTS_DDL)
        for table, cols in AGENT_COLUMNS.items():
            present = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for name, ddl in cols.items():
                if name not in present:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
        self.conn.commit()

    def mark_draft_human_opened(self, draft_id: int) -> None:
        """The owner opened this draft in an editor: agents may no longer edit it."""
        self.conn.execute(
            "UPDATE drafts SET human_opened_at=COALESCE(human_opened_at, ?) WHERE id=?",
            (_now(), int(draft_id)),
        )
        self.conn.commit()

    def mark_draft_human_edited(self, draft_id: int) -> None:
        self.conn.execute(
            "UPDATE drafts SET human_edited=1, human_opened_at=COALESCE(human_opened_at, ?) "
            "WHERE id=?",
            (_now(), int(draft_id)),
        )
        self.conn.commit()
