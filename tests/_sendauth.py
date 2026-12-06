"""Rows of the retired agent send-token path, for tests of the read-only views.

MailForge no longer creates or consumes send authorizations (sending is
human-only); the table stays so the Sent and Outbox views can show history.
These helpers write such rows directly, as an older version did.
"""

from __future__ import annotations

from datetime import datetime, timezone


def stage_authorization(store, draft_id, token_hash, body_sha256, recipient, from_addr, author,
                        ttl_seconds=900):
    now = datetime.now(timezone.utc)
    expires = datetime.fromtimestamp(now.timestamp() + max(60, int(ttl_seconds)), tz=timezone.utc)
    cur = store.conn.execute(
        "INSERT INTO send_authorizations(draft_id,token_hash,body_sha256,recipient,from_addr,"
        "author,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?)",
        (int(draft_id), token_hash, body_sha256, recipient, from_addr, str(author)[:80],
         now.isoformat(), expires.isoformat()),
    )
    store.conn.commit()
    return int(cur.lastrowid or 0)


def consume_authorization(store, draft_id, token_hash, body_sha256):
    """True when a live, unused authorization matched (what the old consume did)."""
    now = datetime.now(timezone.utc).isoformat()
    cur = store.conn.execute(
        "UPDATE send_authorizations SET used_at=? WHERE draft_id=? AND token_hash=? AND "
        "body_sha256=? AND used_at IS NULL AND expires_at > ?",
        (now, int(draft_id), token_hash, body_sha256, now),
    )
    store.conn.commit()
    return cur.rowcount == 1 or None


def used_authorizations_last_hour(store):
    return int(store.conn.execute(
        "SELECT COUNT(*) FROM send_authorizations WHERE used_at IS NOT NULL AND "
        "datetime(used_at)>=datetime('now','-1 hour')").fetchone()[0])
