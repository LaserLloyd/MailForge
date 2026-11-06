"""Subject rules (receipts, payments, site logins) and the one-hop reply thread.

Synthetic senders only (example.test domains).
"""

from __future__ import annotations

import pytest

from mailforge.config import (
    LOGINS_RULE,
    PAYMENTS_RULE,
    RECEIPTS_RULE,
    CategoryRule,
    Settings,
    default_category_rules,
)
from mailforge.db.store import open_store, register_sites
from mailforge.security.inbound_screening import assess_inbound, match_subject_rule

RULES = default_category_rules()
SHOP = "billing@shop.example.test"
AUTH = {"dkim": "pass", "dkim_pass_domains": ["shop.example.test"], "dmarc": "pass", "spf": "pass"}


@pytest.fixture(autouse=True)
def _registry():
    register_sites(["main"])
    yield
    register_sites(["main"])


def screen(subject, *, frm=SHOP, headers=AUTH, mode="content_only", text="", **kw):
    return assess_inbound(
        mode=mode, from_addr=frm, from_name="Shop", subject=subject, text=text,
        own_domains=("mine.test",), headers=headers, category_rules=RULES,
        site_id="main", **kw,
    )


@pytest.mark.parametrize("mode", ["content_only", "standard"])
@pytest.mark.parametrize("subject, category", [
    ("Your receipt from Example Shop [#1234-5678]", "RECEIPTS"),
    ("Your order has shipped", "RECEIPTS"),
    ("Invoice 2026-11", "RECEIPTS"),
    ("Payment received", "PAYMENTS"),
    ("Your subscription renews soon", "PAYMENTS"),
    ("Use 375054 to sign in", "LOGINS"),
    ("New sign-in to your account", "LOGINS"),
    ("Verify your email address", "LOGINS"),
])
def test_authenticated_mail_is_filed_by_subject(mode, subject, category):
    r = screen(subject, mode=mode)
    assert r.status == "FILED" and r.category == category


@pytest.mark.parametrize("subject", [
    "Re: your order", "Fwd: Payment received", "回复：your invoice",
    "Quick question about your site", "Welcome aboard",
])
def test_replies_and_ordinary_mail_are_not_filed(subject):
    assert screen(subject).status != "FILED"


@pytest.mark.parametrize("headers", [
    {},  # no authentication facts at all
    {"dmarc": "fail", "dkim": "fail", "spf": "fail"},
    {"dkim": "pass", "dkim_pass_domains": ["other.test"], "spf": "softfail"},
    # SPF pass only for a bulk sender's bounce domain is not the sender's own domain.
    {"dkim": "none", "dmarc": "none", "spf": "pass", "return_path_domain": "bulk.test"},
])
def test_unauthenticated_sender_is_not_filed(headers):
    assert screen("Use 123456 to sign in", headers=headers).status != "FILED"


def test_aligned_spf_counts_as_authenticated():
    h = {"dkim": "none", "dmarc": "none", "spf": "pass", "return_path_domain": "mail.example.test"}
    assert screen("Payment received", headers=h).category == "PAYMENTS"


def test_phishing_is_never_filed():
    r = assess_inbound(
        mode="content_only", from_addr="security@paypa1-alerts.test", from_name="PayPal",
        subject="Verify your account", text="", own_domains=("mine.test",),
        headers={"dmarc": "pass", "dkim": "pass", "dkim_pass_domains": ["paypa1-alerts.test"]},
        category_rules=RULES, site_id="main",
    )
    assert r.status != "FILED"


def test_learned_labels_win_over_subject_rules():
    for label in ("SPAM", "CONTENT"):
        ex = [{"sender_addr": SHOP, "subject_signature": "", "label": label}]
        assert screen("Payment received", learned_examples=ex).status != "FILED"


def test_spammy_mail_is_not_filed():
    text = ("Act now! Limited time offer, buy cheap pills, crypto investment, "
            "guaranteed returns, click here, unsubscribe. " * 5)
    assert screen("Your order confirmation", text=text).status != "FILED"


def test_rule_order_receipts_before_payments():
    assert match_subject_rule(RULES, site_id="main", from_addr=SHOP,
                              subject="Payment receipt", headers=AUTH) .name == "receipts"


def test_sender_rule_matching_ignores_subject_rules():
    # The GitHub-style sender rule path must not pick up a subject rule.
    from mailforge.security.inbound_screening import match_category_rule
    assert match_category_rule(RULES, site_id="main", from_addr=SHOP,
                               subject="Payment received", headers=AUTH) is None


def test_any_sender_rule_needs_a_subject_regex():
    with pytest.raises(ValueError):
        CategoryRule(name="x", label="X", category="X", match_any_sender=True)


def test_defaults_ship_the_three_rules():
    names = [r.name for r in Settings(imap_accounts=[]).category_rules]
    assert names == ["github", "receipts", "payments", "logins"]
    for rule in (RECEIPTS_RULE, PAYMENTS_RULE, LOGINS_RULE):
        assert rule.match_any_sender and rule.subject_regex


# --- reply threads: one hop through the correspondent's own message ----------

def _sent(store, msg_id, to):
    store.conn.execute(
        "INSERT INTO sent_messages(site_id,origin,from_addr,to_addrs,subject,body,outcome,"
        "smtp_message_id,created_at) VALUES('main','manual','me@mine.test',?,'s','b',"
        "'SENT',?,'2026-11-01T00:00:00+00:00')", (to, msg_id))


def _inbound(store, uid, msg_id, thread_id, frm):
    acct = store.upsert_account("sales", "imap", "imap.example", 993, "me@mine.test", "main")
    return store.insert_message(
        account_id=acct, folder="INBOX", uid=uid, message_id=msg_id, thread_id=thread_id,
        from_addr=frm, from_name="V", to_addrs="me@mine.test", cc_addrs="", subject="s",
        received_at="2026-11-02T00:00:00+00:00", raw_html=b"", sanitized_text="t",
        has_attachments=0, link_count=0, quarantined=0, screening_status="CONTENT",
    )


def test_reply_threaded_off_their_own_earlier_reply_is_ours(tmp_path):
    vendor = "support@vendor.example.test"
    with open_store(tmp_path / "a.db") as store:
        _sent(store, "<ours@mine.test>", vendor)
        _inbound(store, 1, "<first@vendor>", "<ours@mine.test>", vendor)
        # Their second mail threads off their first (no reference to ours).
        assert store.thread_started_by_us("<first@vendor>", vendor) is True
        # A different sender cannot borrow the vendor's thread.
        assert store.thread_started_by_us("<first@vendor>", "x@evil.test") is False
        # A message not in a thread we started does not count.
        _inbound(store, 2, "<cold@vendor>", "<cold@vendor>", vendor)
        assert store.thread_started_by_us("<cold@vendor>", vendor) is False
