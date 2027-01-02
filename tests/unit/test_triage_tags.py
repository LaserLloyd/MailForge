"""Deterministic tagging: one sample mail per tag, English and Japanese, and look-alikes."""

from __future__ import annotations

import pytest

from mailforge.triage import tags as T

LIST = {"list_unsubscribe": True, "list_id": "news.shop.example"}

# (subject, body, from_addr, from_name, attachments, header_meta, expected confident tags, absent)
# scrub-check: begin-allow  (synthetic sample senders: the domain classes are what is tested)
CASES = [
    ("Your receipt from Example Coffee #1234", "Total: $12.50\nThanks!",
     "receipts@coffee.example", "Example Coffee", [], {}, {"receipt"}, {"payment"}),
    ("Order confirmation A-1042", "Order total $121.00", "orders@shop.example", "Shop", [], {},
     {"receipt"}, {"payment", "invoice"}),
    ("ご注文の確認", "ご注文ありがとうございます。\n合計 1,980円", "order@shop.example.jp", "ショップ",
     [], {}, {"receipt"}, set()),
    ("領収書の送付", "領収書をお送りします", "info@cafe.example.jp", "カフェ", ["領収書.pdf"], {},
     {"receipt"}, set()),
    ("You've been charged $20.00", "Your card was charged", "service@paypal.com", "PayPal", [], {},
     {"payment"}, {"receipt"}),
    ("Payment received - thank you", "We received your payment of $40.00",
     "billing@isp.example", "ISP", [], {}, {"payment"}, {"invoice"}),
    ("カードご利用のお知らせ", "ご利用金額 3,300円", "info@card.rakuten-card.co.jp", "楽天カード", [], {},
     {"payment"}, set()),
    ("振込完了のお知らせ", "お振込金額 50,000円", "info@bank.example.jp", "銀行", [], {},
     {"payment"}, set()),
    ("Your subscription renewed", "Charged $9.99 for another month", "billing@app.example", "App",
     [], {}, {"payment"}, {"receipt"}),
    ("Invoice INV-77 from Studio", "Amount due: $300.00\nDue date: January 15, 2027",
     "accounts@studio.example", "Studio", ["INV-77.pdf"], {}, {"invoice"}, {"receipt"}),
    ("請求書のお知らせ", "ご請求金額 12,000円\nお支払い期限 2027年1月31日", "billing@co.example.jp",
     "会社", [], {}, {"invoice"}, set()),
    ("Your 2026 Form 1099-NEC is ready", "Download your tax form", "tax@payer.example", "Payer",
     [], {}, {"tax"}, set()),
    ("確定申告のお知らせ", "e-Taxでの申告について", "info@nta.go.jp", "国税庁", [], {},
     {"tax", "compliance"}, set()),
    ("Annual report due for your LLC", "File with the Secretary of State",
     "corps@sos.wa.gov", "WA SOS", [], {}, {"compliance"}, set()),
    ("Your statement is ready", "View your monthly statement", "alerts@bank.example", "Bank",
     [], {}, {"statement"}, set()),
    ("Your trial ends in 3 days", "Upgrade to keep access", "hello@saas.example", "SaaS", [],
     LIST, {"subscription"}, set()),
    ("Booking confirmation: Tokyo hotel", "Check-in 3pm", "noreply@booking.example", "Booking",
     [], {}, {"travel"}, set()),
    ("Your package has shipped", "Tracking number 1Z", "ship@shop.example", "Shop", [], {},
     {"shipping"}, set()),
    ("発送のお知らせ", "お届け予定日", "info@shop.example.jp", "ショップ", [], {}, {"shipping"}, set()),
    ("Your verification code is 123456", "Use it to sign in", "noreply@site.example", "Site", [],
     {}, {"security"}, set()),
    ("Weekly gardening tips", "Plant bulbs now", "news@garden.example", "Garden", [], LIST,
     {"newsletter"}, set()),
    ("Lunch on Friday?", "Hi! Want to grab lunch?", "sam.friend@gmail.com", "Sam", [], {},
     set(), {"newsletter"}),
    # Look-alikes: marketing that uses the words.
    ("50% off receipt printers this week", "Shop now", "deals@printers.example", "Printers", [],
     LIST, {"newsletter"}, {"receipt"}),
    ("Save on your next payment - limited time", "Promo", "promo@card.example", "Card", [], LIST,
     {"newsletter"}, {"payment"}),
    ("Fwd: receipt", "fwd", "sam.friend@gmail.com", "Sam", [], {}, set(), {"payment"}),
]
# scrub-check: end-allow


