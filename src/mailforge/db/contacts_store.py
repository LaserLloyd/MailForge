"""The owner's address book. For the owner's pages and the address completion only."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from email.utils import parseaddr
from typing import Any

CONTACTS_DDL = """
CREATE TABLE IF NOT EXISTS contacts (
  id INTEGER PRIMARY KEY,
  email TEXT NOT NULL UNIQUE COLLATE NOCASE,
  name TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL);
"""


class ContactsStoreMixin:
    conn: sqlite3.Connection

    def _init_contacts_schema(self) -> None:
        self.conn.executescript(CONTACTS_DDL)
        self.conn.commit()

    def list_contacts(self, q: str = "") -> list[sqlite3.Row]:
        from .sent_copies_store import match_words

        words, values = match_words(q, ("email", "name", "note"))
        return self.conn.execute(
            f"SELECT * FROM contacts WHERE {words} ORDER BY COALESCE(NULLIF(name,''), email) COLLATE NOCASE",
            values).fetchall()

    def get_contact(self, email: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM contacts WHERE email=?", (str(email or "").strip(),)).fetchone()

    def save_contact(self, email: str, name: str = "", note: str = "", *, contact_id: int | None = None) -> None:
        """Add one, or change ``contact_id``. Raises ValueError with words for the page."""
        address = parseaddr(str(email or "").strip())[1]
        if address.count("@") != 1 or not all(address.split("@")) or " " in address:
            raise ValueError("That is not an email address.")
        values = (address, " ".join(str(name or "").split()), str(note or "").strip(),
                  datetime.now(timezone.utc).isoformat())
        # Asked for by row count, not by an error: undoing a refusal on this shared connection would
        # also undo what another thread has written and not committed yet, such as a send record.
        if contact_id is None:
            cur = self.conn.execute(
                "INSERT INTO contacts(email,name,note,updated_at) VALUES(?,?,?,?) ON CONFLICT DO NOTHING", values)
        else:
            cur = self.conn.execute("UPDATE OR IGNORE contacts SET email=?,name=?,note=?,updated_at=? WHERE id=?",
                                    (*values, int(contact_id)))
        self.conn.commit()
        if cur.rowcount == 0:
            raise ValueError(f"{address} is in your contacts already.")

    def delete_contact(self, contact_id: int) -> dict[str, Any] | None:
        """Remove one and return it, for Undo."""
        row = self.conn.execute("SELECT * FROM contacts WHERE id=?", (int(contact_id),)).fetchone()
        self.conn.execute("DELETE FROM contacts WHERE id=?", (int(contact_id),))
        self.conn.commit()
        return dict(row) if row is not None else None
