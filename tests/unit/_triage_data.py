"""Shared synthetic mailbox for the triage tests (no real senders)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from mailforge.db.store import open_store

# scrub-check: begin-allow  (synthetic sample senders)
MAILS = [
    # key, from, name, subject, body, days ago, attachments, seen
    ("receipt_coffee", "receipts@coffee.example", "Example Coffee", "Your receipt #1234",
     "Thanks for visiting.\nTotal: $12.50", 3, [], 0),
    ("order_jp", "order@shop.example.jp", "ショップ", "ご注文の確認",
     "ご注文ありがとうございます。コーヒー豆\n合計 1,980円", 10, ["領収書.pdf"], 0),
    ("vendor_noword", "billing@hosting.example", "Hosting Co", "Order confirmation H-77",
     "Your server plan is active.\nTotal charged: $30.00", 40, [], 1),
    ("invoice", "accounts@studio.example", "Studio", "Invoice INV-9",
     "Amount due: $300.00\nDue date: 2027-01-15", 1, ["INV-9.pdf"], 0),
    ("tax_form", "tax@payer.example", "Payer", "Your 2026 Form 1099-NEC",
     "Your tax form is ready to download", 20, [], 1),
    ("newsletter", "news@garden.example", "Garden News", "Weekly gardening tips",
     "Plant bulbs in clay soil before the frost.", 2, [], 0),
    ("friend", "sam.friend@gmail.com", "Sam", "Lunch on Friday?",
     "Hi! Want to grab lunch near the station?", 0, [], 0),
    ("spammy", "promo@deals.example", "Deals", "50% off receipt printers",
     "Shop now, limited time", 1, [], 0),
]
# scrub-check: end-allow


def build_store(path, mails=MAILS):
    store = open_store(path)
    acc = store.upsert_account("main", "imap", "imap.example", 993, "me@example.com", "main")
    now = datetime.now(timezone.utc)
    ids = {}
    for uid, (key, addr, name, subject, body, days, atts, seen) in enumerate(mails, 1):
        mid = store.insert_message(
            account_id=acc, folder="INBOX", uid=uid, message_id=f"<{key}@example.test>",
            thread_id=key, from_addr=addr, from_name=name, to_addrs="me@example.com",
            cc_addrs="", subject=subject,
            received_at=(now - timedelta(days=days, minutes=uid)).isoformat(),
            raw_html=None, sanitized_text=body, has_attachments=1 if atts else 0, link_count=0,
            screening_status="CONTENT",
            header_meta='{"list_unsubscribe": true}' if key in {"newsletter", "spammy"} else None,
        )
        for name_ in atts:
            store.add_attachment(mid, name_, "application/pdf", 10, None)
        if seen:
            store.conn.execute("UPDATE messages SET seen=1 WHERE id=?", (mid,))
        store.on_ingested(mid)
        ids[key] = mid
    store.conn.commit()
    return store, ids


def build_one_year(path):
    """:func:`build_store` with every mail on one day of 2026, for the tests of a tax year: counted
    back from today, the made-up mail falls into two years every January."""
    store, ids = build_store(path)
    store.conn.execute("UPDATE messages SET received_at='2026-06-15T12:00:00+00:00'")
    store.conn.commit()
    return store, ids, 2026
