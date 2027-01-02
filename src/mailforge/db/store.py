"""Data-access layer — ALL SQL lives here (build spec §2).

Owns connection lifecycle, schema init (with ``chmod 0600`` at creation per
§0.6), optional sqlite-vec extension loading, and typed helpers for every
table. Higher layers never write SQL directly.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
from collections import Counter
import stat
from datetime import datetime, timedelta, timezone
from importlib import resources
from pathlib import Path
from typing import Any, Callable, Iterable

from .agents_store import AgentsStoreMixin
from .draft_files_store import DraftFilesStoreMixin
from .contacts_store import ContactsStoreMixin
from .draft_work_store import DraftWorkStoreMixin
from .sent_copies_store import SentCopiesStoreMixin
from .learning_store import LearningStoreMixin
from .triage_store import TriageStoreMixin
from ..security.inbound_screening import (
    AI_READABLE_STATUSES,
    INBOX_HIDDEN_STATUSES,
    QUESTIONABLE_STATUSES,
    sql_status_list,
)

# SQL fragments built from the screening constants, so a status added there
# is handled here without hunting literals. The AI gate is an ALLOWLIST: a
# row is AI-eligible only when its status is explicitly readable.
_SCREEN = "COALESCE(NULLIF(TRIM(m.screening_status),''),'UNSCREENED')"
_AI_READABLE_SQL = f"{_SCREEN} IN ({sql_status_list(AI_READABLE_STATUSES)})"
_QUESTIONABLE_SQL = f"m.screening_status IN ({sql_status_list(QUESTIONABLE_STATUSES)})"
_INBOX_VISIBLE_SQL = f"{_SCREEN} NOT IN ({sql_status_list(INBOX_HIDDEN_STATUSES)})"
# A rule classification (model_used 'rule:<name>') only files mail; once a
# human marks such a message content-related it still needs model triage.
_UNTRIAGED_SQL = "(c.message_id IS NULL OR COALESCE(c.model_used,'') LIKE 'rule:%')"
_SPAM_TAG_SQL = (
    "(UPPER(TRIM(COALESCE(c.category,'')))='SPAM' "
    "OR UPPER(TRIM(COALESCE(m.screening_status,'')))='SPAM')"
)

#: Everybody a sent mail went to: To, Cc and Bcc.
# No empty entry: the address parser answers nothing at all for "a@b.c,,".
_SENT_PEOPLE_SQL = ("(to_addrs || COALESCE(',' || NULLIF(cc_addrs,''),'') "
                    "|| COALESCE(',' || NULLIF(bcc_addrs,''),''))")

#: A draft is ACTIVE unless its source message is in Trash or purged. Trash
#: hides a draft without touching it (restore brings it back); purge retires it
#: (see ``Store.purge_messages``). Uses aliases ``d`` (drafts) and ``m`` (the
#: LEFT-JOINed source message); a manual draft has no source and is always active.
ACTIVE_DRAFT_SQL = "(d.message_id IS NULL OR (m.trashed=0 AND m.purged_at IS NULL))"

#: Draft states that are still open work (retired when the source is purged).
OPEN_DRAFT_STATES = ("DRAFT", "PENDING", "BLOCKED", "DEFERRED_NO_LLM")

log = logging.getLogger(__name__)

# Embedding dimension must match config LLM embedding model + vec0 column.
EMBED_DIM = 768

DraftState = str  # DRAFT|PENDING|APPROVED|REJECTED|SENT|BLOCKED|DEFERRED_NO_LLM

# Site id used for rows/columns that predate an explicit assignment and for
# schema defaults in NEW tables. Real ids come from config [sites].
DEFAULT_SITE_ID = "main"

# Live registry — config.load_settings() replaces this with the configured
# [sites] table. Kept module-level so CLI paths that touch the store before
# settings load still validate against a sane default.
VALID_SITES: frozenset[str] = frozenset({DEFAULT_SITE_ID})

# Legacy DBs (v0.1/v0.2) carry a hard-coded site_id CHECK constraint; the
# allowed ids are read back out of the stored DDL rather than assumed.
_SITE_CHECK_RE = re.compile(r"CHECK\s*\(\s*site_id\s+IN\s*\(([^)]*)\)", re.IGNORECASE)


def _addr_set(value: Any) -> set[str]:
    from email.utils import getaddresses

    text = str(value or "")
    out = {a.strip().lower() for _n, a in getaddresses([text.replace(";", ",")]) if "@" in a}
    return out


def register_sites(site_ids: Iterable[str]) -> None:
    """Install the configured site registry (called by config.load_settings)."""
    global VALID_SITES
    ids = frozenset(str(s).strip().lower() for s in site_ids if str(s).strip())
    if ids:
        VALID_SITES = ids


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _schema_sql() -> str:
    return resources.files("mailforge.db").joinpath("schema.sql").read_text("utf-8")


def validate_site_id(site_id: str) -> str:
    site = str(site_id or "").strip().lower()
    if site not in VALID_SITES:
        raise ValueError(f"site_id must be one of {sorted(VALID_SITES)}")
    return site


def default_site_id() -> str:
    """The site id to assume when a caller passes none."""
    if DEFAULT_SITE_ID in VALID_SITES:
        return DEFAULT_SITE_ID
    return sorted(VALID_SITES)[0] if VALID_SITES else DEFAULT_SITE_ID


#: Serialises audit-chain appends within this process (see append_audit_chained).
_AUDIT_APPEND_LOCK = threading.Lock()


#: SQLite primary result codes after which the open transaction cannot finish.
_FATAL_TX_CODES = frozenset({
    sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR,
})


class _Connection(sqlite3.Connection):
    """Rolls back when a statement fails because the database is locked or the disk is
    full. Python opens the transaction before the statement runs, so without this the
    connection stays inside it: every later read is stale and every later write answers
    "database is locked" until MailForge is restarted."""

    def _guarded(self, run: Callable[..., Any], *args: Any) -> Any:
        try:
            return run(*args)
        except sqlite3.OperationalError as e:
            code = getattr(e, "sqlite_errorcode", None)
            if code is not None and (code & 0xFF) in _FATAL_TX_CODES and self.in_transaction:
                super().rollback()
            raise

    def execute(self, *args: Any) -> sqlite3.Cursor:  # type: ignore[override]
        return self._guarded(super().execute, *args)

    def executemany(self, *args: Any) -> sqlite3.Cursor:  # type: ignore[override]
        return self._guarded(super().executemany, *args)

    def commit(self) -> None:
        self._guarded(super().commit)


#: True when no agent marked the row spam or trashed it (``{p}`` = table prefix).
_HUMAN_SPAM_SQL = (
    "COALESCE({p}spam_actor,'') NOT LIKE 'agent:%' "
    "AND COALESCE({p}trashed_by,'') NOT LIKE 'agent:%'"
)


class Store(
    TriageStoreMixin, AgentsStoreMixin, LearningStoreMixin, DraftFilesStoreMixin, DraftWorkStoreMixin,
    SentCopiesStoreMixin, ContactsStoreMixin,
):
    def __init__(self, db_path: str | Path):
        self.db_path = Path(os.path.expanduser(os.path.expandvars(str(db_path)))).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.vec_enabled = False
        existed = self.db_path.exists()
        # timeout=30: allow writers to wait up to 30 s for the write lock when
        # two IMAP listener threads backfill concurrently (default 5 s is too
        # short and causes "database is locked" during startup backfill).
        self.conn = sqlite3.connect(
            self.db_path, check_same_thread=False, timeout=30, factory=_Connection
        )
        self.conn.row_factory = sqlite3.Row
        self._draft_lock = threading.RLock()
        self._draft_conn: sqlite3.Connection | None = None
        # Explicit WAL + busy_timeout on EVERY connection (listener threads,
        # UI/graph, monitor, CLI): readers never block the writer, and a busy
        # writer waits instead of raising "database is locked" immediately.
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        # foreign_keys is per-connection; schema.sql only sets it on the
        # connection that runs init, so listener/monitor/CLI connections used
        # to run with ON DELETE CASCADE silently disabled.
        self.conn.execute("PRAGMA foreign_keys=ON")
        if not existed:
            # Restrict to owner read/write BEFORE writing any data (§0.6).
            os.chmod(self.db_path, stat.S_IRUSR | stat.S_IWUSR)
        self._load_vec()

    # ----- lifecycle -----
    def _load_vec(self) -> None:
        try:
            import sqlite_vec

            self.conn.enable_load_extension(True)
            sqlite_vec.load(self.conn)
            self.conn.enable_load_extension(False)
            self.vec_enabled = True
        except Exception as e:  # extension or wheel missing → RAG degrades
            log.info("sqlite-vec not available, vector search disabled: %s", e)

    def init_schema(self) -> None:
        # ``schema.sql`` creates indexes after ``CREATE TABLE IF NOT EXISTS``.
        # An older reference_documents table therefore needs its newly indexed
        # columns before the script runs, otherwise SQLite rejects the index.
        self._prepare_legacy_schema()
        self.conn.executescript(_schema_sql())
        self._migrate_schema()
        self._migrate_agent_notes_request_kind()
        self._retire_orphan_drafts()
        # Backstop: no translation outlives its message's body.
        self.conn.execute(
            "DELETE FROM message_translations WHERE message_id IN "
            "(SELECT id FROM messages WHERE purged_at IS NOT NULL OR quarantined=1)"
        )
        self._ensure_site_capacity()
        self._seed_response_templates()
        self._init_triage_schema()
        self._init_agents_schema()
        self._init_learning_schema()
        self._init_draft_files_schema()
        self._init_draft_work_schema()
        self._init_sent_copies_schema()
        self._init_contacts_schema()
        if self.vec_enabled:
            self.conn.execute(
                f"CREATE VIRTUAL TABLE IF NOT EXISTS chunk_embeddings "
                f"USING vec0(chunk_id INTEGER PRIMARY KEY, embedding FLOAT[{EMBED_DIM}]);"
            )
        # Guarantee 0600 even if the file pre-existed with looser perms.
        try:
            os.chmod(self.db_path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        self.conn.commit()

    def _retire_orphan_drafts(self) -> None:
        """One-time (idempotent) repair: open drafts of already-purged sources."""
        try:
            self._retire_drafts_of_purged(None)
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def _migrate_agent_notes_request_kind(self) -> None:
        """Widen ``agent_notes.kind`` to allow 'request' (SQLite cannot alter a
        CHECK, so rebuild the table once). Idempotent, and atomic: the rebuild
        runs in one explicit transaction, so a failure leaves the old table."""
        cols = ("id,site_id,author,kind,title,body,related_message_ids,created_at")
        names = {
            r["name"]
            for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "agent_notes_old" in names:
            # A previous non-atomic rebuild was cut short: finish the copy.
            self.conn.commit()
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                if "agent_notes" in names:
                    self.conn.execute(
                        f"INSERT OR IGNORE INTO agent_notes({cols}) "
                        f"SELECT {cols} FROM agent_notes_old"
                    )
                    self.conn.execute("DROP TABLE agent_notes_old")
                else:
                    self.conn.execute("ALTER TABLE agent_notes_old RENAME TO agent_notes")
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise
            names = {
                r["name"]
                for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        row = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='agent_notes'"
        ).fetchone()
        if row is None or "'request'" in (row["sql"] or ""):
            return
        self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute("ALTER TABLE agent_notes RENAME TO agent_notes_old")
            self.conn.execute(
                "CREATE TABLE agent_notes (id INTEGER PRIMARY KEY, site_id TEXT NOT NULL, "
                "author TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'observation' "
                "CHECK (kind IN ('observation','action','incident','context','request')), "
                "title TEXT NOT NULL, body TEXT NOT NULL, related_message_ids TEXT, "
                "created_at TEXT NOT NULL)"
            )
            self.conn.execute(
                f"INSERT INTO agent_notes({cols}) SELECT {cols} FROM agent_notes_old"
            )
            self.conn.execute("DROP TABLE agent_notes_old")
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS agent_notes_site ON agent_notes(site_id, id DESC)"
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def _prepare_legacy_schema(self) -> None:
        """Add columns needed by indexes declared in the current schema."""
        table = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reference_documents'"
        ).fetchone()
        if table is None:
            return
        present = {r["name"] for r in self.conn.execute("PRAGMA table_info(reference_documents)")}
        if "managed_key" not in present:
            self.conn.execute("ALTER TABLE reference_documents ADD COLUMN managed_key TEXT")
        if "content_sha256" not in present:
            self.conn.execute("ALTER TABLE reference_documents ADD COLUMN content_sha256 TEXT")
        self.conn.commit()

    def _migrate_schema(self) -> None:
        """Forward-only additive migrations for databases created by v0.1/v0.2."""

        def columns(table: str) -> set[str]:
            return {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}

        additions = {
            "accounts": {
                "site_id": f"TEXT NOT NULL DEFAULT '{DEFAULT_SITE_ID}'",
            },
            "messages": {
                "quarantined": "INTEGER NOT NULL DEFAULT 0",
                "quarantine_reason": "TEXT",
                "screening_status": "TEXT NOT NULL DEFAULT 'UNSCREENED'",
                "screening_reason": "TEXT",
                "screening_source": "TEXT NOT NULL DEFAULT 'AUTO_POLICY'",
                "trashed": "INTEGER NOT NULL DEFAULT 0",
                "trashed_at": "TEXT",
                "purged_at": "TEXT",
                "server_deleted_at": "TEXT",
                "server_delete_error": "TEXT",
                # Allowlisted header facts (auth verdicts, list/bulk markers)
                # as JSON; see mail/header_facts.py. Never free text.
                "header_meta": "TEXT",
                # Read-state sync: 1 => the local ``seen`` value has not been
                # pushed to the IMAP server yet (see mail/seen_sync.py).
                "seen_sync_pending": "INTEGER NOT NULL DEFAULT 0",
                "seen_sync_error": "TEXT",
            },
            "drafts": {
                "sender_addr": "TEXT",
                "site_id": f"TEXT NOT NULL DEFAULT '{DEFAULT_SITE_ID}'",
            },
            "chunks": {
                "site_id": f"TEXT NOT NULL DEFAULT '{DEFAULT_SITE_ID}'",
                "reference_document_id": "INTEGER REFERENCES reference_documents(id) ON DELETE CASCADE",
            },
            "reference_documents": {
                "managed_key": "TEXT",
                "content_sha256": "TEXT",
            },
            "mailbox_cursors": {
                "uidvalidity": "INTEGER",
            },
        }
        for table, wanted in additions.items():
            present = columns(table)
            for name, ddl in wanted.items():
                if name not in present:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS messages_seen_pending "
            "ON messages(account_id, folder) WHERE seen_sync_pending=1"
        )
        self.conn.execute("CREATE INDEX IF NOT EXISTS chunks_site ON chunks(site_id, source_kind)")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS chunks_reference_document ON chunks(reference_document_id)"
        )
        self.conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS reference_documents_managed "
            "ON reference_documents(managed_key) WHERE managed_key IS NOT NULL"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS msg_screening "
            "ON messages(screening_status, received_at DESC)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS msg_trash_retention "
            "ON messages(trashed, purged_at, trashed_at)"
        )
        # Retention clock starts when this version first runs, never earlier.
        # Mail deleted before the holding period existed has no trashed_at, and
        # falling back to received_at would make anything old enough due for
        # PERMANENT, provider-side deletion on the very first sweep — deleting
        # it under a policy its owner never agreed to. Idempotent: after this,
        # every trashed row has a stamp.
        self.conn.execute(
            "UPDATE messages SET trashed_at=? WHERE trashed=1 AND trashed_at IS NULL",
            (_now(),),
        )

    # DDL used to rebuild legacy tables whose site_id CHECK constraint would
    # reject a newly configured site. Must stay column-compatible with
    # schema.sql (same names/order is not required; INSERT is by column list).
    _SITE_TABLE_REBUILD_DDL = {
        "accounts": (
            "CREATE TABLE accounts (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, "
            "kind TEXT NOT NULL, host TEXT, port INTEGER, username TEXT, "
            f"site_id TEXT NOT NULL DEFAULT '{DEFAULT_SITE_ID}')"
        ),
        "drafts": (
            "CREATE TABLE drafts (id INTEGER PRIMARY KEY, message_id INTEGER REFERENCES messages(id), "
            "thread_id TEXT NOT NULL, recipient TEXT NOT NULL, subject TEXT, body TEXT, "
            f"sender_addr TEXT, site_id TEXT NOT NULL DEFAULT '{DEFAULT_SITE_ID}', state TEXT NOT NULL, "
            "guardrail_flags TEXT, created_at TEXT, updated_at TEXT, approved_by TEXT, "
            "approved_at TEXT, sent_at TEXT)"
        ),
        "chunks": (
            "CREATE TABLE chunks (id INTEGER PRIMARY KEY, source_kind TEXT, source_id TEXT, "
            f"thread_id TEXT, text TEXT, token_count INTEGER, site_id TEXT NOT NULL DEFAULT '{DEFAULT_SITE_ID}', "
            "reference_document_id INTEGER REFERENCES reference_documents(id) ON DELETE CASCADE)"
        ),
        "reference_documents": (
            "CREATE TABLE reference_documents (id INTEGER PRIMARY KEY, site_id TEXT NOT NULL, "
            "filename TEXT NOT NULL, stored_path TEXT NOT NULL, mime_type TEXT, managed_key TEXT, "
            "content_sha256 TEXT, size_bytes INTEGER NOT NULL DEFAULT 0, "
            "status TEXT NOT NULL DEFAULT 'UPLOADED' "
            "CHECK (status IN ('UPLOADED','INDEXING','READY','ERROR')), "
            "error_text TEXT, chunk_count INTEGER NOT NULL DEFAULT 0, "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        ),
        "response_templates": (
            "CREATE TABLE response_templates (id INTEGER PRIMARY KEY, site_id TEXT NOT NULL, "
            "name TEXT NOT NULL, category TEXT NOT NULL DEFAULT 'General', "
            "subject TEXT NOT NULL DEFAULT '', body TEXT NOT NULL, "
            "shortcut TEXT NOT NULL DEFAULT '', is_system INTEGER NOT NULL DEFAULT 0, "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(site_id, name))"
        ),
    }

    @staticmethod
    def _site_check_accepts(table_sql: str) -> bool:
        """True when a stored table DDL imposes no site CHECK, or its CHECK
        already lists every configured site."""
        match = _SITE_CHECK_RE.search(table_sql)
        if match is None:
            return True
        allowed = {
            item.strip().strip("'\"").lower()
            for item in match.group(1).split(",")
            if item.strip()
        }
        return VALID_SITES <= allowed

    def _ensure_site_capacity(self) -> None:
        """Rebuild legacy tables whose hard-coded site CHECK would reject a
        configured site. No-op (and zero risk) when no such CHECK exists or it
        already accepts every configured site."""
        needs_rebuild = [
            row["name"]
            for row in self.conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='table'"
            )
            if row["name"] in self._SITE_TABLE_REBUILD_DDL
            and not self._site_check_accepts(row["sql"] or "")
        ]
        if not needs_rebuild:
            return
        log.warning(
            "Rebuilding %s to accept configured sites %s",
            needs_rebuild,
            sorted(VALID_SITES),
        )
        self.conn.commit()
        self.conn.execute("PRAGMA foreign_keys=OFF")
        try:
            # Canonical SQLite table-rebuild order (create tmp -> copy -> drop
            # old -> rename tmp) so foreign-key clauses in OTHER tables keep
            # pointing at the original table name.
            with self.conn:  # one transaction for the whole rebuild
                self.conn.execute("BEGIN IMMEDIATE")  # DDL alone would not open one
                for table in needs_rebuild:
                    tmp = f"{table}__rebuild"
                    # Left behind by a rebuild an older version could not finish.
                    self.conn.execute(f"DROP TABLE IF EXISTS {tmp}")
                    info = self.conn.execute(f"PRAGMA table_info({table})").fetchall()
                    cols = [r["name"] for r in info]
                    col_list = ",".join(cols)
                    ddl = self._SITE_TABLE_REBUILD_DDL[table].replace(
                        f"CREATE TABLE {table} ", f"CREATE TABLE {tmp} ", 1
                    )
                    self.conn.execute(ddl)
                    # Columns added since the DDL above was written (drafts.author, ...).
                    have = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({tmp})")}
                    for r in info:
                        if r["name"] not in have:
                            self.conn.execute(
                                f"ALTER TABLE {tmp} ADD COLUMN {r['name']} {r['type']}"
                                + (" NOT NULL" if r["notnull"] else "")
                                + (f" DEFAULT {r['dflt_value']}" if r["dflt_value"] is not None else "")
                            )
                    self.conn.execute(
                        f"INSERT INTO {tmp}({col_list}) SELECT {col_list} FROM {table}"
                    )
                    self.conn.execute(f"DROP TABLE {table}")
                    self.conn.execute(f"ALTER TABLE {tmp} RENAME TO {table}")
        finally:
            self.conn.execute("PRAGMA foreign_keys=ON")
        # Recreate the indexes the renamed tables carried.
        self.conn.executescript(_schema_sql())
        self._migrate_schema()

    def _seed_response_templates(self) -> None:
        """Seed the packaged example templates — first run only.

        Existing databases are never touched: if the table already holds a row
        the seed is skipped entirely, so edited/deleted templates stay edited
        and deleted across upgrades. A fresh DB gets one copy of
        :data:`response_templates.EXAMPLE_TEMPLATES` per configured site.
        """
        from ..response_templates import default_templates_for

        existing = self.conn.execute(
            "SELECT 1 FROM response_templates LIMIT 1"
        ).fetchone()
        if existing is not None:
            return
        templates = [t for site in sorted(VALID_SITES) for t in default_templates_for(site)]
        now = _now()
        self.conn.executemany(
            "INSERT INTO response_templates("
            "site_id,name,category,subject,body,shortcut,is_system,created_at,updated_at"
            ") VALUES(?,?,?,?,?,?,1,?,?) "
            "ON CONFLICT(site_id,name) DO NOTHING",
            [
                (
                    template.site_id,
                    template.name,
                    template.category,
                    template.subject,
                    template.body,
                    template.shortcut,
                    now,
                    now,
                )
                for template in templates
            ],
        )

    def close(self) -> None:
        self._close_draft_work()
        self.conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ----- accounts -----
    def upsert_account(
        self,
        name: str,
        kind: str,
        host: str,
        port: int,
        username: str,
        site_id: str = DEFAULT_SITE_ID,
    ) -> int:
        site = validate_site_id(site_id or default_site_id())
        cur = self.conn.execute(
            "INSERT INTO accounts(name,kind,host,port,username,site_id) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET kind=excluded.kind, host=excluded.host, "
            "port=excluded.port, username=excluded.username, site_id=excluded.site_id",
            (name, kind, host, port, username, site),
        )
        self.conn.commit()
        # NEVER trust lastrowid after an upsert: when the ON CONFLICT branch
        # UPDATEs, SQLite leaves lastrowid at whatever the failed insert
        # attempted, which silently returns the id of a DIFFERENT account and
        # duplicates every message ingested under it.
        row = self.conn.execute("SELECT id FROM accounts WHERE name=?", (name,)).fetchone()
        if row is not None:
            return int(row["id"])
        return int(cur.lastrowid or 0)

    def account_id(self, name: str) -> int | None:
        row = self.conn.execute("SELECT id FROM accounts WHERE name=?", (name,)).fetchone()
        return row["id"] if row else None

    def list_accounts(self, kind: str | None = None) -> list[sqlite3.Row]:
        if kind is None:
            return self.conn.execute("SELECT * FROM accounts ORDER BY site_id,name").fetchall()
        return self.conn.execute(
            "SELECT * FROM accounts WHERE kind=? ORDER BY site_id,name", (kind,)
        ).fetchall()

    def get_account_for_message(self, message_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT a.* FROM accounts a JOIN messages m ON m.account_id=a.id WHERE m.id=?",
            (int(message_id),),
        ).fetchone()

    # ----- messages -----
    def insert_message(self, **f: Any) -> int | None:
        """Insert a message; returns row id, or None if the (account,folder,uid)
        already exists (idempotent ingest)."""
        cols = (
            "account_id folder uid message_id thread_id from_addr from_name to_addrs "
            "cc_addrs subject received_at raw_html sanitized_text has_attachments link_count "
            "quarantined quarantine_reason screening_status screening_reason screening_source "
            "header_meta owner_private private_rule"
        ).split()
        f.setdefault("quarantined", 0)
        f["owner_private"] = 1 if f.get("owner_private") else 0
        f.setdefault("screening_status", "UNSCREENED")
        f.setdefault("screening_source", "AUTO_POLICY")
        try:
            cur = self.conn.execute(
                f"INSERT INTO messages({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                tuple(f.get(c) for c in cols),
            )
            self.conn.commit()
            return cur.lastrowid
        except sqlite3.IntegrityError as e:
            # CRITICAL: the failed INSERT already opened an implicit write
            # transaction and took SQLite's write lock. Without this rollback
            # the connection holds that lock forever, every other connection
            # gets "database is locked", and the WAL can never checkpoint.
            self.conn.rollback()
            if "UNIQUE" in str(e).upper():
                return None  # duplicate UID — already ingested
            # NOT NULL / CHECK / FK: a real defect, not a duplicate. Raising lets
            # the listener log it and retry instead of advancing past the
            # message as if it had already been stored.
            raise

    def get_message(self, message_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()

    def get_message_for_site(self, message_id: int, site_id: str) -> sqlite3.Row | None:
        site = validate_site_id(site_id)
        return self.conn.execute(
            "SELECT m.*, a.name AS account_name, a.username AS account_username, "
            "a.site_id FROM messages m JOIN accounts a ON a.id=m.account_id "
            "WHERE m.id=? AND a.site_id=?",
            (int(message_id), site),
        ).fetchone()

    def message_uids(self, account_id: int, folder: str) -> set[int]:
        rows = self.conn.execute(
            "SELECT uid FROM messages WHERE account_id=? AND folder=?",
            (int(account_id), folder),
        ).fetchall()
        return {int(r["uid"]) for r in rows if r["uid"] is not None}

    def mailbox_cursor(self, account_id: int, folder: str) -> int | None:
        row = self.conn.execute(
            "SELECT last_uid FROM mailbox_cursors WHERE account_id=? AND folder=?",
            (int(account_id), folder),
        ).fetchone()
        return int(row["last_uid"]) if row is not None else None

    def set_mailbox_cursor(self, account_id: int, folder: str, last_uid: int) -> None:
        self.conn.execute(
            "INSERT INTO mailbox_cursors(account_id,folder,last_uid,updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(account_id,folder) DO UPDATE SET "
            "last_uid=MAX(last_uid,excluded.last_uid),updated_at=excluded.updated_at",
            (int(account_id), folder, max(0, int(last_uid)), _now()),
        )
        self.conn.commit()

    def mailbox_uidvalidity(self, account_id: int, folder: str) -> int | None:
        row = self.conn.execute(
            "SELECT uidvalidity FROM mailbox_cursors WHERE account_id=? AND folder=?",
            (int(account_id), folder),
        ).fetchone()
        return int(row["uidvalidity"]) if row is not None and row["uidvalidity"] is not None else None

    def set_mailbox_uidvalidity(self, account_id: int, folder: str, value: int) -> None:
        """Record UIDVALIDITY on an existing cursor row (no-op without one)."""
        self.conn.execute(
            "UPDATE mailbox_cursors SET uidvalidity=? WHERE account_id=? AND folder=?",
            (int(value), int(account_id), folder),
        )
        self.conn.commit()

    # ----- translations (translate.py; display-only, never fed to any AI) -----
    #: Rows whose mail is gone from a renumbered folder get a UID above this: valid in the
    #: 32-bit range, far beyond what a server has issued, unique per row.
    GONE_UID_BASE = 4_000_000_000

    def reset_mailbox_cursor(self, account_id: int, folder: str, last_uid: int, uidvalidity: int) -> None:
        """Start the cursor over under a new UIDVALIDITY (it may go DOWN, which
        :meth:`set_mailbox_cursor` never allows). One statement: both or neither."""
        self.conn.execute(
            "INSERT INTO mailbox_cursors(account_id,folder,last_uid,updated_at,uidvalidity) "
            "VALUES(?,?,?,?,?) ON CONFLICT(account_id,folder) DO UPDATE SET last_uid=excluded.last_uid, "
            "updated_at=excluded.updated_at, uidvalidity=excluded.uidvalidity",
            (int(account_id), folder, max(0, int(last_uid)), _now(), int(uidvalidity)))
        self.conn.commit()

    def renumber_folder(self, account_id: int, folder: str, on_server: dict[int, str],
                        who: dict[int, tuple[str, str]] | None = None) -> set[int]:
        """Point the stored rows of ``folder`` at the server's new UIDs, by Message-ID.
        ``on_server`` = {new uid: Message-ID}; ``who`` = {new uid: (sender, received_at)}, which
        tells mails with one Message-ID apart (a sender can reuse somebody's). A row that stays
        ambiguous is not matched: collecting a mail twice is harmless, acting on the wrong one is
        not. All or nothing. Returns the matched new UIDs."""
        def ident(value: Any) -> str:  # older rows hold a long id as it came: folded
            return "".join(str(value or "").split())

        by_ident: dict[str, list[int]] = {}
        for uid in sorted(on_server):
            if ident(on_server[uid]):
                by_ident.setdefault(ident(on_server[uid]), []).append(uid)
        # Of two copies with one Message-ID the live one gets the live number.
        rows = self.conn.execute(
            "SELECT id, message_id, from_addr, received_at FROM messages WHERE account_id=? AND folder=? "
            "AND server_deleted_at IS NULL "  # gone from the server: it must not claim a number there
            "ORDER BY (purged_at IS NOT NULL), trashed, uid DESC",
            (int(account_id), folder)).fetchall()
        # Mail without a Message-ID is known by its sender and date, when that names one mail.
        nameless: dict[tuple[str, str], list[int]] = {}
        for uid in sorted(on_server):
            if not ident(on_server[uid]) and (who or {}).get(uid):
                nameless.setdefault((who or {})[uid], []).append(uid)
        mine = Counter((str(r["from_addr"] or ""), str(r["received_at"] or "")) for r in rows
                       if not ident(r["message_id"]))
        held = Counter(ident(r["message_id"]) for r in rows)
        copies = {k: len(uids) for k, uids in by_ident.items()}
        matched: set[int] = set()
        try:
            # Two steps: a new UID may still be another row's old one (UNIQUE).
            self.conn.execute(
                "UPDATE messages SET uid=?+id WHERE account_id=? AND folder=?",
                (self.GONE_UID_BASE, int(account_id), folder))
            # A queued move must not name another mail by its old number either.
            self.conn.execute(
                "UPDATE server_moves SET from_uid=?+message_id WHERE account_id=? AND from_folder=? "
                "AND status='pending' AND message_id IS NOT NULL",
                (self.GONE_UID_BASE, int(account_id), folder))
            for r in rows:
                key = ident(r["message_id"])
                me = (str(r["from_addr"] or ""), str(r["received_at"] or ""))
                if not key:
                    free = nameless.get(me, [])
                    if len(free) != 1 or mine[me] != 1:
                        continue
                else:
                    free = by_ident.get(key, [])
                if not free:
                    continue
                if not key or copies[key] == held[key] == 1:
                    uid = free.pop()
                else:
                    same = [u for u in free if (who or {}).get(u) == me]
                    if same:
                        uid = same[-1]
                    elif copies[key] == held[key]:
                        uid = free[-1]  # as many there as here: rows come newest first, so the newest
                    else:
                        continue
                    free.remove(uid)
                self.conn.execute("UPDATE messages SET uid=? WHERE id=?", (uid, int(r["id"])))
                self.conn.execute(
                    "UPDATE server_moves SET from_uid=? WHERE message_id=? AND from_folder=? "
                    "AND status='pending'", (uid, int(r["id"]), folder))
                matched.add(uid)
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise
        return matched

    def get_translation(self, message_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM message_translations WHERE message_id=?", (int(message_id),)
        ).fetchone()

    def save_translation(
        self,
        message_id: int,
        *,
        status: str,
        source_language: str | None = None,
        subject: str | None = None,
        body: str | None = None,
        truncated: bool = False,
        model: str | None = None,
        error: str | None = None,
    ) -> None:
        if status not in {"done", "english", "failed"}:
            raise ValueError(f"unknown translation status: {status}")
        # Conditional on the message still being live and not quarantined: a
        # model call can take a while, and a purge (own connection, own thread)
        # may have shredded the body meanwhile — its translation must not
        # reappear after it.
        self.conn.execute(
            "INSERT INTO message_translations (message_id,status,source_language,subject,body,"
            "truncated,model,attempts,error,updated_at) "
            "SELECT ?,?,?,?,?,?,?,1,?,? FROM messages "
            "WHERE id=? AND purged_at IS NULL AND quarantined=0 "
            "ON CONFLICT(message_id) DO UPDATE SET status=excluded.status,"
            "source_language=excluded.source_language,subject=excluded.subject,"
            "body=excluded.body,truncated=excluded.truncated,model=excluded.model,"
            "attempts=message_translations.attempts+1,error=excluded.error,"
            "updated_at=excluded.updated_at",
            (
                int(message_id), status, source_language, subject, body,
                1 if truncated else 0, model, error, _now(), int(message_id),
            ),
        )
        self.conn.commit()

    def translation_candidates(
        self,
        *,
        statuses: Iterable[str],
        since_iso: str,
        max_attempts: int = 3,
        retry_after_iso: str = "",
        limit: int = 20,
    ) -> list[sqlite3.Row]:
        """Messages that may need a translation: never quarantined, purged or
        trashed, screened into one of ``statuses``, received since
        ``since_iso``, and either never looked at or a failed attempt that is
        old enough to retry."""
        wanted = sorted({str(x).upper() for x in statuses})
        if not wanted:
            return []
        status_sql = sql_status_list(wanted)  # validates: fixed identifiers only
        return self.conn.execute(
            "SELECT m.id, m.subject, m.sanitized_text FROM messages m "
            "LEFT JOIN message_translations t ON t.message_id=m.id "
            "WHERE m.quarantined=0 AND m.owner_private=0 AND m.purged_at IS NULL AND m.trashed=0 "
            f"AND {_SCREEN} IN ({status_sql}) "
            "AND datetime(m.received_at) >= datetime(?) "
            "AND (t.message_id IS NULL OR (t.status='failed' AND t.attempts < ? "
            "AND t.updated_at < ?)) "
            "ORDER BY datetime(m.received_at) DESC, m.id DESC LIMIT ?",
            (since_iso, int(max_attempts), retry_after_iso, max(1, min(int(limit), 200))),
        ).fetchall()

    def unprocessed_message_ids(self, limit: int = 200) -> list[int]:
        rows = self.conn.execute(
            "SELECT m.id FROM messages m "
            "LEFT JOIN classifications c ON c.message_id=m.id "
            "LEFT JOIN drafts d ON d.message_id=m.id "
            f"WHERE {_UNTRIAGED_SQL} AND d.id IS NULL "
            "AND m.archived=0 AND m.trashed=0 AND m.owner_private=0 "
            f"AND {_AI_READABLE_SQL} "
            "ORDER BY datetime(m.received_at) DESC, m.id DESC LIMIT ?",
            (max(1, min(int(limit), 1000)),),
        ).fetchall()
        return [int(r["id"]) for r in rows]

    def account_username(self, account_id: int | None) -> str | None:
        """Mailbox address for an ``accounts`` row (None if unknown)."""
        if account_id is None:
            return None
        row = self.conn.execute(
            "SELECT username FROM accounts WHERE id=?", (int(account_id),)
        ).fetchone()
        return str(row["username"]) if row and row["username"] else None

    def message_pk_for_uid(self, account_id: int, folder: str, uid: int) -> int | None:
        row = self.conn.execute(
            "SELECT id FROM messages WHERE account_id=? AND folder=? AND uid=?",
            (int(account_id), folder, int(uid)),
        ).fetchone()
        return int(row["id"]) if row else None

    def message_needs_processing(self, message_pk: int) -> bool:
        """True when a stored message never reached triage (no classification,
        no draft) and is eligible for it — the per-row twin of
        :meth:`unprocessed_message_ids`."""
        row = self.conn.execute(
            "SELECT 1 FROM messages m "
            "LEFT JOIN classifications c ON c.message_id=m.id "
            "LEFT JOIN drafts d ON d.message_id=m.id "
            f"WHERE m.id=? AND {_UNTRIAGED_SQL} AND d.id IS NULL "
            "AND m.archived=0 AND m.trashed=0 AND m.owner_private=0 "
            f"AND {_AI_READABLE_SQL} LIMIT 1",
            (int(message_pk),),
        ).fetchone()
        return row is not None

    def thread_messages(self, thread_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM messages WHERE thread_id=? ORDER BY received_at", (thread_id,)
        ).fetchall()

    def list_received(
        self,
        limit: int = 200,
        account_name: str | None = None,
        q: str | None = None,
        site_id: str | None = None,
        unseen_only: bool = False,
        today_only: bool = False,
        urgent_only: bool = False,
        needs_reply_only: bool = False,
        needs_action_only: bool = False,
        quarantined_only: bool = False,
        questionable_only: bool = False,
        spam_only: bool = False,
        include_spam: bool = False,
        message_tag: str | None = None,
        archived_only: bool = False,
        trashed_only: bool = False,
        drafted_only: bool = False,
        offset: int = 0,
        ai_caller: bool = False,
        triage_state: str | None = None,
        triage_tag: str | None = None,
        found_in_trash: bool = False,
        id_in: Iterable[int] | None = None,
        any_place: bool = False,
        everywhere: bool = False,
        needs: str | None = None,
        draft_ready_only: bool = False,
        search_body: bool = True,
        starred_only: bool = False,
    ) -> list[sqlite3.Row]:
        """Received messages for the Mail page, newest first, joined with the
        account label. Optional account filter + substring search over
        sender/subject/body (``search_body=False`` searches sender and subject
        only). Read-only — the LLM never reaches this path.

        Triage filters:
          * ``today_only`` — received today, local time.
          * ``urgent_only`` — classified priority at or above ``URGENT_PRIORITY``.
          * ``needs_reply_only`` — classified RESPOND/MEETING and no SENT reply.
          * ``needs_action_only`` — needs reply, OR has a PENDING/BLOCKED/
            DEFERRED draft, OR is quarantined.
          * ``quarantined_only`` — quarantined messages awaiting human review.
          * ``questionable_only`` — potential spam/issues awaiting alignment.
          * ``spam_only`` — locally filtered spam (never deletes/moves server mail).
          * ``message_tag`` — exact live category/screening/quarantine tag.
          * ``archived_only`` — locally archived messages.
          * ``trashed_only`` — messages in reversible local Trash.
        """
        sql = (
            "SELECT m.id, m.from_addr, m.from_name, m.to_addrs, m.subject, "
            "m.received_at, m.sanitized_text, m.has_attachments, m.seen, "
            "m.quarantined, m.quarantine_reason, m.archived, m.trashed, m.purged_at, "
            "m.screening_status, m.screening_reason, m.screening_source, "
            "m.thread_id, a.name AS account_name, a.username AS account_username, "
            "a.site_id AS site_id, c.category, c.priority, c.rationale, "
            "c.injection_risk, d.id AS draft_id, d.state AS draft_state, "
            "m.triage_state, m.preview, m.found_in_trash, m.unsubscribe, "
            "m.needs, m.needs_source, m.needs_conf, m.needs_reason, m.summary, m.remind_on, m.answered_at, "
            "m.owner_private, m.private_rule, m.starred "
            "FROM messages m LEFT JOIN accounts a ON a.id = m.account_id "
            "LEFT JOIN classifications c ON c.message_id = m.id "
            "LEFT JOIN drafts d ON d.id = ("
            "SELECT latest.id FROM drafts latest WHERE latest.message_id=m.id "
            "ORDER BY latest.id DESC LIMIT 1"
            ") "
            "WHERE 1=1"
        )
        params: list[Any] = []
        # A purged message keeps a one-line tombstone (the spam filter learns from
        # it) but has no content left — it must never surface in a list again.
        sql += " AND m.purged_at IS NULL"
        # Mail found in the provider's Trash waits in its own review view.
        sql += " AND m.found_in_trash=1" if found_in_trash else " AND m.found_in_trash=0"
        if id_in is not None:
            # A read: no 1000-id cap (that guards writes); the ids go in as one JSON
            # array so the SQL variable limit never applies.
            wanted = list(dict.fromkeys(int(i) for i in id_in))
            if not wanted:
                return []
            sql += " AND m.id IN (SELECT value FROM json_each(?))"
            params.append(json.dumps(wanted))
        if triage_state:
            sql += " AND m.triage_state=?"
            params.append(str(triage_state))
        if needs:
            sql += " AND COALESCE(m.needs,'fyi')=?"
            params.append(str(needs))
        if starred_only:
            sql += " AND m.starred=1"
        if draft_ready_only:
            sql += " AND d.state IN ('DRAFT','PENDING')"
        if triage_tag:
            sql += (" AND m.id IN (SELECT message_id FROM message_tags WHERE tag=? AND removed=0 "
                    "AND (confidence>=0.6 OR source IN ('user','sender_rule')))")
            params.append(str(triage_tag))
        if found_in_trash or everywhere:
            pass  # search results: inbox, Saved, Spam and Trash alike
        elif trashed_only:
            sql += " AND m.trashed=1"
        elif archived_only:
            sql += " AND m.archived=1 AND m.trashed=0"
        elif any_place:  # inbox and Saved (tag views, search)
            sql += " AND m.trashed=0"
        else:
            sql += " AND m.archived=0 AND m.trashed=0"
        if site_id is not None:
            sql += " AND a.site_id = ?"
            params.append(validate_site_id(site_id))
        if account_name:
            sql += " AND a.name = ?"
            params.append(account_name)
        if q:
            # Escape LIKE metacharacters so a literal '%' or '_' in the query
            # matches itself; bodies are searched too (people remember words
            # from the mail, not the sender's display name), unless the caller
            # must not look in the body (an agent without ``search``).
            needle = re.sub(r"([\\%_])", r"\\\1", q.strip())
            like = f"%{needle}%"
            clauses = [
                "m.from_addr LIKE ? ESCAPE '\\'",
                "m.from_name LIKE ? ESCAPE '\\'",
                "m.subject LIKE ? ESCAPE '\\'",
            ]
            params += [like, like, like]
            if search_body:
                body_match = "m.sanitized_text LIKE ? ESCAPE '\\'"
                if ai_caller:
                    # An agent must not learn anything about a withheld body —
                    # not even "does it contain this word" by probing the search.
                    body_match = (
                        f"({body_match} AND m.quarantined=0 AND {_AI_READABLE_SQL})"
                    )
                clauses.append(body_match)
                params.append(like)
            if ai_caller:
                sql += " AND m.owner_private=0"  # nor whether a private mail matches at all
            sql += " AND (" + " OR ".join(clauses) + ")"
        if unseen_only:
            sql += " AND m.seen=0"
        if today_only:
            sql += " AND date(m.received_at,'localtime')=date('now','localtime')"
        if urgent_only:
            sql += " AND COALESCE(c.priority,0)>=?"
            params.append(int(self.URGENT_PRIORITY))
        needs_reply_sql = (
            "(c.category IN ('RESPOND','MEETING') "
            "AND COALESCE(d.state,'') NOT IN ('SENT','REJECTED'))"
        )
        needs_action_sql = (
            f"({needs_reply_sql} OR m.quarantined=1 "
            f"OR {_QUESTIONABLE_SQL} "
            "OR COALESCE(d.state,'') IN ('PENDING','BLOCKED','DEFERRED_NO_LLM'))"
        )
        if needs_reply_only:
            sql += f" AND {needs_reply_sql}"
        if needs_action_only:
            sql += f" AND {needs_action_sql}"
        if quarantined_only:
            sql += " AND m.quarantined=1"
        if questionable_only:
            sql += f" AND {_QUESTIONABLE_SQL}"
        if spam_only:
            # Same predicate as the "spam" tag: screened spam OR mail the model
            # classified as spam, so the two views can never disagree.
            sql += f" AND {_SPAM_TAG_SQL}"
        elif not include_spam and not everywhere:
            # Spam and rule-filed mail (e.g. GitHub notifications) have their
            # own views; the default Inbox stays for mail a person should read.
            sql += f" AND {_INBOX_VISIBLE_SQL}"
        if message_tag:
            tag_kind, separator, tag_value = str(message_tag).partition(":")
            normalized = tag_value.strip().upper()
            if message_tag == "spam":
                sql += f" AND {_SPAM_TAG_SQL}"
            elif message_tag == "quarantined":
                sql += " AND m.quarantined=1"
            elif separator and tag_kind == "category" and normalized:
                sql += " AND UPPER(TRIM(COALESCE(c.category,'')))=?"
                params.append(normalized)
            elif separator and tag_kind == "screening" and normalized:
                sql += " AND UPPER(TRIM(COALESCE(m.screening_status,'')))=?"
                params.append(normalized)
            else:
                sql += " AND 0=1"
        if drafted_only:
            sql += " AND d.id IS NOT NULL"
        # received_at keeps each sender's own UTC offset, so a plain string
        # sort puts "09:00+09:00" after "01:00+00:00" (the same instant).
        # datetime() normalises to UTC before comparing.
        sql += " ORDER BY datetime(m.received_at) DESC, m.id DESC LIMIT ? OFFSET ?"
        params += [int(limit), max(0, int(offset))]
        return self.conn.execute(sql, tuple(params)).fetchall()

    def message_ids_for_tag(
        self,
        tag: str,
        account_name: str | None = None,
        limit: int = 20000,
        statuses: Iterable[str] | None = None,
    ) -> list[int]:
        """Every active message id under one live tag (all pages), newest first.

        Same predicate as the Mail page's tag view; used by "Delete all" on a
        rule category so it is not limited to the ticked rows of one page.
        ``statuses`` optionally keeps only rows with those screening statuses.
        """
        if not str(tag or "").strip():
            return []
        rows = self.list_received(
            limit=max(1, int(limit)),
            account_name=account_name,
            include_spam=True,
            message_tag=tag,
        )
        wanted = {str(s).upper() for s in statuses} if statuses is not None else None
        return [
            int(r["id"])
            for r in rows
            if wanted is None or str(r["screening_status"] or "UNSCREENED").upper() in wanted
        ]

    def message_tag_counts(self, account_name: str | None = None) -> dict[str, int]:
        """Live tags on active messages, omitting tags with zero matches."""
        account_sql = " AND a.name=?" if account_name else ""
        params: tuple[Any, ...] = (account_name,) if account_name else ()
        base = (
            " FROM messages m JOIN accounts a ON a.id=m.account_id "
            "WHERE m.archived=0 AND m.trashed=0" + account_sql
        )
        counts: dict[str, int] = {}
        for row in self.conn.execute(
            "SELECT UPPER(TRIM(c.category)) AS tag,COUNT(*) AS n "
            "FROM messages m JOIN accounts a ON a.id=m.account_id "
            "JOIN classifications c ON c.message_id=m.id "
            "WHERE m.archived=0 AND m.trashed=0 "
            "AND TRIM(COALESCE(c.category,''))!=''"
            " AND UPPER(TRIM(c.category))!='SPAM'"
            + account_sql
            + " GROUP BY UPPER(TRIM(c.category))",
            params,
        ).fetchall():
            counts[f"category:{row['tag']}"] = int(row["n"] or 0)
        for row in self.conn.execute(
            "SELECT UPPER(TRIM(m.screening_status)) AS tag,COUNT(*) AS n"
            + base
            + " AND TRIM(COALESCE(m.screening_status,''))!='' "
            "AND UPPER(TRIM(m.screening_status))!='UNSCREENED' "
            "AND UPPER(TRIM(m.screening_status))!='SPAM' "
            # FILED rows are reached through their rule's category tag.
            "AND UPPER(TRIM(m.screening_status))!='FILED' "
            "GROUP BY UPPER(TRIM(m.screening_status))",
            params,
        ).fetchall():
            counts[f"screening:{row['tag']}"] = int(row["n"] or 0)
        row = self.conn.execute(
            "SELECT COUNT(DISTINCT m.id) AS n FROM messages m "
            "JOIN accounts a ON a.id=m.account_id "
            "LEFT JOIN classifications c ON c.message_id=m.id "
            "WHERE m.archived=0 AND m.trashed=0 "
            f"AND {_SPAM_TAG_SQL}" + account_sql,
            params,
        ).fetchone()
        spam = int(row["n"] or 0)
        if spam:
            counts["spam"] = spam
        row = self.conn.execute(
            "SELECT COUNT(*) AS n" + base + " AND m.quarantined=1",
            params,
        ).fetchone()
        quarantined = int(row["n"] or 0)
        if quarantined:
            counts["quarantined"] = quarantined
        return {tag: count for tag, count in counts.items() if count > 0}

    def triage_counts(self, site_id: str | None = None) -> dict[str, int]:
        """Dashboard triage numbers: received today / unread / needs reply /
        needs action / quarantined — one aggregate query."""
        sql = (
            "SELECT "
            # 'localtime' on both sides: received_at carries a UTC offset, so a
            # bare date() would compare its UTC date against the local date and
            # drop this morning's mail whenever the two differ.
            "COALESCE(SUM(CASE WHEN date(m.received_at,'localtime')=date('now','localtime') "
            f"AND {_INBOX_VISIBLE_SQL} "
            "THEN 1 ELSE 0 END),0) AS today, "
            "COALESCE(SUM(CASE WHEN m.seen=0 "
            f"AND {_INBOX_VISIBLE_SQL} "
            "THEN 1 ELSE 0 END),0) AS unread, "
            "COALESCE(SUM(CASE WHEN c.category IN ('RESPOND','MEETING') "
            "AND COALESCE(d.state,'') NOT IN ('SENT','REJECTED') THEN 1 ELSE 0 END),0) "
            "AS needs_reply, "
            "COALESCE(SUM(CASE WHEN (c.category IN ('RESPOND','MEETING') "
            "AND COALESCE(d.state,'') NOT IN ('SENT','REJECTED')) OR m.quarantined=1 "
            f"OR {_QUESTIONABLE_SQL} "
            "OR COALESCE(d.state,'') IN ('PENDING','BLOCKED','DEFERRED_NO_LLM') "
            "THEN 1 ELSE 0 END),0) AS needs_action, "
            "COALESCE(SUM(m.quarantined),0) AS quarantined, "
            f"COALESCE(SUM(CASE WHEN {_QUESTIONABLE_SQL} THEN 1 ELSE 0 END),0) "
            "AS questionable, "
            "COALESCE(SUM(CASE WHEN m.screening_status='SPAM' THEN 1 ELSE 0 END),0) "
            "AS spam, "
            "COALESCE(SUM(CASE WHEN m.screening_status='FILED' THEN 1 ELSE 0 END),0) "
            "AS filed "
            "FROM messages m LEFT JOIN accounts a ON a.id=m.account_id "
            "LEFT JOIN classifications c ON c.message_id=m.id "
            "LEFT JOIN drafts d ON d.id=(SELECT latest.id FROM drafts latest "
            "WHERE latest.message_id=m.id ORDER BY latest.id DESC LIMIT 1) "
            "WHERE m.archived=0 AND m.trashed=0"
        )
        params: tuple[Any, ...] = ()
        if site_id is not None:
            sql += " AND a.site_id=?"
            params = (validate_site_id(site_id),)
        row = self.conn.execute(sql, params).fetchone()
        return {k: int(row[k] or 0) for k in row.keys()}

    def mailbox_coverage(self, site_id: str | None = None) -> list[dict[str, Any]]:
        """Per-IMAP-mailbox poll liveness for the daily brief: when each
        account's cursor was last touched by its listener and the newest
        stored message. A cursor that stopped advancing means the listener
        is down — the brief must say so instead of rendering stale counts."""
        sql = (
            "SELECT a.name, a.username, "
            "MAX(c.updated_at) AS last_poll, "
            "(SELECT MAX(m.received_at) FROM messages m "
            "WHERE m.account_id=a.id) AS newest_message "
            "FROM accounts a LEFT JOIN mailbox_cursors c ON c.account_id=a.id "
            "WHERE a.kind='imap'"
        )
        params: tuple[Any, ...] = ()
        if site_id is not None:
            sql += " AND a.site_id=?"
            params = (validate_site_id(site_id),)
        sql += " GROUP BY a.id ORDER BY a.id"
        return [
            {
                "account": r["name"],
                "username": r["username"],
                "last_poll": r["last_poll"],
                "newest_message": r["newest_message"],
            }
            for r in self.conn.execute(sql, params).fetchall()
        ]

    def received_counts(
        self, site_id: str | None = None, *, include_spam: bool = False
    ) -> dict[str, int]:
        """Total + unseen received-message counts (Mail page stat chips)."""
        sql = (
            "SELECT COUNT(*) AS total, "
            "COALESCE(SUM(CASE WHEN seen=0 THEN 1 ELSE 0 END), 0) AS unseen "
            "FROM messages m JOIN accounts a ON a.id=m.account_id "
            "WHERE m.archived=0 AND m.trashed=0"
        )
        params: tuple[Any, ...] = ()
        if site_id is not None:
            sql += " AND a.site_id=?"
            params = (validate_site_id(site_id),)
        if not include_spam:
            sql += f" AND {_INBOX_VISIBLE_SQL}"
        row = self.conn.execute(sql, params).fetchone()
        return {"total": row["total"] or 0, "unseen": row["unseen"] or 0}

    #: Inclusive floor on ``classifications.priority`` (0..5) that reads as urgent.
    URGENT_PRIORITY = 4

    def inbox_metrics(
        self,
        site_id: str | None = None,
        *,
        urgent_priority: int | None = None,
    ) -> list[dict[str, Any]]:
        """Per-inbox tile counts for the dashboard — one row per configured
        account, including accounts with no mail yet.

        Counts cover active mail only (not archived, not trashed) and mirror the
        definitions in :meth:`triage_counts`, so a tile and the stat chip above
        it can never disagree. Locally filtered spam is excluded from every
        count except ``spam`` itself. Read-only; no bodies or credentials.
        """
        floor = self.URGENT_PRIORITY if urgent_priority is None else int(urgent_priority)
        not_spam = _INBOX_VISIBLE_SQL
        # A message counts once per metric; m.id IS NULL means the account has no
        # active mail, and every SUM below then collapses to 0 via COALESCE.
        needs_reply_sql = (
            "c.category IN ('RESPOND','MEETING') "
            "AND COALESCE(d.state,'') NOT IN ('SENT','REJECTED')"
        )
        sql = (
            "SELECT a.id AS account_id, a.name AS account_name, a.username, a.site_id, "
            f"COALESCE(SUM(CASE WHEN m.id IS NOT NULL AND {not_spam} "
            "THEN 1 ELSE 0 END),0) AS total, "
            "COALESCE(SUM(CASE WHEN date(m.received_at,'localtime')=date('now','localtime') "
            f"AND {not_spam} THEN 1 ELSE 0 END),0) AS today, "
            f"COALESCE(SUM(CASE WHEN m.seen=0 AND {not_spam} THEN 1 ELSE 0 END),0) AS unread, "
            f"COALESCE(SUM(CASE WHEN COALESCE(c.priority,0)>=? AND {not_spam} "
            "THEN 1 ELSE 0 END),0) AS urgent, "
            f"COALESCE(SUM(CASE WHEN {needs_reply_sql} THEN 1 ELSE 0 END),0) AS needs_reply, "
            f"COALESCE(SUM(CASE WHEN ({needs_reply_sql}) OR m.quarantined=1 "
            f"OR {_QUESTIONABLE_SQL} "
            "OR COALESCE(d.state,'') IN ('PENDING','BLOCKED','DEFERRED_NO_LLM') "
            "THEN 1 ELSE 0 END),0) AS needs_action, "
            "COALESCE(SUM(CASE WHEN m.quarantined=1 THEN 1 ELSE 0 END),0) AS quarantined, "
            f"COALESCE(SUM(CASE WHEN {_QUESTIONABLE_SQL} THEN 1 ELSE 0 END),0) AS questionable, "
            "COALESCE(SUM(CASE WHEN m.screening_status='SPAM' THEN 1 ELSE 0 END),0) AS spam, "
            "COALESCE(SUM(CASE WHEN m.screening_status='FILED' THEN 1 ELSE 0 END),0) AS filed "
            "FROM accounts a "
            "LEFT JOIN messages m ON m.account_id=a.id AND m.archived=0 AND m.trashed=0 "
            "LEFT JOIN classifications c ON c.message_id=m.id "
            "LEFT JOIN drafts d ON d.id=(SELECT latest.id FROM drafts latest "
            "WHERE latest.message_id=m.id ORDER BY latest.id DESC LIMIT 1) "
            "WHERE a.kind='imap'"
        )
        params: list[Any] = [floor]
        if site_id is not None:
            sql += " AND a.site_id=?"
            params.append(validate_site_id(site_id))
        sql += " GROUP BY a.id,a.name,a.username,a.site_id ORDER BY a.site_id,a.name"
        rows = self.conn.execute(sql, tuple(params)).fetchall()
        return [dict(row) for row in rows]

    # ----- quarantine (prompt-injection containment) -----
    def set_message_quarantined(
        self, message_id: int, quarantined: bool, reason: str | None = None
    ) -> bool:
        cur = self.conn.execute(
            "UPDATE messages SET quarantined=?, quarantine_reason=? WHERE id=?",
            (1 if quarantined else 0, reason, int(message_id)),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def is_quarantined(self, message_id: int) -> bool:
        row = self.conn.execute(
            "SELECT quarantined FROM messages WHERE id=?", (int(message_id),)
        ).fetchone()
        return bool(row and row["quarantined"])

    def quarantined_count(self, site_id: str | None = None) -> int:
        sql = (
            "SELECT COUNT(*) AS n FROM messages m JOIN accounts a ON a.id=m.account_id "
            "WHERE m.quarantined=1 AND m.archived=0 AND m.trashed=0"
        )
        params: tuple[Any, ...] = ()
        if site_id is not None:
            sql += " AND a.site_id=?"
            params = (validate_site_id(site_id),)
        return int(self.conn.execute(sql, params).fetchone()["n"] or 0)

    # ----- inbound screening + human alignment -----
    def set_message_screening(
        self,
        message_id: int,
        status: str,
        reason: str,
        source: str = "USER",
    ) -> bool:
        from ..security.inbound_screening import SCREENING_STATUSES

        normalized = str(status or "").strip().upper()
        if normalized not in SCREENING_STATUSES:
            raise ValueError(f"invalid screening status: {normalized}")
        cur = self.conn.execute(
            "UPDATE messages SET screening_status=?,screening_reason=?,screening_source=? "
            "WHERE id=?",
            (normalized, str(reason or "")[:500], str(source or "USER")[:40], int(message_id)),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def learned_spam_domains(self, site_id: str) -> set[str]:
        """Sender domains a human marked SPAM (learn similar) on this site that
        have no legitimate history anywhere in the store.

        Spammers rotate the local part within one domain, so an exact-address
        example misses the next message. Learning the whole domain is only
        safe when nothing from it was ever wanted: any message from it that a
        human or the screener let through (CONTENT/UNSCREENED/FILED), any
        allowlisted recipient there, or any CONTENT feedback disqualifies it.
        Freemail domains are excluded by the caller's scoring.
        """
        rows = self.conn.execute(
            "SELECT DISTINCT f.sender_domain AS d FROM message_screening_feedback f "
            "WHERE f.site_id=? AND f.learn_similar=1 AND f.label='SPAM' "
            "AND TRIM(COALESCE(f.sender_domain,''))!='' "
            "AND NOT EXISTS (SELECT 1 FROM message_screening_feedback g "
            "WHERE g.sender_domain=f.sender_domain AND g.label='CONTENT') "
            "AND NOT EXISTS (SELECT 1 FROM recipient_allowlist r "
            "WHERE LOWER(r.domain)=f.sender_domain) "
            "AND NOT EXISTS (SELECT 1 FROM messages m WHERE "
            "LOWER(SUBSTR(m.from_addr, INSTR(m.from_addr,'@')+1))=f.sender_domain "
            f"AND {_SCREEN} IN ('CONTENT','UNSCREENED','FILED'))",
            (validate_site_id(site_id),),
        ).fetchall()
        return {str(r["d"]).lower() for r in rows if r["d"]}

    def screening_examples(self, site_id: str, limit: int = 500) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT label,sender_addr,sender_domain,subject_signature,created_at "
            "FROM message_screening_feedback WHERE site_id=? AND learn_similar=1 "
            "AND label IN ('CONTENT','SPAM') ORDER BY id DESC LIMIT ?",
            (validate_site_id(site_id), max(1, min(int(limit), 2000))),
        ).fetchall()

    def list_screening_feedback(
        self, site_id: str | None = None, limit: int = 100
    ) -> list[sqlite3.Row]:
        sql = "SELECT * FROM message_screening_feedback"
        params: list[Any] = []
        if site_id is not None:
            sql += " WHERE site_id=?"
            params.append(validate_site_id(site_id))
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        return self.conn.execute(sql, tuple(params)).fetchall()

    def record_screening_feedback(
        self,
        message_id: int,
        label: str,
        *,
        actor: str = "user",
        note: str = "",
        learn_similar: bool = False,
    ) -> int:
        from ..security.inbound_screening import sender_domain, subject_signature

        normalized = str(label or "").strip().upper()
        if normalized not in {"CONTENT", "POTENTIAL_SPAM", "POTENTIAL_ISSUE", "SPAM"}:
            raise ValueError("invalid screening feedback label")
        row = self.conn.execute(
            "SELECT m.id,m.from_addr,m.subject,a.site_id FROM messages m "
            "JOIN accounts a ON a.id=m.account_id WHERE m.id=?",
            (int(message_id),),
        ).fetchone()
        if row is None:
            raise ValueError("message does not exist")
        by_agent = str(actor or "").startswith("agent:")
        who = "an agent" if by_agent else "a human"
        reason = {
            "CONTENT": f"confirmed content-related by {who}",
            "SPAM": f"confirmed spam by {who}",
            "POTENTIAL_SPAM": f"flagged for potential-spam review by {who}",
            "POTENTIAL_ISSUE": f"flagged for potential-issue review by {who}",
        }[normalized]
        now = _now()
        try:
            cur = self.conn.execute(
                "INSERT INTO message_screening_feedback("
                "message_id,site_id,actor,label,learn_similar,sender_addr,sender_domain,"
                "subject_signature,note,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    int(message_id),
                    row["site_id"],
                    str(actor or "user")[:80],
                    normalized,
                    1 if learn_similar and normalized in {"CONTENT", "SPAM"} else 0,
                    str(row["from_addr"] or "").strip().lower(),
                    sender_domain(row["from_addr"]),
                    subject_signature(row["subject"]),
                    str(note or "").strip()[:2000],
                    now,
                ),
            )
            # spam_actor: who put this mail on a spam/issue status. An agent's
            # mark never makes it eligible for the immediate purge.
            self.conn.execute(
                "UPDATE messages SET screening_status=?,screening_reason=?,"
                "screening_source=?,spam_actor=? WHERE id=?",
                (normalized, reason, "AGENT" if by_agent else "USER",
                 None if normalized == "CONTENT" else str(actor or "user")[:80],
                 int(message_id)),
            )
            if normalized == "SPAM" and not str(actor or "").startswith("agent:"):
                self.set_triage_state([int(message_id)], "done", commit=False)
                self.conn.execute(
                    "INSERT INTO message_tags(message_id,tag,confidence,source,reason,removed,"
                    "created_at) VALUES(?,'spam',1.0,'user','marked spam by you',0,?) "
                    "ON CONFLICT(message_id,tag) DO UPDATE SET confidence=1.0,source='user',"
                    "reason=excluded.reason,removed=0",
                    (int(message_id), now),
                )
            elif normalized == "CONTENT" and not str(actor or "").startswith("agent:"):
                self.conn.execute(
                    "UPDATE message_tags SET removed=1, source='user', reason='not spam (you)' "
                    "WHERE message_id=? AND tag='spam'",
                    (int(message_id),),
                )
            # An agent's flag never touches a draft (neither rejects it nor
            # rewrites its guardrail_flags): only a human mark rejects open drafts.
            if normalized != "CONTENT" and not by_agent:
                self.conn.execute(
                    "UPDATE drafts SET state='REJECTED',updated_at=?,"
                    "guardrail_flags=? "
                    "WHERE message_id=? AND state IN ('DRAFT','PENDING','BLOCKED','DEFERRED_NO_LLM')",
                    (
                        now,
                        json.dumps({"reason": "human_screening", "status": normalized}),
                        int(message_id),
                    ),
                )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return int(cur.lastrowid or 0)

    # ----- attachments -----
    def add_attachment(
        self,
        message_id: int,
        filename: str,
        content_type: str | None,
        size_bytes: int,
        stored_path: str | None,
        sha256: str | None = None,
        skipped_reason: str | None = None,
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO attachments(message_id,filename,content_type,size_bytes,"
            "stored_path,sha256,skipped_reason,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (
                int(message_id),
                filename,
                content_type,
                int(size_bytes),
                stored_path,
                sha256,
                skipped_reason,
                _now(),
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def list_attachments(self, message_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM attachments WHERE message_id=? ORDER BY id",
            (int(message_id),),
        ).fetchall()

    def get_attachment(self, attachment_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM attachments WHERE id=?", (int(attachment_id),)
        ).fetchone()

    # ----- outbox: staged authorizations + the durable sent log -------------
    def list_staged_sends(
        self, site_id: str | None = None, limit: int = 200, offset: int = 0
    ) -> list[sqlite3.Row]:
        """Send authorizations that have NOT produced a transmission record.

        Newest first. Each row carries the draft it authorises plus a derived
        ``status``:

          * ``STAGED``   — token unused and unexpired: awaiting a human yes.
          * ``EXPIRED``  — token unused and past ``expires_at``: it can never send.
          * ``UNKNOWN``  — token CONSUMED but no ``sent_messages`` row exists.
            Never render this as sent; the transmission result is genuinely
            unknown (the process died between consuming and recording).
        """
        sql = (
            "SELECT a.*, d.subject AS subject, d.body AS body, d.site_id AS site_id, "
            "d.state AS draft_state, d.thread_id AS thread_id, d.message_id AS message_id, "
            "CASE WHEN a.used_at IS NOT NULL THEN 'UNKNOWN' "
            "     WHEN datetime(a.expires_at) <= datetime('now') THEN 'EXPIRED' "
            "     ELSE 'STAGED' END AS status "
            "FROM send_authorizations a "
            "JOIN drafts d ON d.id = a.draft_id "
            "WHERE NOT EXISTS (SELECT 1 FROM sent_messages s WHERE s.authorization_id = a.id)"
        )
        values: list[Any] = []
        if site_id is not None:
            sql += " AND d.site_id=?"
            values.append(validate_site_id(site_id))
        sql += " ORDER BY a.created_at DESC, a.id DESC LIMIT ? OFFSET ?"
        values.extend([max(1, int(limit)), max(0, int(offset))])
        return self.conn.execute(sql, values).fetchall()

    def get_staged_send(self, auth_id: int) -> sqlite3.Row | None:
        rows = [
            r for r in self.list_staged_sends(limit=10_000) if int(r["id"]) == int(auth_id)
        ]
        return rows[0] if rows else None

    def begin_send_record(
        self,
        from_addr: str,
        to_addrs: str,
        subject: str,
        body: str,
        *,
        origin: str = "ui_compose",
        site_id: str | None = None,
        draft_id: int | None = None,
        authorization_id: int | None = None,
        files_json: str | None = None,
        cc: str = "",
        bcc: str = "",
    ) -> int:
        """Open a send record BEFORE transmitting. Outcome starts 'UNKNOWN'.

        Writing the row first is what makes a crash mid-send visible: an
        orphaned 'UNKNOWN' row is an honest "we do not know", where no row at
        all would look like nothing ever happened.
        """
        if str(origin) not in {"ui_draft", "ui_compose", "agent_bridge"}:
            raise ValueError("origin must be ui_draft|ui_compose|agent_bridge")
        site = validate_site_id(site_id or default_site_id())
        cur = self.conn.execute(
            "INSERT INTO sent_messages(draft_id,authorization_id,site_id,origin,from_addr,"
            "to_addrs,subject,body,outcome,imap_append,created_at,about_message_id,files_json,"
            "cc_addrs,bcc_addrs) VALUES(?,?,?,?,?,?,?,?,'UNKNOWN','PENDING',?,"
            "(SELECT COALESCE(about_message_id, message_id) FROM drafts WHERE id=?),?,?,?)",
            (
                int(draft_id) if draft_id is not None else None,
                int(authorization_id) if authorization_id is not None else None,
                site,
                str(origin),
                str(from_addr or ""),
                str(to_addrs or ""),
                str(subject or ""),
                str(body or ""),
                _now(),
                int(draft_id) if draft_id is not None else None,
                files_json,
                str(cc or "") or None,
                str(bcc or "") or None,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def finish_send_record(
        self,
        record_id: int,
        outcome: str,
        *,
        smtp_message_id: str | None = None,
        error_text: str | None = None,
        owner_error: str | None = None,
    ) -> None:
        """Stamp the transmission result on an open send record."""
        value = str(outcome or "").upper()
        if value not in {"SENT", "FAILED", "UNKNOWN"}:
            raise ValueError("outcome must be SENT|FAILED|UNKNOWN")
        self.conn.execute(
            "UPDATE sent_messages SET outcome=?,smtp_message_id=?,error_text=?,"
            "owner_error=?,completed_at=? WHERE id=?",
            (
                value,
                smtp_message_id,
                (str(error_text)[:500] if error_text else None),
                (str(owner_error)[:500] if owner_error else None),
                _now(),
                int(record_id),
            ),
        )
        self.conn.commit()

    #: No send takes this long: every step of it has a timeout.
    INTERRUPTED_SEND_S = 600

    def release_interrupted_sends(self, older_than_s: int | None = None) -> list[int]:
        """Drafts left APPROVED because MailForge stopped in the middle of their send.
        Back to PENDING, never sent from here; when the mail may have gone out, its
        ``UNKNOWN`` send record makes the next Send ask first. One whose send record says
        ``SENT`` was delivered before the stop: it becomes SENT and is not offered again.
        Goes by age, so a send that another process is running right now is never touched; a
        service that is only just starting has none, and passes 0."""
        cutoff = (datetime.now(timezone.utc) - timedelta(
            seconds=self.INTERRUPTED_SEND_S if older_than_s is None else older_than_s)).isoformat()
        ids = [int(r["id"]) for r in self.conn.execute(
            "SELECT id FROM drafts WHERE updated_at<=? AND (state='APPROVED' OR (state='DRAFT' AND EXISTS "
            "(SELECT 1 FROM sent_messages s WHERE s.draft_id=drafts.id AND s.outcome='SENT'))) ORDER BY id",
            (cutoff,))]
        released = []
        for i in ids:
            sent_at = self.delivered_at(i)
            if sent_at is not None:
                self.update_draft_state(i, "SENT", expect_states=["APPROVED", "DRAFT"], sent_at=sent_at)
            elif self.update_draft_state(i, "PENDING", expect_states=["APPROVED"],
                                         approved_by=None, approved_at=None):
                released.append(i)
        return released

    def delivered_at(self, draft_id: int) -> str | None:
        """When the mail server accepted this draft, or None when no send of it is on record."""
        row = self.conn.execute(
            "SELECT COALESCE(completed_at, created_at) AS t FROM sent_messages "
            "WHERE draft_id=? AND outcome='SENT' ORDER BY id LIMIT 1", (int(draft_id),),
        ).fetchone()
        return str(row["t"]) if row is not None else None

    def send_outcome_unknown(self, draft_id: int) -> bool:
        """True when a transmission of this draft, or of another reply to the same mail, was
        started, nobody knows how it ended, and no reply to that mail went out since. A
        reply written in the new-mail editor counts like one under the mail; a forward does not."""
        def answers(t: str) -> str:
            return (f"COALESCE({t}.message_id, CASE WHEN COALESCE({t}.compose_kind,'')<>'forward' "
                    f"THEN {t}.about_message_id END)")

        return self.conn.execute(
            f"SELECT 1 FROM sent_messages s JOIN drafts d ON d.id=s.draft_id, drafts me "
            f"WHERE me.id=? AND s.outcome='UNKNOWN' AND (d.id=me.id OR {answers('d')}={answers('me')}) "
            "AND NOT EXISTS (SELECT 1 FROM sent_messages s2 JOIN drafts d2 ON d2.id=s2.draft_id "
            f"WHERE s2.outcome='SENT' AND s2.id>s.id AND d2.message_id={answers('me')}) LIMIT 1",
            (int(draft_id),),
        ).fetchone() is not None

    def record_send_append(
        self,
        record_id: int,
        status: str,
        *,
        folder: str | None = None,
        note: str | None = None,
    ) -> None:
        """Record what happened to the IMAP Sent-folder copy of a sent message.

        Deliberately separate from ``outcome``: a mail that left the SMTP relay
        is SENT even if the provider copy could not be appended.
        """
        value = str(status or "").upper()
        if value not in {"PENDING", "OK", "SKIPPED", "FAILED"}:
            raise ValueError("imap append status must be PENDING|OK|SKIPPED|FAILED")
        self.conn.execute(
            "UPDATE sent_messages SET imap_append=?,imap_folder=?,imap_note=? WHERE id=?",
            (value, folder, (str(note)[:300] if note else None), int(record_id)),
        )
        self.conn.commit()

    def list_sent_messages(
        self, site_id: str | None = None, limit: int = 100, offset: int = 0
    ) -> list[sqlite3.Row]:
        sql = "SELECT * FROM sent_messages"
        values: list[Any] = []
        if site_id is not None:
            sql += " WHERE site_id=?"
            values.append(validate_site_id(site_id))
        sql += " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
        values.extend([max(1, int(limit)), max(0, int(offset))])
        return self.conn.execute(sql, values).fetchall()

    def get_sent_message(self, record_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM sent_messages WHERE id=?", (int(record_id),)
        ).fetchone()

    def outbox_counts(self, site_id: str | None = None) -> dict[str, int]:
        """Counts the header chip and page tabs read.

        ``pending`` is what must never sit unnoticed: staged-and-live
        authorizations plus any transmission whose result was never recorded.
        """
        staged = self.list_staged_sends(site_id=site_id, limit=10_000)
        counts = {
            "staged": sum(1 for r in staged if r["status"] == "STAGED"),
            "expired": sum(1 for r in staged if r["status"] == "EXPIRED"),
            "unknown": sum(1 for r in staged if r["status"] == "UNKNOWN"),
            "sent": 0,
            "failed": 0,
            "in_flight": 0,
        }
        sql = "SELECT outcome, COUNT(*) AS n FROM sent_messages"
        values: list[Any] = []
        if site_id is not None:
            sql += " WHERE site_id=?"
            values.append(validate_site_id(site_id))
        sql += " GROUP BY outcome"
        for row in self.conn.execute(sql, values):
            key = {"SENT": "sent", "FAILED": "failed", "UNKNOWN": "in_flight"}[row["outcome"]]
            counts[key] = int(row["n"] or 0)
        counts["pending"] = counts["staged"] + counts["unknown"] + counts["in_flight"]
        return counts

    # ----- agent notes (durable cross-session memory for bridge agents) -----
    def add_agent_note(
        self,
        site_id: str,
        author: str,
        title: str,
        body: str,
        kind: str = "observation",
        related_message_ids: list[int] | None = None,
    ) -> int:
        site = validate_site_id(site_id or default_site_id())
        kind = str(kind or "observation").strip().lower()
        if kind not in {"observation", "action", "incident", "context", "request"}:
            raise ValueError("kind must be observation|action|incident|context|request")
        title = str(title or "").strip()[:200]
        body = str(body or "").strip()[:8000]
        if not title or not body:
            raise ValueError("title and body are required")
        related = json.dumps([int(i) for i in (related_message_ids or [])][:100])
        cur = self.conn.execute(
            "INSERT INTO agent_notes(site_id,author,kind,title,body,"
            "related_message_ids,created_at) VALUES(?,?,?,?,?,?,?)",
            (site, str(author or "unknown")[:80], kind, title, body, related, _now()),
        )
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def list_agent_notes(
        self,
        site_id: str | None = None,
        limit: int = 50,
        since_days: int | None = None,
    ) -> list[sqlite3.Row]:
        sql = "SELECT * FROM agent_notes WHERE 1=1"
        params: list[Any] = []
        if site_id is not None:
            sql += " AND site_id=?"
            params.append(validate_site_id(site_id))
        if since_days is not None:
            sql += " AND datetime(created_at)>=datetime('now',?)"
            params.append(f"-{max(1, int(since_days))} days")
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 200)))
        return self.conn.execute(sql, tuple(params)).fetchall()

    def count_received_in(self, ids: Iterable[int], account_name: str | None = None) -> int:
        """How many of ``ids`` are live received mail (not purged, not in the provider's
        Trash view), in any place: inbox, Saved, Spam, Trash. Any number of ids."""
        wanted = list(dict.fromkeys(int(i) for i in ids))
        if not wanted:
            return 0
        sql = ("SELECT COUNT(*) FROM messages m LEFT JOIN accounts a ON a.id = m.account_id "
               "WHERE m.purged_at IS NULL AND m.found_in_trash=0 "
               "AND m.id IN (SELECT value FROM json_each(?))")
        params: list[Any] = [json.dumps(wanted)]
        if account_name:
            sql += " AND a.name = ?"
            params.append(account_name)
        return int(self.conn.execute(sql, params).fetchone()[0])

    @staticmethod
    def _message_ids(message_ids: Iterable[int]) -> list[int]:
        ids = list(dict.fromkeys(int(message_id) for message_id in message_ids))
        if len(ids) > 1000:
            raise ValueError("at most 1000 messages can be changed at once")
        return ids

    def mark_messages_seen(self, message_ids: Iterable[int], seen: bool = True) -> int:
        ids = self._message_ids(message_ids)
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        cur = self.conn.execute(
            "UPDATE messages SET seen=?, seen_sync_pending=1, seen_sync_error=NULL "
            f"WHERE id IN ({placeholders})",
            (1 if seen else 0, *ids),
        )
        # New -> Later on open; marking unread puts it back in New.
        self._states_after_seen(ids, bool(seen))
        self.conn.commit()
        self._poke_seen_sync()
        return int(cur.rowcount)

    @staticmethod
    def _poke_seen_sync() -> None:
        """Wake the IMAP listeners of THIS process so the new read state is pushed soon.

        A change made by the bridge CLI (another process) reaches the server on
        the listeners' next cycle, up to about 30 s later."""
        try:
            from ..mail.sync_state import registry

            registry.request_refresh()
        except Exception:  # noqa: BLE001 — the next listener cycle pushes anyway
            pass

    def mark_reply_source_seen(self, message_id: int) -> int:
        """A reply went out: the source message and the thread's earlier mail
        from the same mailbox are handled, so mark them read (pending push)."""
        src = self.conn.execute(
            "SELECT account_id, thread_id, received_at FROM messages WHERE id=?",
            (int(message_id),),
        ).fetchone()
        if src is None:
            return 0
        rows = self.conn.execute(
            "SELECT id FROM messages WHERE id=? OR (account_id=? AND thread_id=? "
            "AND received_at<=?)",
            (int(message_id), src["account_id"], src["thread_id"], src["received_at"] or ""),
        ).fetchall()
        ids = [int(r["id"]) for r in rows]
        changed = self.mark_messages_seen(ids, True)
        self.set_triage_state(ids, "done")  # replied to = decided
        return changed

    # ----- read-state sync with the IMAP server (mail/seen_sync.py) -----
    def pending_seen_rows(self, account_id: int, folder: str, limit: int = 500) -> list[sqlite3.Row]:
        """Locally changed read state still to push: (id, uid, seen)."""
        return self.conn.execute(
            "SELECT id, uid, seen FROM messages WHERE account_id=? AND folder=? "
            "AND seen_sync_pending=1 AND uid IS NOT NULL AND server_deleted_at IS NULL "
            "ORDER BY id LIMIT ?",
            (int(account_id), folder, int(limit)),
        ).fetchall()

    def record_seen_pushed(self, pushed: Iterable[tuple[int, int]]) -> None:
        """Clear pending for ``(message id, seen value pushed)`` pairs. A row
        whose ``seen`` changed again since is left pending for the next push."""
        for mid, value in pushed:
            self.conn.execute(
                "UPDATE messages SET seen_sync_pending=0, seen_sync_error=NULL "
                "WHERE id=? AND seen=? AND seen_sync_pending=1",
                (int(mid), 1 if value else 0),
            )
        self.conn.commit()

    def record_seen_push_error(self, message_ids: Iterable[int], error: str) -> None:
        for mid in message_ids:
            self.conn.execute(
                "UPDATE messages SET seen_sync_error=? WHERE id=? AND seen_sync_pending=1",
                (error[:200], int(mid)),
            )
        self.conn.commit()

    def adopt_server_seen(self, account_id: int, folder: str, seen_uids: Iterable[int]) -> int:
        """Mail read elsewhere shows read here. Only ever sets ``seen=1`` and
        never touches a row with an unpushed local change (local wins)."""
        uids = [int(u) for u in seen_uids]
        changed = 0
        for i in range(0, len(uids), 500):
            chunk = uids[i : i + 500]
            ph = ",".join("?" for _ in chunk)
            cur = self.conn.execute(
                "UPDATE messages SET seen=1, "
                "triage_state=CASE WHEN triage_state='new' THEN 'later' ELSE triage_state END "
                "WHERE account_id=? AND folder=? AND seen=0 "
                f"AND seen_sync_pending=0 AND uid IN ({ph})",
                (int(account_id), folder, *chunk),
            )
            changed += int(cur.rowcount)
        self.conn.commit()
        return changed

    # ----- the star, kept in step with the server's \\Flagged (mail/seen_sync.py) -----
    def set_starred(self, message_id: int, on: bool) -> None:
        self.conn.execute("UPDATE messages SET starred=?, star_sync_pending=1 WHERE id=?",
                          (1 if on else 0, int(message_id)))
        self.conn.commit()
        self._poke_seen_sync()

    def pending_star_rows(self, account_id: int, folder: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT id, uid, starred FROM messages WHERE account_id=? AND folder=? AND star_sync_pending=1 "
            "AND uid>0 AND server_deleted_at IS NULL", (int(account_id), folder)).fetchall()

    def record_star_pushed(self, message_id: int, value: int) -> None:
        """Changed again meanwhile: it stays pending."""
        self.conn.execute("UPDATE messages SET star_sync_pending=0 WHERE id=? AND starred=?",
                          (int(message_id), int(value)))
        self.conn.commit()

    def adopt_stars(self, account_id: int, folder: str, uids: Iterable[int], there: Iterable[int]) -> None:
        """The stars set or taken off in another program; an unpushed change here wins. ``there``
        is all mail of the folder: one that left it on the server keeps the star it had."""
        starred, present = json.dumps(sorted(set(uids))), json.dumps(sorted(set(there)))
        self.conn.execute(
            "UPDATE messages SET starred=(uid IN (SELECT value FROM json_each(?))) "
            "WHERE account_id=? AND folder=? AND star_sync_pending=0 "
            "AND uid IN (SELECT value FROM json_each(?)) "
            "AND starred<>(uid IN (SELECT value FROM json_each(?)))",
            (starred, int(account_id), folder, present, starred))
        self.conn.commit()

    def mark_message_seen(self, message_id: int) -> None:
        self.mark_messages_seen([message_id])

    def mark_message_unseen(self, message_id: int) -> None:
        self.mark_messages_seen([message_id], False)

    def set_messages_archived(self, message_ids: Iterable[int], archived: bool = True) -> int:
        ids = self._message_ids(message_ids)
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        if archived:
            sql = (
                "UPDATE messages SET archived=1,trashed=0,triage_state='done',state_at=? "
                f"WHERE id IN ({placeholders})"
            )
            params: tuple[Any, ...] = (_now(), *ids)
        else:
            sql = (
                "UPDATE messages SET archived=0,triage_state='later',state_at=? "
                f"WHERE id IN ({placeholders})"
            )
            params = (_now(), *ids)
        cur = self.conn.execute(sql, params)
        self.conn.commit()
        return int(cur.rowcount)

    def set_message_archived(self, message_id: int, archived: bool = True) -> bool:
        return self.set_messages_archived([message_id], archived) == 1

    def set_messages_trashed(
        self, message_ids: Iterable[int], trashed: bool = True, *, actor: str = "user"
    ) -> int:
        """Move to (or out of) MailForge's Trash. ``actor`` (``user``,
        ``screener`` or ``agent:<id>``) is kept in ``trashed_by``: mail an agent
        trashed always waits the full holding period (see :meth:`trash_due_ids`)."""
        ids = self._message_ids(message_ids)
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        if trashed:
            # trashed_at starts the retention clock (security.trash_retention_days);
            # Re-deleting an already-deleted message does not restart it, but a date
            # left from an earlier stay in Trash never counts.
            sql = (
                "UPDATE messages SET trashed=1,archived=0,"
                "trashed_at=CASE WHEN trashed=1 THEN COALESCE(trashed_at,?) ELSE ? END,"
                "trashed_by=CASE WHEN trashed=1 THEN COALESCE(trashed_by,?) ELSE ? END,"
                f"triage_state='done' WHERE id IN ({placeholders})"
            )
            who = str(actor or "user")[:80]
            now = _now()
            params: tuple[Any, ...] = (now, now, who, who, *ids)
        else:
            sql = (
                "UPDATE messages SET trashed=0,trashed_at=NULL,trashed_by=NULL,"
                "triage_state=CASE WHEN triage_state='done' THEN 'later' ELSE triage_state END "
                f"WHERE id IN ({placeholders})"
            )
            params = tuple(ids)
        cur = self.conn.execute(sql, params)
        self.conn.commit()
        return int(cur.rowcount)

    def set_message_trashed(self, message_id: int, trashed: bool = True) -> bool:
        return self.set_messages_trashed([message_id], trashed) == 1

    # ----- retention queue (local Trash -> permanent deletion) -----
    #: Screening statuses that skip the holding period entirely — spam and scam
    #: mail is deleted the moment the user says so, here and at the provider.
    PURGE_IMMEDIATELY = ("SPAM", "POTENTIAL_SPAM", "POTENTIAL_ISSUE")
    #: ...but never inside the Undo window of the delete that put it there.
    IMMEDIATE_GRACE_MIN = 15

    def trash_queue(
        self, *, retention_days: int = 60, site_id: str | None = None
    ) -> list[sqlite3.Row]:
        """Everything waiting in local Trash, with its scheduled deletion date.

        ``due_at`` is NULL for spam/scam mail (deleted on the next sweep, no
        holding period) and ``trashed_at + retention_days`` for everything else.
        Rows already purged are excluded — there is nothing left to delete.
        """
        days = max(0, int(retention_days))
        placeholders = ",".join("?" for _ in self.PURGE_IMMEDIATELY)
        return self.conn.execute(
            "SELECT m.id, m.from_addr, m.subject, m.received_at, m.trashed_at, m.owner_private, "
            "m.screening_status, m.server_deleted_at, m.server_delete_error, "
            "a.name AS account_name, a.site_id AS site_id, "
            f"CASE WHEN m.screening_status IN ({placeholders}) AND {_HUMAN_SPAM_SQL.format(p='m.')} "
            "THEN NULL ELSE datetime(COALESCE(m.trashed_at, m.received_at), ?) END AS due_at "
            "FROM messages m LEFT JOIN accounts a ON a.id=m.account_id "
            "WHERE m.trashed=1 AND m.purged_at IS NULL "
            + ("AND a.site_id=? " if site_id is not None else "")
            + "ORDER BY datetime(COALESCE(m.trashed_at, m.received_at)) ASC",
            (*self.PURGE_IMMEDIATELY, f"+{days} days",
             *((validate_site_id(site_id),) if site_id is not None else ())),
        ).fetchall()

    def trash_due_ids(self, *, retention_days: int = 60) -> list[int]:
        """Ids the retention sweep should permanently delete right now.

        Spam/scam mail skips the holding period only when a person (or the
        screener) both marked and trashed it: an agent's spam mark or an
        agent's delete always waits the full ``retention_days``."""
        days = max(0, int(retention_days))
        placeholders = ",".join("?" for _ in self.PURGE_IMMEDIATELY)
        rows = self.conn.execute(
            "SELECT id FROM messages WHERE trashed=1 AND purged_at IS NULL AND ("
            f"(screening_status IN ({placeholders}) AND {_HUMAN_SPAM_SQL.format(p='')} "
            "AND datetime(COALESCE(trashed_at, received_at), ?) <= datetime('now')) "
            "OR datetime(COALESCE(trashed_at, received_at), ?) <= datetime('now')"
            ") ORDER BY id",
            (*self.PURGE_IMMEDIATELY, f"+{self.IMMEDIATE_GRACE_MIN} minutes", f"+{days} days"),
        ).fetchall()
        return [int(r["id"]) for r in rows]

    def immediate_purge_count(self, message_ids: Iterable[int]) -> int:
        """How many of these skip the holding period once a person deletes them (spam and
        flagged mail, :data:`PURGE_IMMEDIATELY`; an agent's mark never counts)."""
        placeholders = ",".join("?" for _ in self.PURGE_IMMEDIATELY)
        return int(self.conn.execute(
            f"SELECT COUNT(*) FROM messages WHERE screening_status IN ({placeholders}) "
            f"AND {_HUMAN_SPAM_SQL.format(p='')} AND purged_at IS NULL "
            "AND id IN (SELECT value FROM json_each(?))",
            (*self.PURGE_IMMEDIATELY, json.dumps([int(i) for i in message_ids])),
        ).fetchone()[0])

    def attachment_paths(self, message_ids: Iterable[int]) -> list[str]:
        ids = self._message_ids(message_ids)
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        rows = self.conn.execute(
            f"SELECT stored_path FROM attachments WHERE message_id IN ({placeholders}) "
            "AND stored_path IS NOT NULL",
            tuple(ids),
        ).fetchall()
        return [str(r["stored_path"]) for r in rows if r["stored_path"]]

    def purge_messages(self, message_ids: Iterable[int]) -> int:
        """Shred message content locally, keeping a one-line tombstone.

        The row itself survives on purpose. ``message_screening_feedback``
        cascades on delete, so dropping the row would erase the very rule the
        user taught by marking the message as spam — and ``drafts`` /
        ``classifications`` reference it without a cascade, so a hard DELETE
        would fail outright once a draft existed. What is destroyed is
        everything that carries content: body, HTML, the AI summary, recipients, links, and the
        attachment rows (their files are removed by the caller, which knows the
        paths from :meth:`attachment_paths`).
        """
        ids = self._message_ids(message_ids)
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        try:
            self.conn.execute(
                f"DELETE FROM message_links WHERE message_id IN ({placeholders})", tuple(ids)
            )
            self.conn.execute(
                f"DELETE FROM attachments WHERE message_id IN ({placeholders})", tuple(ids)
            )
            self._keep_own_words(ids)
            self.conn.execute(
                "DELETE FROM draft_attachments WHERE draft_id IN "
                f"(SELECT id FROM drafts WHERE message_id IN ({placeholders}))",
                tuple(ids),
            )
            # A translation is a copy of the body: it goes with it.
            self.conn.execute(
                f"DELETE FROM message_translations WHERE message_id IN ({placeholders})",
                tuple(ids),
            )
            cur = self.conn.execute(
                "UPDATE messages SET purged_at=?,trashed=1,raw_html=NULL,sanitized_text=NULL,"
                "to_addrs=NULL,cc_addrs=NULL,reply_to_addrs=NULL,has_attachments=0,link_count=0,"
                "summary=NULL "
                f"WHERE id IN ({placeholders}) AND purged_at IS NULL",
                (_now(), *ids),
            )
            # The search index and extracted facts are copies of the content too.
            self.unindex_messages(ids)
            # Same transaction: no open draft may outlive its source.
            self._retire_drafts_of_purged(ids)
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return int(cur.rowcount)

    def _retire_drafts_of_purged(self, message_ids: Iterable[int] | None = None) -> int:
        """REJECT open drafts whose source message is purged and revoke their
        unconsumed send authorizations. Idempotent; does NOT commit."""
        sql = (
            "SELECT d.id, d.guardrail_flags FROM drafts d JOIN messages m ON m.id=d.message_id "
            "WHERE m.purged_at IS NOT NULL AND d.state IN ("
            + ",".join("?" for _ in OPEN_DRAFT_STATES) + ")"
        )
        params: list[Any] = list(OPEN_DRAFT_STATES)
        if message_ids is not None:
            ids = [int(i) for i in message_ids]
            if not ids:
                return 0
            sql += " AND d.message_id IN (" + ",".join("?" for _ in ids) + ")"
            params += ids
        rows = self.conn.execute(sql, params).fetchall()
        now = _now()
        for row in rows:
            try:
                flags = json.loads(row["guardrail_flags"] or "{}")
                if not isinstance(flags, dict):
                    flags = {}
            except ValueError:
                flags = {}
            flags["reason"] = "source_purged"
            self.conn.execute(
                "UPDATE drafts SET state='REJECTED',updated_at=?,guardrail_flags=? WHERE id=?",
                (now, json.dumps(flags), int(row["id"])),
            )
        self._revoke_authorizations([int(r["id"]) for r in rows], commit=False)
        return len(rows)

    #: ``expires_at`` of a revoked authorization: long past, so it can never be
    #: consumed, while ``used_at`` stays NULL (the hourly send cap counts used rows).
    REVOKED_AT = "1970-01-01T00:00:00+00:00"

    def _revoke_authorizations(self, draft_ids: Iterable[int], *, commit: bool = True) -> int:
        ids = [int(i) for i in draft_ids]
        if not ids:
            return 0
        cur = self.conn.execute(
            f"UPDATE send_authorizations SET expires_at=? WHERE used_at IS NULL "
            f"AND draft_id IN ({','.join('?' for _ in ids)})",
            (self.REVOKED_AT, *ids),
        )
        if commit:
            self.conn.commit()
        return int(cur.rowcount)

    def revoke_send_authorizations(self, draft_ids: Iterable[int]) -> int:
        """Make every unconsumed send authorization for these drafts unusable."""
        return self._revoke_authorizations(draft_ids)

    # ----- provider-side delete bookkeeping -----
    def server_locators(self, message_ids: Iterable[int]) -> list[sqlite3.Row]:
        """(message id, account name, folder, uid) for messages still on a server.

        Rows already expunged (``server_deleted_at`` set) are omitted so a
        repeated delete is a no-op rather than a second round-trip, and rows
        with no UID can never be targeted: hand-inserted/demo mail, and mail a server
        move left without one (a negative number, see ``relocate_message``).
        """
        ids = self._message_ids(message_ids)
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        return self.conn.execute(
            "SELECT m.id AS message_id, m.folder, m.uid, a.name AS account_name, "
            "m.message_id AS header_message_id "
            f"FROM messages m JOIN accounts a ON a.id=m.account_id WHERE m.id IN ({placeholders}) "
            "AND m.uid>0 AND m.server_deleted_at IS NULL",
            tuple(ids),
        ).fetchall()

    #: Recorded when the UID at the provider now holds a different message.
    #: Retrying cannot help (the original is not at that UID), so such rows
    #: are left for a human instead of being retried every sweep.
    UID_MISMATCH_ERROR = "uid no longer matches the stored message"

    def server_retry_ids(self, limit: int = 500) -> list[int]:
        """Purged locally, but the provider delete failed: retry the server half.

        ``purge_now`` shreds the local copy even when the provider is
        unreachable, which takes the row out of every trash query — without
        this the provider copy would survive forever.
        """
        return [
            int(r["id"])
            for r in self.conn.execute(
                "SELECT id FROM messages WHERE purged_at IS NOT NULL "
                "AND server_deleted_at IS NULL AND server_delete_error IS NOT NULL "
                "AND uid>0 AND server_delete_error NOT LIKE ? "
                "ORDER BY id LIMIT ?",
                (self.UID_MISMATCH_ERROR + "%", int(limit)),
            ).fetchall()
        ]

    def record_server_delete(
        self,
        message_ids: Iterable[int],
        *,
        error: str | None = None,
    ) -> int:
        """Record the outcome of a provider-side delete.

        Success stamps ``server_deleted_at`` and clears any earlier error;
        failure records the error and leaves ``server_deleted_at`` NULL, so the
        message is still listed as present at the provider and a later retry
        picks it up again.
        """
        ids = self._message_ids(message_ids)
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        if error is None:
            sql = (
                "UPDATE messages SET server_deleted_at=?,server_delete_error=NULL "
                f"WHERE id IN ({placeholders})"
            )
            params: tuple[Any, ...] = (_now(), *ids)
        else:
            sql = (
                "UPDATE messages SET server_delete_error=? "
                f"WHERE id IN ({placeholders})"
            )
            params = (str(error)[:500], *ids)
        cur = self.conn.execute(sql, params)
        self.conn.commit()
        return int(cur.rowcount)

    # ----- message links (controller-side, LLM never sees) -----
    def add_links(self, message_id: int, links: Iterable[tuple[str, str, str]]) -> None:
        try:
            self.conn.executemany(
                "INSERT INTO message_links(message_id,symbol,target,display_text) VALUES(?,?,?,?)",
                [(message_id, sym, tgt, disp) for sym, tgt, disp in links],
            )
            self.conn.commit()
        except sqlite3.Error:
            self.conn.rollback()  # never leave a write transaction open
            raise

    def resolve_links(self, message_id: int) -> dict[str, str]:
        rows = self.conn.execute(
            "SELECT symbol,target FROM message_links WHERE message_id=?", (message_id,)
        ).fetchall()
        return {r["symbol"]: r["target"] for r in rows}

    def list_links(self, message_id: int) -> list[tuple[str, str, str]]:
        """``(symbol, target, display_text)`` in order. UI reveal only; never the bridge."""
        rows = self.conn.execute(
            "SELECT symbol,target,display_text FROM message_links WHERE message_id=? ORDER BY id",
            (message_id,),
        ).fetchall()
        return [(r["symbol"], r["target"], r["display_text"] or "") for r in rows]

    # ----- classifications -----
    def upsert_classification(self, message_id: int, **f: Any) -> None:
        self.conn.execute(
            "INSERT INTO classifications(message_id,category,priority,rationale,injection_risk,"
            "classified_at,model_used) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(message_id) DO UPDATE SET category=excluded.category,"
            "priority=excluded.priority,rationale=excluded.rationale,"
            "injection_risk=excluded.injection_risk,classified_at=excluded.classified_at,"
            "model_used=excluded.model_used",
            (
                message_id,
                f.get("category"),
                f.get("priority"),
                f.get("rationale"),
                f.get("injection_risk"),
                _now(),
                f.get("model_used"),
            ),
        )
        self.conn.commit()

    # ----- drafts -----
    def create_draft(
        self,
        message_id: int | None,
        thread_id: str,
        recipient: str,
        subject: str,
        body: str,
        state: DraftState,
        guardrail_flags: dict | None = None,
        sender_addr: str | None = None,
        site_id: str | None = None,
        about: int | None = None,
        kind: str | None = None,
    ) -> int:
        """``kind`` marks a draft a person started (``compose_kind``)."""
        if site_id is None and message_id is not None:
            account = self.get_account_for_message(message_id)
            site_id = account["site_id"] if account is not None else default_site_id()
            sender_addr = sender_addr or (account["username"] if account is not None else None)
        site = validate_site_id(site_id or default_site_id())
        now = _now()
        cur = self.conn.execute(
            "INSERT INTO drafts(message_id,thread_id,recipient,subject,body,sender_addr,"
            "site_id,state,guardrail_flags,created_at,updated_at,about_message_id,compose_kind) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                message_id,
                thread_id,
                recipient,
                subject,
                body,
                sender_addr,
                site,
                state,
                json.dumps(guardrail_flags or {}),
                now,
                now,
                about,
                kind,
            ),
        )
        self.conn.commit()
        return cur.lastrowid

    def upsert_message_draft(
        self,
        message_id: int,
        thread_id: str,
        recipient: str,
        subject: str,
        body: str,
        state: DraftState,
        guardrail_flags: dict | None = None,
    ) -> int:
        """Create once per inbound message; only deferred rows may be regenerated
        (and a REJECTED one is superseded by a new row)."""
        existing = self.conn.execute(
            "SELECT * FROM drafts WHERE message_id=? ORDER BY id DESC LIMIT 1",
            (int(message_id),),
        ).fetchone()
        # A REJECTED latest draft is finished business: the owner may ask for a
        # fresh one (the rejected row stays as history).
        if existing is None or existing["state"] == "REJECTED":
            return self.create_draft(
                message_id,
                thread_id,
                recipient,
                subject,
                body,
                state,
                guardrail_flags,
            )
        if existing["state"] == "DEFERRED_NO_LLM":
            self.update_draft_state(
                existing["id"],
                state,
                expect_states=["DEFERRED_NO_LLM"],
                recipient=recipient,
                subject=subject,
                body=body,
                guardrail_flags=guardrail_flags or {},
            )
        return int(existing["id"])

    def update_draft_state(
        self,
        draft_id: int,
        state: DraftState,
        *,
        expect_states: Iterable[str] | None,
        expect_body: str | None = None,
        expect_unopened: bool = False,
        expect_rev: int | None = None,
        **f: Any,
    ) -> bool:
        """Set a draft's state and fields. ``expect_unopened``: write only while
        the owner has neither opened nor edited the draft (an agent's write).

        ``expect_states`` is required so no writer can forget the guard; pass
        ``None`` explicitly for an unconditional write. With a list this is a
        compare-and-swap: the row changes only
        if its current state is one of them, and the return value says whether
        it did (False = the row moved on, nothing written). Without it the
        write is unconditional (and still returns True when a row matched).
        ``expect_rev``: the owner's approval. Also requires that ``edit_rev``, bumps
        it and drops the autosaved copy, all in one transaction. A SENT draft never
        keeps a copy.
        """
        sets = ["state=?", "updated_at=?"]
        vals: list[Any] = [state, _now()]
        for k in (
            "approved_by",
            "approved_at",
            "sent_at",
            "body",
            "recipient",
            "subject",
            "sender_addr",
        ):
            if k in f:
                sets.append(f"{k}=?")
                vals.append(f[k])
        if "guardrail_flags" in f:
            sets.append("guardrail_flags=?")
            vals.append(json.dumps(f["guardrail_flags"]))
        vals.append(draft_id)
        where = "id=?"
        if expect_states is not None:
            exp = [str(x).upper() for x in expect_states]
            if not exp:
                return False
            where += f" AND state IN ({','.join('?' * len(exp))})"
            vals.extend(exp)
        if expect_unopened:
            where += " AND human_opened_at IS NULL AND COALESCE(human_edited,0)=0"
        if expect_body is not None:  # a newer edit of the text wins
            where += " AND COALESCE(body,'')=?"
            vals.append(expect_body)
        if expect_rev is not None:
            sets.append("edit_rev=edit_rev+1")
            where += " AND edit_rev=?"
            vals.append(int(expect_rev))
        # No rollback here: another thread's send record may be in the same transaction.
        cur = self.conn.execute(f"UPDATE drafts SET {','.join(sets)} WHERE {where}", vals)
        if cur.rowcount == 1 and (expect_rev is not None or state == "SENT"):
            self.conn.execute("DELETE FROM draft_working_copies WHERE draft_id=?", (draft_id,))
        self.conn.commit()
        return cur.rowcount == 1

    def get_draft(self, draft_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()

    def get_draft_for_site(self, draft_id: int, site_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM drafts WHERE id=? AND site_id=? AND autosave_only=0",
            (int(draft_id), validate_site_id(site_id)),
        ).fetchone()

    def latest_draft_for_message(self, message_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM drafts WHERE message_id=? ORDER BY id DESC LIMIT 1",
            (int(message_id),),
        ).fetchone()

    def drafts_by_state(self, state: DraftState) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM drafts WHERE state=? ORDER BY created_at DESC", (state,)
        ).fetchall()

    def message_is_live(self, message_id: int) -> bool:
        """True while the message exists and is not trashed, archived or purged.

        The one predicate every producer of AI work shares, so a mail the owner
        has put away never gets (or keeps) a drafted reply.
        """
        row = self.conn.execute(
            "SELECT trashed, archived, purged_at FROM messages WHERE id=?",
            (int(message_id),),
        ).fetchone()
        return bool(
            row is not None
            and not row["trashed"]
            and not row["archived"]
            and row["purged_at"] is None
        )

    def deferred_drafts(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT d.* FROM drafts d LEFT JOIN messages m ON m.id=d.message_id "
            f"WHERE d.state='DEFERRED_NO_LLM' AND {ACTIVE_DRAFT_SQL} "
            "AND (m.id IS NULL OR m.archived=0) ORDER BY d.created_at DESC"
        ).fetchall()

    def draft_counts(self, site_id: str | None = None) -> dict[str, int]:
        """Counts per draft state (for the inbox stat chips / tab badges)."""
        sql = (
            "SELECT d.state AS state, COUNT(*) AS n FROM drafts d "
            "LEFT JOIN messages m ON m.id=d.message_id "
            f"WHERE {ACTIVE_DRAFT_SQL} AND d.autosave_only=0"
        )
        params: tuple[Any, ...] = ()
        if site_id is not None:
            sql += " AND d.site_id=?"
            params = (validate_site_id(site_id),)
        sql += " GROUP BY d.state"
        rows = self.conn.execute(sql, params).fetchall()
        return {r["state"]: r["n"] for r in rows}

    def drafts_overview(self, state: DraftState | None = None) -> list[sqlite3.Row]:
        """Drafts joined with their source message + classification in ONE query
        (the inbox previously issued 2 extra queries per row). ``state=None``
        returns all states, newest first."""
        q = (
            "SELECT d.*, COALESCE(m.from_addr,d.sender_addr) AS from_addr, "
            "m.from_name, m.received_at, "
            "c.category, c.priority, c.injection_risk "
            "FROM drafts d "
            "LEFT JOIN messages m ON m.id = d.message_id "
            "LEFT JOIN classifications c ON c.message_id = d.message_id "
            f"WHERE {ACTIVE_DRAFT_SQL} AND d.autosave_only=0 "
        )
        params: tuple[Any, ...] = ()
        if state:
            q += "AND d.state=? "
            params = (state,)
        q += "ORDER BY d.created_at DESC"
        return self.conn.execute(q, params).fetchall()

    # ----- human-authored local drafts -----
    def create_manual_draft(
        self,
        from_addr: str,
        to_addr: str,
        subject: str,
        body: str,
        site_id: str = DEFAULT_SITE_ID,
        about: int | None = None,
    ) -> int:
        """``about`` = the mail whose text it quotes or forwards; private like that mail."""
        import uuid

        return self.create_draft(
            message_id=None,
            thread_id=f"manual:{uuid.uuid4().hex}",
            recipient=to_addr.strip(),
            subject=subject,
            body=body,
            state="DRAFT",
            sender_addr=from_addr.strip(),
            site_id=validate_site_id(site_id),
            about=about,
        )

    def get_manual_draft(self, draft_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT d.*,d.sender_addr AS from_addr FROM drafts d "
            "WHERE id=? AND message_id IS NULL AND state IN ('DRAFT','SENT')",
            (int(draft_id),),
        ).fetchone()

    def list_manual_drafts(
        self, site_id: str | None = None, state: str = "DRAFT"
    ) -> list[sqlite3.Row]:
        state = state.upper()
        if state not in {"DRAFT", "SENT"}:
            raise ValueError("manual draft state must be DRAFT or SENT")
        sql = (
            "SELECT d.*,d.sender_addr AS from_addr FROM drafts d "
            "WHERE message_id IS NULL AND state=?"
        )
        values: list[Any] = [state]
        if site_id is not None:
            sql += " AND site_id=?"
            values.append(validate_site_id(site_id))
        sql += " ORDER BY updated_at DESC, id DESC"
        return self.conn.execute(sql, values).fetchall()

    def update_manual_draft(
        self,
        draft_id: int,
        from_addr: str,
        to_addr: str,
        subject: str,
        body: str,
    ) -> bool:
        cur = self.conn.execute(
            "UPDATE drafts SET sender_addr=?,recipient=?,subject=?,body=?,updated_at=? "
            "WHERE id=? AND message_id IS NULL AND state='DRAFT'",
            (from_addr.strip(), to_addr.strip(), subject, body, _now(), int(draft_id)),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def delete_manual_draft(self, draft_id: int) -> bool:
        cur = self.conn.execute(
            "DELETE FROM drafts WHERE id=? AND message_id IS NULL AND state='DRAFT'",
            (int(draft_id),),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def mark_manual_draft_sent(self, draft_id: int, sent_at: str | None = None) -> bool:
        cur = self.conn.execute(
            "UPDATE drafts SET state='SENT',sent_at=?,updated_at=? "
            "WHERE id=? AND message_id IS NULL AND state='DRAFT'",
            (sent_at or _now(), _now(), int(draft_id)),
        )
        if cur.rowcount == 1:
            self.conn.execute("DELETE FROM draft_working_copies WHERE draft_id=?", (int(draft_id),))
        self.conn.commit()
        return cur.rowcount == 1

    def thread_started_by_us(
        self, thread_id: str | None, sender: str | None = None
    ) -> bool:
        """True when ``thread_id`` is the Message-ID of mail this app sent.

        With ``sender`` the sent message must also have been addressed to that
        address (To/Cc as recorded): a Message-ID is known to everyone who got
        the mail, so the id alone must not buy trust.
        """
        tid = str(thread_id or "").strip()
        if not tid:
            return False
        if self._sent_thread_root(tid, sender):
            return True
        # Some clients thread a reply off the correspondent's OWN previous
        # message (In-Reply-To = their mail, no References to ours). Follow that
        # one hop: the referenced message must be from the same sender and sit
        # in a thread we started with them.
        if sender is None:
            return False
        want = _addr_set(sender)
        row = self.conn.execute(
            "SELECT thread_id, from_addr FROM messages WHERE message_id=? LIMIT 1", (tid,)
        ).fetchone()
        if row is None or not want or not (want & _addr_set(row["from_addr"])):
            return False
        parent = str(row["thread_id"] or "").strip()
        return bool(parent and parent != tid and self._sent_thread_root(parent, sender))

    def references_for(self, message_id: str | None) -> str | None:
        """The References header of an answer to ``message_id``: the first mail of its thread, then
        itself. Without the first one, the next answer would start a thread of its own."""
        if not message_id:
            return None
        row = self.conn.execute(
            "SELECT thread_id FROM messages WHERE message_id=? LIMIT 1", (message_id,)).fetchone()
        root = str(row["thread_id"] or "") if row is not None else ""
        return f"{root} {message_id}" if root.startswith("<") and root != message_id else message_id

    def _sent_thread_root(self, tid: str, sender: str | None) -> bool:
        rows = self.conn.execute(
            f"SELECT {_SENT_PEOPLE_SQL} AS people FROM sent_messages "
            "WHERE smtp_message_id=? AND outcome='SENT'",
            (tid,),
        ).fetchall()
        if sender is None:
            return bool(rows)
        want = _addr_set(sender)
        if not want:
            return False
        return any(want & _addr_set(r["people"]) for r in rows)

    def has_sent_to(self, addr: str) -> bool:
        """True when the owner has actually sent mail to ``addr``: a SENT record, or a mail in
        the Sent folder on the mail server.

        This is the "emailed before" test: unlike the recipient allowlist it is
        never written by the drafter, only by a real transmission.
        """
        want = _addr_set(addr)
        if not want:
            return False
        needle = sorted(want)[0]
        rows = self.conn.execute(
            f"SELECT {_SENT_PEOPLE_SQL} AS people FROM sent_messages WHERE outcome='SENT' "
            f"AND lower({_SENT_PEOPLE_SQL}) LIKE ?",
            (f"%{needle}%",),
        ).fetchall()
        rows += self.conn.execute(
            f"SELECT {_SENT_PEOPLE_SQL} AS people FROM sent_copies WHERE lower({_SENT_PEOPLE_SQL}) LIKE ?",
            (f"%{needle}%",),
        ).fetchall()
        return any(want & _addr_set(r["people"]) for r in rows)

    def count_audit_tool_calls(self, tool: str, since_iso: str) -> int:
        """Agent attempts for ``tool`` at or after ``since_iso``: ``tool_call`` rows
        plus guardrail ``block`` rows, so refused attempts count toward caps."""
        row = self.conn.execute(
            "SELECT COUNT(*) FROM audit_log WHERE event IN ('tool_call','block') AND ts>=? "
            "AND json_extract(detail_json,'$.tool')=?",
            (since_iso, str(tool)),
        ).fetchone()
        return int(row[0])

    def count_audit_events(
        self, event: str, since_iso: str, *, action: str | None = None, actor: str | None = None
    ) -> int:
        """Audit rows of ``event`` since ``since_iso``, optionally for one
        ``detail.action`` and/or actor."""
        sql = "SELECT COUNT(*) FROM audit_log WHERE event=? AND ts>=?"
        params: list[Any] = [str(event), since_iso]
        if action is not None:
            sql += " AND json_extract(detail_json,'$.action')=?"
            params.append(action)
        if actor is not None:
            sql += " AND actor=?"
            params.append(actor)
        return int(self.conn.execute(sql, params).fetchone()[0])

    def record_manual_sent(
        self,
        from_addr: str,
        to_addr: str,
        subject: str,
        body: str,
        site_id: str = DEFAULT_SITE_ID,
    ) -> int:
        draft_id = self.create_manual_draft(from_addr, to_addr, subject, body, site_id=site_id)
        self.mark_manual_draft_sent(draft_id)
        return draft_id

    # ----- conversational AI revision transcript -----
    def create_ai_revision(
        self,
        draft_id: int,
        feedback: str,
        body: str,
        model_used: str,
        role: str = "assistant",
    ) -> int:
        if role not in {"user", "assistant"}:
            raise ValueError("role must be 'user' or 'assistant'")
        if self.get_draft(int(draft_id)) is None:
            raise ValueError("draft does not exist")
        cur = self.conn.execute(
            "INSERT INTO ai_revisions(draft_id,role,feedback,body,model_used,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (int(draft_id), role, feedback, body, model_used, _now()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def list_ai_revisions(self, draft_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM ai_revisions WHERE draft_id=? ORDER BY id",
            (int(draft_id),),
        ).fetchall()

    # ----- site-scoped response templates -----
    @staticmethod
    def _validate_response_template(
        name: str,
        category: str,
        subject: str,
        body: str,
        shortcut: str,
    ) -> tuple[str, str, str, str, str]:
        from ..response_templates import validate_template_text

        clean_name = str(name or "").strip()
        clean_category = str(category or "").strip() or "General"
        clean_subject = str(subject or "").strip()
        clean_body = str(body or "").strip()
        clean_shortcut = str(shortcut or "").strip()
        if not clean_name:
            raise ValueError("template name is required")
        if not clean_body:
            raise ValueError("template body is required")
        validate_template_text(clean_subject)
        validate_template_text(clean_body)
        return (
            clean_name,
            clean_category,
            clean_subject,
            clean_body,
            clean_shortcut,
        )

    def list_response_templates(self, site_id: str) -> list[sqlite3.Row]:
        site = validate_site_id(site_id)
        return self.conn.execute(
            "SELECT * FROM response_templates WHERE site_id=? "
            "ORDER BY category COLLATE NOCASE,name COLLATE NOCASE",
            (site,),
        ).fetchall()

    def get_response_template(
        self, template_id: int, site_id: str | None = None
    ) -> sqlite3.Row | None:
        if site_id is None:
            return self.conn.execute(
                "SELECT * FROM response_templates WHERE id=?", (int(template_id),)
            ).fetchone()
        return self.conn.execute(
            "SELECT * FROM response_templates WHERE id=? AND site_id=?",
            (int(template_id), validate_site_id(site_id)),
        ).fetchone()

    def create_response_template(
        self,
        site_id: str,
        name: str,
        category: str,
        subject: str,
        body: str,
        shortcut: str = "",
    ) -> int:
        site = validate_site_id(site_id or default_site_id())
        clean = self._validate_response_template(name, category, subject, body, shortcut)
        now = _now()
        cur = self.conn.execute(
            "INSERT INTO response_templates("
            "site_id,name,category,subject,body,shortcut,is_system,created_at,updated_at"
            ") VALUES(?,?,?,?,?,?,0,?,?)",
            (site, *clean, now, now),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def update_response_template(
        self,
        template_id: int,
        site_id: str,
        name: str,
        category: str,
        subject: str,
        body: str,
        shortcut: str = "",
    ) -> bool:
        site = validate_site_id(site_id)
        clean = self._validate_response_template(name, category, subject, body, shortcut)
        cur = self.conn.execute(
            "UPDATE response_templates SET name=?,category=?,subject=?,body=?,"
            "shortcut=?,updated_at=? WHERE id=? AND site_id=?",
            (*clean, _now(), int(template_id), site),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def save_response_template(
        self,
        site_id: str,
        name: str,
        category: str,
        subject: str,
        body: str,
        shortcut: str = "",
        template_id: int | None = None,
    ) -> int:
        """Create a template, or update an existing template in the same site."""
        if template_id is None:
            return self.create_response_template(site_id, name, category, subject, body, shortcut)
        if not self.update_response_template(
            template_id, site_id, name, category, subject, body, shortcut
        ):
            raise ValueError("response template does not belong to site")
        return int(template_id)

    def delete_response_template(self, template_id: int, site_id: str | None = None) -> bool:
        template = self.get_response_template(int(template_id), site_id)
        if template is None or bool(template["is_system"]):
            return False
        cur = self.conn.execute("DELETE FROM response_templates WHERE id=?", (int(template_id),))
        self.conn.commit()
        return cur.rowcount == 1

    # ----- recipient allowlist -----
    def record_allowlist(self, addr: str, source: str) -> None:
        domain = addr.split("@")[-1].lower() if "@" in addr else ""
        now = _now()
        self.conn.execute(
            "INSERT INTO recipient_allowlist(addr,domain,first_seen,last_seen,msg_count,source) "
            "VALUES(?,?,?,?,1,?) ON CONFLICT(addr) DO UPDATE SET last_seen=excluded.last_seen,"
            "msg_count=msg_count+1",
            (addr.lower(), domain, now, now, source),
        )
        self.conn.commit()

    def is_allowlisted(self, addr: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM recipient_allowlist WHERE addr=?", (addr.lower(),)
        ).fetchone()
        return row is not None

    def allowlisted_domains(self) -> set[str]:
        rows = self.conn.execute("SELECT DISTINCT domain FROM recipient_allowlist").fetchall()
        return {r["domain"] for r in rows if r["domain"]}

    # ----- site-scoped reference documents -----
    def create_reference_document(
        self,
        site_id: str,
        filename: str,
        stored_path: str,
        mime_type: str,
        size_bytes: int,
    ) -> int:
        site = validate_site_id(site_id or default_site_id())
        name = Path(filename).name.strip()
        if not name:
            raise ValueError("filename is required")
        now = _now()
        cur = self.conn.execute(
            "INSERT INTO reference_documents(site_id,filename,stored_path,mime_type,"
            "size_bytes,status,error_text,chunk_count,created_at,updated_at) "
            "VALUES(?,?,?,?,?,'UPLOADED',NULL,0,?,?)",
            (
                site,
                name,
                str(stored_path),
                mime_type or "application/octet-stream",
                max(0, int(size_bytes)),
                now,
                now,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def upsert_managed_reference_document(
        self,
        site_id: str,
        managed_key: str,
        filename: str,
        stored_path: str,
        mime_type: str,
        size_bytes: int,
        content_sha256: str,
    ) -> tuple[int, bool]:
        """Create or refresh an app-managed reference.

        The boolean reports whether the document needs indexing: new content,
        a changed digest, or an existing row which is not currently READY.
        """
        site = validate_site_id(site_id)
        key = str(managed_key or "").strip()
        digest = str(content_sha256 or "").strip().lower()
        name = Path(filename).name.strip()
        if not key:
            raise ValueError("managed_key is required")
        if not name:
            raise ValueError("filename is required")
        if not digest:
            raise ValueError("content_sha256 is required")
        existing = self.conn.execute(
            "SELECT * FROM reference_documents WHERE managed_key=?", (key,)
        ).fetchone()
        now = _now()
        if existing is None:
            cur = self.conn.execute(
                "INSERT INTO reference_documents("
                "site_id,filename,stored_path,mime_type,managed_key,content_sha256,"
                "size_bytes,status,error_text,chunk_count,created_at,updated_at"
                ") VALUES(?,?,?,?,?,?,?,'UPLOADED',NULL,0,?,?)",
                (
                    site,
                    name,
                    str(stored_path),
                    mime_type or "application/octet-stream",
                    key,
                    digest,
                    max(0, int(size_bytes)),
                    now,
                    now,
                ),
            )
            self.conn.commit()
            return int(cur.lastrowid), True
        if existing["site_id"] != site:
            raise ValueError("managed reference key belongs to another site")

        changed = str(existing["content_sha256"] or "").lower() != digest
        needs_index = changed or existing["status"] != "READY"
        status = "UPLOADED" if changed else existing["status"]
        error_text = None if changed else existing["error_text"]
        chunk_count = 0 if changed else int(existing["chunk_count"] or 0)
        self.conn.execute(
            "UPDATE reference_documents SET filename=?,stored_path=?,mime_type=?,"
            "content_sha256=?,size_bytes=?,status=?,error_text=?,chunk_count=?,"
            "updated_at=? WHERE id=?",
            (
                name,
                str(stored_path),
                mime_type or "application/octet-stream",
                digest,
                max(0, int(size_bytes)),
                status,
                error_text,
                chunk_count,
                now,
                int(existing["id"]),
            ),
        )
        self.conn.commit()
        return int(existing["id"]), needs_index

    def list_reference_documents(self, site_id: str | None = None) -> list[sqlite3.Row]:
        sql = "SELECT * FROM reference_documents"
        params: tuple[Any, ...] = ()
        if site_id is not None:
            sql += " WHERE site_id=?"
            params = (validate_site_id(site_id),)
        sql += " ORDER BY created_at DESC, id DESC"
        return self.conn.execute(sql, params).fetchall()

    def get_reference_document(self, document_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM reference_documents WHERE id=?", (int(document_id),)
        ).fetchone()

    def update_reference_document_status(
        self,
        document_id: int,
        status: str,
        error_text: str | None = None,
        chunk_count: int | None = None,
    ) -> bool:
        status = status.upper()
        if status not in {"UPLOADED", "INDEXING", "READY", "ERROR"}:
            raise ValueError("invalid reference document status")
        sets = ["status=?", "error_text=?", "updated_at=?"]
        vals: list[Any] = [status, error_text, _now()]
        if chunk_count is not None:
            sets.append("chunk_count=?")
            vals.append(max(0, int(chunk_count)))
        vals.append(int(document_id))
        cur = self.conn.execute(f"UPDATE reference_documents SET {','.join(sets)} WHERE id=?", vals)
        self.conn.commit()
        return cur.rowcount == 1

    def replace_document_chunks(
        self,
        document_id: int,
        site_id: str,
        chunks: list[dict[str, Any]],
    ) -> int:
        site = validate_site_id(site_id or default_site_id())
        doc = self.get_reference_document(int(document_id))
        if doc is None or doc["site_id"] != site:
            raise ValueError("reference document does not belong to site")
        old_ids = [
            int(r["id"])
            for r in self.conn.execute(
                "SELECT id FROM chunks WHERE reference_document_id=?", (int(document_id),)
            ).fetchall()
        ]
        try:
            if self.vec_enabled and old_ids:
                placeholders = ",".join("?" * len(old_ids))
                self.conn.execute(
                    f"DELETE FROM chunk_embeddings WHERE chunk_id IN ({placeholders})", old_ids
                )
            self.conn.execute(
                "DELETE FROM chunks WHERE reference_document_id=?", (int(document_id),)
            )
            count = 0
            for item in chunks:
                text = str(item.get("text") or "").strip()
                if not text:
                    continue
                cur = self.conn.execute(
                    "INSERT INTO chunks(source_kind,source_id,thread_id,text,token_count,"
                    "site_id,reference_document_id) VALUES('reference_document',?,?,?,? ,?,?)",
                    (
                        str(document_id),
                        None,
                        text,
                        int(item.get("token_count") or 0),
                        site,
                        int(document_id),
                    ),
                )
                embedding = item.get("embedding")
                if self.vec_enabled and embedding:
                    import struct

                    blob = struct.pack(f"{len(embedding)}f", *embedding)
                    self.conn.execute(
                        "INSERT INTO chunk_embeddings(chunk_id,embedding) VALUES(?,?)",
                        (int(cur.lastrowid), blob),
                    )
                count += 1
            self.conn.execute(
                "UPDATE reference_documents SET status='READY',error_text=NULL,"
                "chunk_count=?,updated_at=? WHERE id=?",
                (count, _now(), int(document_id)),
            )
            self.conn.commit()
            return count
        except Exception:
            self.conn.rollback()
            raise

    def search_reference_chunks(
        self, site_id: str, query: str, limit: int = 5
    ) -> list[sqlite3.Row]:
        """Dependency-free lexical fallback for site-scoped reference search."""
        site = validate_site_id(site_id)
        terms = [t for t in str(query or "").strip().split() if len(t) >= 2][:8]
        if not terms:
            return []
        clauses = " OR ".join("LOWER(c.text) LIKE ?" for _ in terms)
        params: list[Any] = [site, *[f"%{t.lower()}%" for t in terms], int(limit)]
        return self.conn.execute(
            "SELECT c.*,r.filename FROM chunks c "
            "JOIN reference_documents r ON r.id=c.reference_document_id "
            "WHERE c.site_id=? AND c.source_kind='reference_document' "
            f"AND ({clauses}) ORDER BY c.id DESC LIMIT ?",
            params,
        ).fetchall()

    @staticmethod
    def _important_row(row: sqlite3.Row) -> dict[str, Any]:
        """A weekly-summary line; agents read it, so a private mail keeps only its place."""
        from ..privacy import WITHHELD

        out = dict(row)
        if out.pop("owner_private"):
            out.update(from_addr="", from_name="", subject=WITHHELD, private=True)
        return out

    def weekly_summary(self, site_id: str, days: int = 7) -> dict[str, Any]:
        site = validate_site_id(site_id)
        days = max(1, min(int(days), 31))
        modifier = f"-{days} days"
        received = self.conn.execute(
            "SELECT COUNT(*) AS n,COALESCE(SUM(CASE WHEN m.seen=0 THEN 1 ELSE 0 END),0) "
            "AS unread FROM messages m JOIN accounts a ON a.id=m.account_id "
            "WHERE a.site_id=? AND datetime(m.received_at)>=datetime('now',?)",
            (site, modifier),
        ).fetchone()
        categories = self.conn.execute(
            "SELECT c.category,COUNT(*) AS n FROM classifications c "
            "JOIN messages m ON m.id=c.message_id JOIN accounts a ON a.id=m.account_id "
            "WHERE a.site_id=? AND datetime(c.classified_at)>=datetime('now',?) "
            "GROUP BY c.category ORDER BY n DESC",
            (site, modifier),
        ).fetchall()
        important = self.conn.execute(
            "SELECT m.id,m.from_addr,m.from_name,m.subject,m.received_at,m.owner_private,c.category,c.priority "
            "FROM messages m JOIN accounts a ON a.id=m.account_id "
            "LEFT JOIN classifications c ON c.message_id=m.id "
            "WHERE a.site_id=? AND datetime(m.received_at)>=datetime('now',?) "
            "ORDER BY COALESCE(c.priority,0) DESC,m.received_at DESC LIMIT 10",
            (site, modifier),
        ).fetchall()
        refs = self.conn.execute(
            "SELECT status,COUNT(*) AS n FROM reference_documents WHERE site_id=? GROUP BY status",
            (site,),
        ).fetchall()
        return {
            "site_id": site,
            "days": days,
            "received": int(received["n"] or 0),
            "unread": int(received["unread"] or 0),
            "quarantined": self.quarantined_count(site),
            "screening": {
                key: value
                for key, value in self.triage_counts(site).items()
                if key in {"questionable", "spam"}
            },
            "drafts": self.draft_counts(site),
            "categories": {r["category"]: int(r["n"]) for r in categories},
            "references": {r["status"]: int(r["n"]) for r in refs},
            "important": [self._important_row(r) for r in important],
        }

    def dashboard_snapshot(
        self,
        site_id: str | None = None,
        recent_limit: int = 6,
        draft_limit: int = 6,
        include_sites: bool = False,
    ) -> dict[str, Any]:
        """Return one read-only aggregate for the dashboard.

        No message bodies or credentials are included in the account summary.
        """
        site = validate_site_id(site_id) if site_id is not None else None
        recent_limit = max(1, min(int(recent_limit), 50))
        draft_limit = max(1, min(int(draft_limit), 50))

        received = self.received_counts(site)
        draft_counts = self.draft_counts(site)
        manual_sql = ("SELECT COUNT(*) AS n FROM drafts WHERE message_id IS NULL AND state='DRAFT' "
                      "AND autosave_only=0")
        manual_params: tuple[Any, ...] = ()
        if site is not None:
            manual_sql += " AND site_id=?"
            manual_params = (site,)
        manual_row = self.conn.execute(manual_sql, manual_params).fetchone()

        refs_sql = (
            "SELECT status,COUNT(*) AS n FROM reference_documents"
            + (" WHERE site_id=?" if site is not None else "")
            + " GROUP BY status"
        )
        refs_rows = self.conn.execute(refs_sql, (site,) if site is not None else ()).fetchall()
        references = {r["status"]: int(r["n"]) for r in refs_rows}
        references["total"] = sum(references.values())

        accounts_sql = "SELECT id,name,kind,host,port,username,site_id FROM accounts"
        account_params: tuple[Any, ...] = ()
        if site is not None:
            accounts_sql += " WHERE site_id=?"
            account_params = (site,)
        accounts_sql += " ORDER BY site_id,name"
        accounts = [dict(row) for row in self.conn.execute(accounts_sql, account_params).fetchall()]

        actionable_sql = (
            "SELECT d.*,COALESCE(m.from_addr,d.sender_addr) AS from_addr,"
            "m.from_name,m.received_at,c.category,c.priority,c.injection_risk "
            "FROM drafts d "
            "LEFT JOIN messages m ON m.id=d.message_id "
            "LEFT JOIN classifications c ON c.message_id=d.message_id "
            f"WHERE {ACTIVE_DRAFT_SQL} AND d.state IN ('PENDING','BLOCKED','DEFERRED_NO_LLM')"
        )
        actionable_params: list[Any] = []
        if site is not None:
            actionable_sql += " AND d.site_id=?"
            actionable_params.append(site)
        actionable_sql += (
            " ORDER BY CASE d.state WHEN 'BLOCKED' THEN 0 WHEN 'PENDING' THEN 1 "
            "ELSE 2 END,COALESCE(c.priority,0) DESC,d.updated_at DESC,d.id DESC LIMIT ?"
        )
        actionable_params.append(draft_limit)
        actionable = [
            dict(row)
            for row in self.conn.execute(actionable_sql, tuple(actionable_params)).fetchall()
        ]

        snapshot: dict[str, Any] = {
            "site_id": site,
            "received": received,
            "drafts": draft_counts,
            "draft_total": sum(draft_counts.values()),
            "manual_drafts": int(manual_row["n"] or 0),
            "references": references,
            "accounts": accounts,
            "triage": self.triage_counts(site),
            "recent_received": [
                dict(row) for row in self.list_received(recent_limit, site_id=site)
            ],
            "needs_reply": [
                dict(row)
                for row in self.list_received(recent_limit, site_id=site, needs_reply_only=True)
            ],
            "quarantined_messages": [
                dict(row)
                for row in self.list_received(recent_limit, site_id=site, quarantined_only=True)
            ],
            "questionable_messages": [
                dict(row)
                for row in self.list_received(recent_limit, site_id=site, questionable_only=True)
            ],
            "actionable_drafts": actionable,
        }
        if site is None and include_sites:
            # Opt-in: each per-site snapshot is another ~15 queries and the
            # dashboard page itself never reads this key.
            snapshot["sites"] = {
                candidate: self.dashboard_snapshot(
                    candidate, recent_limit=recent_limit, draft_limit=draft_limit
                )
                for candidate in sorted(VALID_SITES)
            }
        return snapshot

    def delete_reference_document(self, document_id: int) -> bool:
        doc = self.get_reference_document(int(document_id))
        if doc is None:
            return False
        if doc["managed_key"] is not None:
            return False
        chunk_ids = [
            int(r["id"])
            for r in self.conn.execute(
                "SELECT id FROM chunks WHERE reference_document_id=?", (int(document_id),)
            ).fetchall()
        ]
        try:
            if self.vec_enabled and chunk_ids:
                placeholders = ",".join("?" * len(chunk_ids))
                self.conn.execute(
                    f"DELETE FROM chunk_embeddings WHERE chunk_id IN ({placeholders})", chunk_ids
                )
            self.conn.execute(
                "DELETE FROM chunks WHERE reference_document_id=?", (int(document_id),)
            )
            self.conn.execute("DELETE FROM reference_documents WHERE id=?", (int(document_id),))
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

        # Delete only files inside the app-owned reference library.
        try:
            from ..paths import data_dir

            root = (data_dir() / "references").resolve()
            path = Path(doc["stored_path"]).expanduser().resolve()
            if path.is_relative_to(root):
                path.unlink(missing_ok=True)
        except OSError as e:
            log.warning("reference file cleanup failed for document %s: %s", document_id, e)
        return True

    # ----- chunks / embeddings (RAG) -----
    def add_chunk(
        self,
        source_kind: str,
        source_id: str,
        thread_id: str | None,
        text: str,
        token_count: int,
        site_id: str = DEFAULT_SITE_ID,
        reference_document_id: int | None = None,
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO chunks(source_kind,source_id,thread_id,text,token_count,site_id,"
            "reference_document_id) VALUES(?,?,?,?,?,?,?)",
            (
                source_kind,
                source_id,
                thread_id,
                text,
                token_count,
                validate_site_id(site_id),
                reference_document_id,
            ),
        )
        self.conn.commit()
        return cur.lastrowid

    def add_embedding(self, chunk_id: int, embedding: list[float]) -> None:
        if not self.vec_enabled:
            return
        import struct

        blob = struct.pack(f"{len(embedding)}f", *embedding)
        self.conn.execute(
            "INSERT OR REPLACE INTO chunk_embeddings(chunk_id, embedding) VALUES(?, ?)",
            (chunk_id, blob),
        )
        self.conn.commit()

    def knn_chunks(
        self,
        embedding: list[float],
        k: int,
        thread_id: str | None = None,
        site_id: str | None = None,
        reference_only: bool = False,
    ) -> list[dict[str, Any]]:
        """KNN over chunk_embeddings, optionally scoped to a single thread
        (prevents cross-thread history bleed, spec §4 / §5)."""
        if not self.vec_enabled:
            return []
        import struct

        blob = struct.pack(f"{len(embedding)}f", *embedding)
        # vec0 applies LIMIT before our ordinary chunks-table filters. When a
        # site/thread/reference scope is requested, scan all stored vectors so
        # globally closer chunks from another site cannot crowd out valid hits.
        scan_limit = k
        if thread_id is not None or site_id is not None or reference_only:
            count_row = self.conn.execute("SELECT COUNT(*) AS n FROM chunks").fetchone()
            scan_limit = max(k, int(count_row["n"] or 0))
        rows = self.conn.execute(
            "SELECT chunk_id, distance FROM chunk_embeddings "
            "WHERE embedding MATCH ? ORDER BY distance LIMIT ?",
            (blob, scan_limit),
        ).fetchall()
        ids = [int(r["chunk_id"]) for r in rows]
        if not ids:
            return []
        distances = {int(r["chunk_id"]): float(r["distance"]) for r in rows}
        placeholders = ",".join("?" * len(ids))
        q = f"SELECT * FROM chunks WHERE id IN ({placeholders})"
        params: list[Any] = list(ids)
        if site_id is not None:
            q += " AND site_id=?"
            params.append(validate_site_id(site_id))
        if thread_id:
            q += " AND (thread_id=? OR thread_id IS NULL)"
            params.append(thread_id)
        if reference_only:
            q += " AND source_kind='reference_document'"
        fetched = self.conn.execute(q, params).fetchall()
        by_id = {int(r["id"]): dict(r) for r in fetched}
        out: list[dict[str, Any]] = []
        for chunk_id in ids:
            if chunk_id in by_id:
                item = by_id[chunk_id]
                item["distance"] = distances[chunk_id]
                out.append(item)
                if len(out) >= k:
                    break
        return out

    # ----- audit log (chained hash; full impl in audit/log.py) -----
    def last_audit_hash(self) -> str | None:
        row = self.conn.execute(
            "SELECT this_hash FROM audit_log ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return row["this_hash"] if row else None

    def append_audit_chained(
        self,
        ts: str,
        actor: str,
        event: str,
        subject_table: str | None,
        subject_id: int | None,
        detail_json: str,
        hasher: Callable[[str | None], str],
    ) -> tuple[int, str]:
        """Read the chain tail and append the next link atomically.

        ``hasher(prev_hash)`` computes ``this_hash``. The read+insert runs
        under a process-wide lock AND a ``BEGIN IMMEDIATE`` transaction (when
        this connection has none open), so two appenders — UI worker thread
        and the agent loop, or a second process — can never both chain onto
        the same predecessor and break ``verify_chain``.
        """
        with _AUDIT_APPEND_LOCK:
            began = False
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN IMMEDIATE")
                began = True
            try:
                broken_at = self._audit_head_broken_at()
                prev_hash = self.last_audit_hash()
                this_hash = hasher(prev_hash)
                cur = self.conn.execute(
                    "INSERT INTO audit_log(ts,actor,event,subject_table,subject_id,"
                    "detail_json,prev_hash,this_hash) VALUES(?,?,?,?,?,?,?,?)",
                    (ts, actor, event, subject_table, subject_id, detail_json,
                     prev_hash, this_hash),
                )
                self.conn.execute(
                    "INSERT INTO audit_head(id,last_id,last_hash,broken_at) VALUES(1,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET last_id=excluded.last_id,"
                    "last_hash=excluded.last_hash,broken_at=excluded.broken_at",
                    (int(cur.lastrowid or 0), this_hash, broken_at),
                )
                self.conn.commit()
            except Exception:
                if began:
                    self.conn.rollback()
                raise
            return int(cur.lastrowid), this_hash

    def _audit_head_broken_at(self) -> int | None:
        """How many audit rows were left when the newest recorded one was found gone
        or changed (rows deleted from the end), or None while the end is intact."""
        head = self.conn.execute("SELECT * FROM audit_head WHERE id=1").fetchone()
        if head is None:
            return None
        if head["broken_at"] is not None:
            return int(head["broken_at"])
        row = self.conn.execute(
            "SELECT this_hash FROM audit_log WHERE id=?", (int(head["last_id"]),)
        ).fetchone()
        if row is not None and row["this_hash"] == head["last_hash"]:
            return None
        return int(self.conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0])

    def audit_snapshot(self) -> tuple[list[sqlite3.Row], int | None]:
        """Every audit row and :meth:`_audit_head_broken_at`, read at one moment (a row
        appended in between must not look like tampering)."""
        self.conn.execute("BEGIN")
        try:
            rows = self.iter_audit()
            known = self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit_head'"
            ).fetchone()
            return rows, (self._audit_head_broken_at() if known else None)
        finally:
            self.conn.rollback()

    def append_audit(
        self,
        ts: str,
        actor: str,
        event: str,
        subject_table: str | None,
        subject_id: int | None,
        detail_json: str,
        prev_hash: str | None,
        this_hash: str,
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO audit_log(ts,actor,event,subject_table,subject_id,detail_json,"
            "prev_hash,this_hash) VALUES(?,?,?,?,?,?,?,?)",
            (ts, actor, event, subject_table, subject_id, detail_json, prev_hash, this_hash),
        )
        self.conn.commit()
        return cur.lastrowid

    def iter_audit(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM audit_log ORDER BY id").fetchall()

    def recent_audit(self, limit: int = 200) -> list[sqlite3.Row]:
        """Most recent audit events, newest first (Activity page)."""
        return self.conn.execute(
            "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()


def open_store(db_path: str | Path, init: bool = True) -> Store:
    s = Store(db_path)
    if init:
        s.init_schema()
    return s
