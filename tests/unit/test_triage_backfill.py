"""The one-time backfill repairs text the old converter mangled, builds the
search index and previews, and tags stored mail."""

from __future__ import annotations

from pathlib import Path

from mailforge.db.store import open_store
from mailforge.mail.sanitize import legacy_sanitize_html
from mailforge.triage import search as S

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "mail_html"


def test_backfill_repairs_old_text_indexes_and_tags(tmp_path):
    store = open_store(tmp_path / "b.db")
    acc = store.upsert_account("main", "imap", "imap.example", 993, "me@example.com", "main")
    ids = {}
    for uid, name in enumerate(("layout_marketing.html", "receipt_items.html"), 1):
        html = (FIX / name).read_text(encoding="utf-8")
        old = legacy_sanitize_html(html)
        ids[name] = store.insert_message(
            account_id=acc, folder="INBOX", uid=uid, message_id=f"<{uid}@x.test>",
            thread_id=str(uid), from_addr="news@shop.example", from_name="Shop",  # scrub-check: allow
            to_addrs="", cc_addrs="", subject="Your receipt" if uid == 2 else "Grow your ads",
            received_at="2026-12-01T01:00:00+00:00", raw_html=html, sanitized_text=old,
            has_attachments=0, link_count=0, screening_status="CONTENT")
    # The rows predate triage: no index entry, no preview, no tags.
    store.conn.execute("DELETE FROM message_fts")
    store.conn.execute("UPDATE messages SET preview=NULL, tagged_version=NULL")
    store.conn.commit()
    old_text = store.get_message(ids["layout_marketing.html"])["sanitized_text"]
    assert "| ---" in old_text or "|---" in old_text or "| |" in old_text

    out = store.triage_backfill()
    assert out["reextracted"] >= 1 and out["indexed"] == 2 and out["tagged"] == 2
    row = store.get_message(ids["layout_marketing.html"])
    assert "| |" not in row["sanitized_text"] and "| ---" not in row["sanitized_text"]
    assert row["preview"] and "|" not in row["preview"]
    assert ids["receipt_items.html"] in S.search(store, "receipt").ids
    assert store.triage_meta("backfill_done")
    store.close()