@pytest.mark.parametrize("subject,body,addr,name,atts,meta,want,absent", CASES)
def test_rules_table(subject, body, addr, name, atts, meta, want, absent):
    r = T.tag_message(subject=subject, text=body, from_addr=addr, from_name=name,
                      attachments=atts, header_meta=meta)
    assert want <= r.confident(), (subject, {k: (h.confidence, h.reason) for k, h in r.hits.items()})
    assert not (absent & r.confident()), (subject, r.hits)
    for hit in r.hits.values():
        assert hit.reason


def test_receipt_and_payment_are_exclusive():
    for subject, body, addr, name, atts, meta, _w, _a in CASES:
        r = T.tag_message(subject=subject, text=body, from_addr=addr, from_name=name,
                          attachments=atts, header_meta=meta)
        assert not {"receipt", "payment"} <= set(r.hits), subject


def test_personal_needs_allowlist_or_freemail():
    r = T.tag_message(subject="Question about the order", text="Hi", from_addr="sam@company.example",
                      allowlisted=True)
    assert "personal" in r.confident() or "receipt" in r.hits
    r2 = T.tag_message(subject="Catch up", text="Hi", from_addr="sam@company.example")
    assert "personal" not in r2.hits


def test_spam_status_tags_likely_spam():
    r = T.tag_message(subject="You won", text="x", from_addr="a@b.example", screening_status="SPAM")
    assert "spam" in r.confident()
    r2 = T.tag_message(subject="Hi", text="x", from_addr="a@b.example",
                       screening_status="POTENTIAL_SPAM")
    assert r2.hits["spam"].confidence < T.CONFIDENT


def test_facts_amount_currency_due_vendor():
    r = T.tag_message(subject="Invoice 5", text="Item  $10.00\nTotal due: $1,234.50\nDue date: 2027-02-01",
                      from_addr="billing@acme-tools.example", from_name="Acme Tools Billing")
    assert (r.amount, r.amount_value, r.currency) == ("1,234.50", 1234.5, "USD")
    assert r.due_date == "2027-02-01"
    assert r.vendor == "Acme Tools"
    j = T.tag_message(subject="ご請求", text="ご請求金額 ￥12,000\nお支払い期限：2027年1月31日",
                      from_addr="x@denki.co.jp", from_name="")  # scrub-check: allow (sample)
    assert (j.amount_value, j.currency, j.due_date) == (12000.0, "JPY", "2027-01-31")
    assert j.vendor == "Denki"


def test_ambiguous_amount_is_left_blank():
    r = T.tag_message(subject="Your receipt", text="Item A $5.00\nItem B $7.00",
                      from_addr="r@shop.example")
    assert r.amount == "" and r.amount_value is None


def test_uncertain_body_only_hit():
    r = T.tag_message(subject="Hello", text="Here is the receipt for last week",
                      from_addr="x@vendor.example")
    assert "receipt" in r.hits and "receipt" not in r.confident() and r.uncertain()


def test_search_aliases():
    assert T.tag_key("receipts") == "receipt" and T.tag_key("領収書") == "receipt"
    assert T.tag_key("taxes") == "tax" and T.tag_key("banana") is None
    assert len(T.MAIN_TAGS) == 6


def test_marketing_about_payments_is_not_a_payment():
    # A wallet's newsletter about its features names "recurring payments" but moves none.
    r = T.tag_message(subject="All your recurring payments, found in one place",
                      text="Sign up today to see every subscription.",
                      from_addr="news@wallet.example", from_name="Wallet", header_meta=LIST)  # scrub-check: allow
    assert r.hits.get("payment") is None or r.hits["payment"].confidence < T.CONFIDENT
    # A real recurring charge still is one.
    real = T.tag_message(subject="Your recurring payment of $9.99 was processed",
                         text="Charged $9.99", from_addr="billing@app.example")  # scrub-check: allow
    assert real.hits["payment"].confidence >= T.CONFIDENT


@pytest.mark.parametrize(("body", "value"), [
    ("Subtotal: $100.00\nTax: $15.00\nTotal: $115.00", 115.0),
    ("Sub-total $100.00\nAmount due $115.00", 115.0),
    ("Subtotal $120.00 Discount $20.00 Total $100.00", 100.0),
    ("Subtotal amount: $100.00 Total paid: $115.00", 115.0),
    ("Subtotal see below. Total $115.00", 115.0),
    ("小計 1,000円\n消費税 100円\n合計 1,100円", 1100.0),
    ("Subtotal: $100.00", 100.0),
])
def test_the_subtotal_is_not_the_total(body, value):
    assert T.find_amount(body)[1] == value
