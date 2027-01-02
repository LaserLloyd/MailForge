"""Automatic tags: a fixed, documented vocabulary and the deterministic rules.

Every message gets zero or more tags from :data:`TAGS`, each with a confidence
(0..1) and the reason (which rule matched). The rules run on arrival and in a
one-time backfill and never call a model; :mod:`.model_tagger` only looks at
mail the rules leave uncertain, and only when the person turned it on.

Receipt and Payment are exclusive (a mail lands in at most one):

* **Receipt** = proof of a one-off purchase, sent by the SELLER: order and
  purchase confirmations, receipts, paid invoices.
* **Payment** = money moving on YOUR accounts: card and bank payment notices,
  transfers, payroll, payouts, refunds, direct debits, RECURRING subscription
  charges, tax payments, donations.

When both match, a financial sender (bank, card issuer, payment processor,
payroll) or a transfer/charge/recurring wording makes it a Payment; otherwise
it is a Receipt. **To pay** (invoices and bills: money still owed) is never
either: a paid invoice is a Receipt.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterable

#: Confidence at or above which a rule hit counts as "rule-level confident":
#: shown without a question mark, used by automatic filing and the Trash restore.
CONFIDENT = 0.8
#: Hits below this are not stored at all.
FLOOR = 0.45
#: Bumped when the rules change; the backfill re-tags rows tagged by an older version.
RULES_VERSION = 3


@dataclass(frozen=True)
class Tag:
    key: str
    label: str
    main: bool
    icon: str
    description: str


TAGS: dict[str, Tag] = {
    t.key: t
    for t in (
        Tag("receipt", "Receipt", True, "receipt_long",
            "Proof of a one-off purchase from a seller: order confirmations, receipts, "
            "paid invoices. 領収書, ご注文確認."),
        Tag("payment", "Payment", True, "payments",
            "Money moving on your accounts: card and bank payment notices, transfers, "
            "payroll, payouts, refunds, recurring subscription charges, tax payments, "
            "donations. お支払い, 振込, 引落."),
        Tag("invoice", "To pay", True, "request_quote",
            "Invoices and bills: money still owed, with the due date when the mail "
            "states one. 請求書, お支払い期限."),
        Tag("tax", "Tax", True, "account_balance",
            "Tax authority mail, tax forms, year-end statements, donation receipts: "
            "anything an accountant would ask for. 確定申告, 源泉徴収, 年末調整."),
        Tag("compliance", "Compliance", True, "gavel",
            "Government mail, registrations, licences, filings, contracts, terms "
            "changes that need action, breach notices. 届出, 登記, 契約."),
        Tag("personal", "People", True, "person",
            "A person wrote to you, not a company system."),
        Tag("statement", "Statement", False, "description",
            "Bank, card, brokerage and pay statements. 明細."),
        Tag("subscription", "Renewal", False, "autorenew",
            "Renewals, price changes, trials ending (the notice, not the charge)."),
        Tag("travel", "Travel", False, "flight",
            "Bookings, tickets, itineraries. 予約, 搭乗."),
        Tag("shipping", "Shipping", False, "local_shipping",
            "Shipped, out for delivery, delivered. 発送, お届け."),
        Tag("security", "Account security", False, "lock",
            "Sign-in, password, verification codes, new devices. ログイン, 認証コード."),
        Tag("newsletter", "Newsletter / promo", False, "campaign",
            "Mailing lists, newsletters and promotions."),
        Tag("spam", "Likely spam", False, "report",
            "Screened as spam or potential spam, or marked spam by you."),
    )
}
MAIN_TAGS: tuple[str, ...] = tuple(k for k, t in TAGS.items() if t.main)
MONEY_TAGS = frozenset({"receipt", "payment", "invoice", "tax", "statement"})
#: Subject tags a hand-written mail may well carry ("your booking on Friday?").
_TOPIC_TAGS = frozenset({"travel"})
#: Tags that file into a mailbox folder (see mail/folders.py).
FOLDER_TAGS = {"receipt": "receipts", "payment": "payments"}

#: Words a person may type in search that mean "mail with this tag".
TAG_ALIASES: dict[str, str] = {
    **{k: k for k in TAGS},
    "receipts": "receipt", "領収書": "receipt", "レシート": "receipt", "order": "receipt",
    "orders": "receipt", "payments": "payment", "支払": "payment", "支払い": "payment",
    "お支払い": "payment", "振込": "payment", "invoice": "invoice", "invoices": "invoice",
    "bill": "invoice", "bills": "invoice", "請求書": "invoice", "topay": "invoice",
    "to-pay": "invoice", "taxes": "tax", "税": "tax", "税金": "tax", "legal": "compliance",
    "people": "personal", "person": "personal", "statements": "statement", "明細": "statement",
    "renewal": "subscription", "renewals": "subscription", "shipping": "shipping",
    "delivery": "shipping", "security": "security", "newsletters": "newsletter",
    "promo": "newsletter", "promotion": "newsletter", "junk": "spam",
}


def tag_key(word: str) -> str | None:
    """The tag a search word or chip value names, or None."""
    w = str(word or "").strip().lower()
    return TAG_ALIASES.get(w)


def label(key: str) -> str:
    t = TAGS.get(key)
    return t.label if t else key.replace("_", " ").title()


# --------------------------------------------------------------------------- #
# Rules
# --------------------------------------------------------------------------- #
_FWD = r"^(?!\s*(?:re|fw|fwd|aw|wg|回复|答复|転送|返信)\s*[:：])"


def _rx(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.I)


SUBJECT_RULES: dict[str, list[tuple[re.Pattern[str], float, str]]] = {
    "receipt": [
        (_rx(r"\b(?:e-?)?receipt\b"), 0.9, "subject says receipt"),
        (_rx(r"\b(?:order|purchase)\s+(?:confirm(?:ed|ation)|receipt|received|complete[d]?)"),
         0.9, "order confirmation"),
        (_rx(r"\byour\s+(?:\w+\s+)?order\b|\border\s*(?:#|no\.?|number)\s*\w"), 0.85, "order notice"),
        (_rx(r"thanks?\s+(?:you\s+)?for\s+(?:your\s+)?(?:order|purchase|payment)"), 0.85,
         "thank-you for order"),
        (_rx(r"\binvoice\b.*\b(?:paid|payment\s+received)\b|\bpaid\s+invoice\b"), 0.9, "paid invoice"),
        (_rx(r"領収書|領収証|レシート|ご注文(?:の)?確認|注文確認|ご注文(?:いただき)?ありがとう|"
             r"ご購入(?:ありがとう|確認|完了)|購入完了|お買い上げ|ご注文内容"), 0.9, "注文/領収書"),
    ],
    "payment": [
        (_rx(r"\bpayments?\s+(?:received|sent|confirm(?:ed|ation)|successful|processed|"
             r"complete[d]?|scheduled|made)\b"), 0.9, "payment notice"),
        (_rx(r"you(?:'ve|\s+have)?\s+(?:been\s+)?(?:paid|charged)|\bpayout\b|\brefund(?:ed)?\b|"
             r"you(?:r)?\s+(?:card\s+)?(?:were|was|has\s+been|have\s+been)\s+charged|"
             r"\bcharge(?:d)?\s+(?:of|for)\b|direct\s+debit|bank\s+transfer|\bwire\s+transfer|"
             r"\bdeposit(?:ed)?\b|\bpay\s*(?:slip|stub)\b|\bpayslip\b|\bpayroll\b|\bsalary\b|"
             r"\bautopay\b|\bmoney\s+(?:sent|received)\b|you\s+sent\b|sent\s+you\b"),
         0.9, "money moved"),
        (_rx(r"subscription\s+(?:renewed|payment|charge|receipt)|renewal\s+(?:receipt|"
             r"payment|charge)|recurring\s+(?:payment|charge)"), 0.9, "subscription charge"),
        (_rx(r"お支払い(?:が)?(?:完了|確認|のお知らせ|受付)|ご入金|入金(?:の)?(?:お知らせ|確認|完了)|"
             r"振込(?:み)?(?:の)?(?:お知らせ|完了|受付)|振り込み|送金|引(?:き)?落(?:と)?し|"
             r"(?:カード|クレジット).*ご利用(?:の)?(?:お知らせ|確認)|ご利用(?:の)?お知らせ|"
             r"給与|給料|賞与|返金"), 0.9, "お支払い/振込"),
    ],
    "invoice": [
        (_rx(r"\binvoice\b|\bbill\s+(?:is\s+)?(?:ready|available|due)|\byour\s+bill\b|"
             r"\bamount\s+due\b|\bpayment\s+(?:due|reminder|overdue|request(?:ed)?)\b|"
             r"\bpast\s+due\b|\boverdue\b|\bdue\s+(?:date|on|soon)\b"), 0.85, "invoice or bill"),
        (_rx(r"請求書|ご請求|請求(?:の)?(?:お知らせ|確定)|お支払い期限|支払期限|払込票|"
             r"お支払いのお願い|督促"), 0.9, "請求"),
    ],
    "tax": [
        (_rx(r"\btax(?:es)?\b|\bvat\b|\bgst\b|\b1099(?:-\w+)?\b|\bw-?2\b|\bw-?9\b|\b1040\b|"
             r"\birs\b|\bhmrc\b|year[- ]end\s+(?:tax\s+)?statement|annual\s+(?:tax\s+)?statement|"
             r"donation\s+receipt|charitable\s+(?:contribution|donation)|tax[- ]deductible"),
         0.9, "tax wording"),
        (_rx(r"税|確定申告|源泉徴収|年末調整|e-?tax|ふるさと納税|寄附金受領|寄付金受領|"
             r"マイナンバー|インボイス制度|適格請求書"), 0.9, "税/申告"),
    ],
    "compliance": [
        (_rx(r"\b(?:annual|biennial)\s+report\b|\bsecretary\s+of\s+state\b|\bregistration\b|"
             r"\blicen[cs]e\s+(?:renewal|expir)|\bfiling\b|\bcompliance\b|\blegal\s+notice\b|"
             r"\bnotice\s+of\b|\bsubpoena\b|\bcontract\b|\bagreement\b|\bsignature\s+requested\b|"
             r"please\s+(?:docu)?sign|\bterms\s+(?:of\s+(?:service|use)\s+)?(?:update|change)|"
             r"updates?\s+to\s+(?:our\s+)?(?:terms|privacy\s+policy)|\bdata\s+breach\b|"
             r"security\s+incident|\bgdpr\b|\bcourt\b|\bjury\b|\bpenalty\b|\bfine\b"),
         0.85, "legal or filing wording"),
        (_rx(r"届出|登記|契約|規約(?:の)?(?:変更|改定)|個人情報|不正アクセス|漏えい|漏洩|"
             r"行政|法人|免許|許可証|更新手続|申請|通知書"), 0.85, "届出/契約"),
    ],
    "statement": [
        (_rx(r"\b(?:e-?)?statement\b|\baccount\s+summary\b|\bpay\s*stub\b|\bearnings\s+statement\b"),
         0.85, "statement"),
        (_rx(r"明細|取引報告書|残高のお知らせ|運用報告"), 0.85, "明細"),
    ],
    "subscription": [
        (_rx(r"\b(?:auto-?)?renew(?:al|s|ing)?\b|\btrial\s+(?:end|ending|expir)|"
             r"\bprice\s+(?:change|increase|update)|\bplan\s+(?:change|update)|"
             r"\bsubscription\b|\bmembership\s+(?:expir|renew)"), 0.8, "renewal or subscription"),
        (_rx(r"(?:自動)?更新(?:の)?(?:お知らせ|ご案内|手続)|無料(?:体験|期間)|料金改定|価格改定|会員"),
         0.8, "更新"),
    ],
    "travel": [
        (_rx(r"\bbooking\b|\breservation\b|\bitinerary\b|\be-?ticket\b|\bboarding\s+pass\b|"
             r"\bflight\b|\bcheck-?in\b|\bhotel\b|\btrip\s+to\b"), 0.85, "booking"),
        (_rx(r"予約(?:確認|完了|内容)?|搭乗|航空券|旅程|宿泊|チェックイン|乗車券"), 0.85, "予約"),
    ],
    "shipping": [
        (_rx(r"\bshipped\b|\bhas\s+shipped\b|\bout\s+for\s+delivery\b|\bdelivered\b|"
             r"\bshipment\b|\btracking\s+(?:number|info)\b|\bon\s+its\s+way\b|\bdispatched\b"),
         0.85, "shipping"),
        (_rx(r"発送|出荷|配達|お届け|配送"), 0.85, "発送"),
    ],
    "security": [
        (_rx(r"\bsign(?:ed)?[ -]?in\b|\blog(?:ged)?[ -]?in\b|verification\s+code|"
             r"verify\s+your\s+(?:email|e-mail|account|device|identity)|one[- ]time\s+(?:code|pass)|"
             r"security\s+(?:code|alert)|\b2fa\b|two[- ]factor|password|new\s+device|"
             r"\bpasscode\b"), 0.85, "account security"),
        (_rx(r"ログイン|認証コード|確認コード|パスワード|本人確認|ワンタイム|二段階"), 0.85, "認証"),
    ],
}

#: Body-only hits are weaker: they make a tag uncertain (a model candidate).
BODY_RULES: dict[str, list[tuple[re.Pattern[str], float, str]]] = {
    "receipt": [(_rx(r"\breceipt\b|order\s+(?:number|#)|領収書|ご注文番号|注文番号"), 0.55,
                 "body mentions receipt/order")],
    "payment": [(_rx(r"\byou\s+(?:were|have\s+been)\s+charged|\bpayment\s+(?:received|of)\b|"
                     r"お支払い(?:金額|方法)|振込|引落"), 0.55, "body mentions payment")],
    "invoice": [(_rx(r"\bamount\s+due\b|\bdue\s+date\b|\bplease\s+pay\b|お支払い期限|ご請求金額"),
                 0.6, "body mentions amount due")],
    "tax": [(_rx(r"\btax\s+(?:return|form|year|statement|document)|確定申告|源泉徴収"), 0.6,
             "body mentions tax")],
}

#: Attachment file names that corroborate a money tag.
ATTACHMENT_RULES: list[tuple[re.Pattern[str], str]] = [
    (_rx(r"receipt|領収|レシート"), "receipt"),
    (_rx(r"invoice|請求|bill"), "invoice"),
    (_rx(r"statement|明細"), "statement"),
    (_rx(r"\btax\b|1099|w-?2|源泉|確定申告|納税"), "tax"),
]

_PROMO = _rx(
    r"\d\s*%\s*off|\bsale\b|\bdeal(?:s)?\b|\bsave\s+(?:up\s+to|\$|\d)|\bcoupon\b|"
    r"\bdiscount\b|\bpromo(?:tion)?\b|\blimited\s+time\b|\bfree\s+shipping\b|\bshop\s+now\b|"
    r"\bwin\b|\bgiveaway\b|\bnew\s+arrivals\b|セール|クーポン|割引|キャンペーン|ポイント\d+倍|プレゼント"
)
#: Marketing about money features ("All your recurring payments in one
#: place", "Track your receipts"): talks about payments, moves none.
_MONEY_PITCH = _rx(
    r"\b(?:all|manage|track|organi[sz]e|keep\s+track\s+of|simplify)\s+(?:all\s+)?"
    r"(?:of\s+)?your\s+(?:\w+\s+){0,2}(?:payments?|receipts?|bills?|invoices?|subscriptions?)\b|"
    r"\bin\s+one\s+place\b"
)
_NOREPLY = _rx(
    r"^(?:no-?reply|do-?not-?reply|donotreply|notifications?|notify|info|news|newsletter|"
    r"marketing|hello|support|service|billing|receipts?|orders?|accounts?|team|mailer|"
    r"updates?|alerts?|bounce|postmaster|admin|system|automated?|contact)\b"
)
#: A mail written by hand to you: it opens with a greeting or closes with a sign-off.
_GREETS = re.compile(
    r"^\s*(?:hi|hello|hey|dear|good\s+(?:morning|afternoon|evening))\b[^\n]{0,40}(?:[,!.:]|$)|"
    r"^\s*(?:thanks|thank\s+you|many\s+thanks|regards|(?:best|kind|warm)\s+(?:regards|wishes)|best|cheers|"
    r"sincerely|yours)\b[^\n]{0,24}$|様\s*$|お世話になっ|よろしくお願い",
    re.I | re.M,
)
#: ... but not a mail merge or cold outreach dressed up as one.
_FORM_LETTER = _rx(
    r"dear\s+(?:customer|user|sir|madam|member|subscriber|client|valued|website|site|account|friend)|"
    r"hi\s+(?:there|friend)\b|unsubscribe|opt[- ]?out|view\s+(?:this\s+)?(?:email\s+)?in\s+(?:your\s+)?browser|"
    r"do\s+not\s+reply|automated\s+(?:message|email|notification)|privacy\s+policy|all\s+rights\s+reserved|"
    r"配信停止|自動(?:送信|配信)|送信専用"
)
_FREEMAIL = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.jp", "outlook.com", "hotmail.com",
    "live.com", "icloud.com", "me.com", "mac.com", "aol.com", "proton.me", "protonmail.com",
    "gmx.com", "gmx.de", "mail.com", "docomo.ne.jp", "ezweb.ne.jp", "au.com",
    "softbank.ne.jp", "i.softbank.jp", "nifty.com", "ybb.ne.jp", "fastmail.com",
})
#: Banks, card issuers, payment processors and payroll services (domain contains).
_FINANCIAL = _rx(
    r"paypal|stripe|wise\.com|transferwise|square(?:up)?\.|revolut|venmo|cash\.app|payoneer|"
    r"chase|bankofamerica|wellsfargo|citi(?:bank)?\.|capitalone|americanexpress|aexp|amex|"
    r"discover\.com|usbank|schwab|fidelity|vanguard|gusto|adp\.com|paychex|"
    r"mufg|smbc|mizuho|rakuten-?(?:card|bank)|paypay|jcb|saisoncard|aeon|jp-?bank|"
    r"sonybank|resona|sbi|epos|orico|nicos|view-?card|mercari|merpay|bank"
)
_GOV = _rx(r"(?:^|\.)(?:gov|mil|go\.jp|lg\.jp|gov\.uk|gc\.ca|gov\.au|europa\.eu)$|\.gov\.")
_TAX_AUTH = _rx(r"irs\.gov|nta\.go\.jp|e-tax|eltax|hmrc|cra-arc|ato\.gov|tax")
_TRANSFER_WORDS = _rx(
    r"transfer|charged|charge|payout|payroll|salary|deposit|debit|refund|recurring|"
    r"subscription|renew|振込|送金|引落|引き落とし|給与|入金|返金|ご利用"
)

# --------------------------------------------------------------------------- #
# Facts: amount, currency, due date, vendor
# --------------------------------------------------------------------------- #
_CUR_SYMBOL = {"$": "USD", "us$": "USD", "usd": "USD", "¥": "JPY", "￥": "JPY", "jpy": "JPY",
               "円": "JPY", "€": "EUR", "eur": "EUR", "£": "GBP", "gbp": "GBP", "a$": "AUD",
               "aud": "AUD", "c$": "CAD", "cad": "CAD"}
_AMOUNT = re.compile(
    r"(?P<pre>US\$|A\$|C\$|USD|JPY|EUR|GBP|AUD|CAD|[$¥￥€£])\s?(?P<n1>\d{1,3}(?:,\d{3})+|\d+)"
    r"(?P<d1>\.\d{1,2})?(?!\d)"
    r"|(?<!\d)(?P<n2>\d{1,3}(?:,\d{3})+|\d+)(?P<d2>\.\d{1,2})?\s?(?P<post>円|JPY|USD|EUR|GBP|AUD|CAD)",
    re.I,
)
_SUBTOTAL = re.compile(r"(?i)sub-?\s?total|小計")
_FINAL_WORDS = _rx(r"total|due|paid|charged|合計|総額")
_TOTAL_WORDS = _rx(
    r"total|amount|grand\s+total|charged|paid|payment|balance|due|合計|総額|金額|ご請求|お支払い|"
    r"お支払金額|ご利用金額|請求金額|税込"
)
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_DUE_LINE = _rx(r"due|期限|支払日|お支払い日|引落日|振替日|pay\s+by")
_DATE_PATTERNS = [
    (re.compile(r"(\d{4})[-/年.](\d{1,2})[-/月.](\d{1,2})日?"), "ymd"),
    (re.compile(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})\b"), "mdy_name"),
    (re.compile(r"\b(\d{1,2})\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})\b"), "dmy_name"),
    (re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b"), "mdy"),
]


def parse_amount(match: re.Match[str]) -> tuple[str, float, str] | None:
    pre = (match.group("pre") or "").lower()
    post = (match.group("post") or "").lower()
    number = match.group("n1") or match.group("n2") or ""
    dec = match.group("d1") or match.group("d2") or ""
    cur = _CUR_SYMBOL.get(pre) or _CUR_SYMBOL.get(post)
    if not cur or not number:
        return None
    try:
        value = float(number.replace(",", "") + dec)
    except ValueError:
        return None
    if value <= 0 or value > 100_000_000:
        return None
    shown = (f"{value:,.0f}" if cur == "JPY" else f"{value:,.2f}")
    return shown, value, cur


def _without_subtotal(line: str) -> str:
    """The line without "Subtotal" and the amount after it: before tax and shipping it is not the total."""
    m = _SUBTOTAL.search(line)
    if not m:
        return line
    amount = _AMOUNT.search(line, m.end())
    if amount and _FINAL_WORDS.search(line, m.end(), amount.start()):
        amount = None  # that one is the total's
    return line[:m.start()] + line[amount.end() if amount else m.end():]


def find_amount(text: str) -> tuple[str, float, str] | None:
    """The mail's total: an amount on a line with a total/paid/due word, else the
    only distinct amount in the mail. Returns None when it is not clear."""
    lines = [ln for ln in (text or "").split("\n") if ln.strip()][:400]
    for line in map(_without_subtotal, lines):
        if _TOTAL_WORDS.search(line):
            found = [parse_amount(m) for m in _AMOUNT.finditer(line)]
            found = [f for f in found if f]
            if found:
                return max(found, key=lambda f: f[1]) if "total" in line.lower() or "合計" in line \
                    else found[-1]
    distinct = {parse_amount(m) for line in lines for m in _AMOUNT.finditer(line)}
    distinct.discard(None)
    if len(distinct) == 1:
        return distinct.pop()
    return None


def _mk_date(y: int, m: int, d: int) -> str | None:
    try:
        return date(y, m, d).isoformat()
    except ValueError:
        return None


def find_due_date(text: str) -> str | None:
    for line in (text or "").split("\n")[:400]:
        if not _DUE_LINE.search(line):
            continue
        for pattern, kind in _DATE_PATTERNS:
            m = pattern.search(line)
            if not m:
                continue
            if kind == "ymd":
                out = _mk_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            elif kind == "mdy_name":
                mon = _MONTHS.get(m.group(1)[:3].lower())
                out = _mk_date(int(m.group(3)), mon, int(m.group(2))) if mon else None
            elif kind == "dmy_name":
                mon = _MONTHS.get(m.group(2)[:3].lower())
                out = _mk_date(int(m.group(3)), mon, int(m.group(1))) if mon else None
            else:
                out = _mk_date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
            if out:
                return out
    return None


_VENDOR_NOISE = _rx(r"\b(?:no-?reply|do\s*not\s*reply|team|support|billing|notifications?|"
                    r"orders?|receipts?|accounts?|via|mailer|customer\s+service|from)\b")


def sender_domain(addr: str) -> str:
    return str(addr or "").rsplit("@", 1)[-1].strip().strip(">").lower()


_EXTRACT: list[Any] = []


def _extractor() -> Any:
    if not _EXTRACT:
        import tldextract

        # Bundled public-suffix snapshot only: never fetch the list from the network.
        _EXTRACT.append(tldextract.TLDExtract(suffix_list_urls=(), cache_dir=None))
    return _EXTRACT[0]


def registered_domain(domain: str) -> str:
    domain = str(domain or "").lower()
    try:
        ext = _extractor()(domain)
        if ext.domain:
            return f"{ext.domain}.{ext.suffix}" if ext.suffix else ext.domain
    except Exception:  # noqa: BLE001 — offline fallback below
        pass
    parts = domain.split(".")
    return ".".join(parts[-3:] if len(parts) > 2 and len(parts[-1]) == 2 and len(parts[-2]) <= 3
                    else parts[-2:])


def find_vendor(from_name: str, from_addr: str) -> str:
    name = re.sub(r"[\"'<>]", "", str(from_name or "")).strip()
    name = _VENDOR_NOISE.sub("", name)
    name = " ".join(name.replace("|", " ").split()).strip(" -:,")
    if len(name) >= 2 and "@" not in name:
        return name[:60]
    dom = registered_domain(sender_domain(from_addr))
    return dom.split(".")[0].capitalize() if dom else ""


# --------------------------------------------------------------------------- #
# The tagger
# --------------------------------------------------------------------------- #
@dataclass
class TagHit:
    tag: str
    confidence: float
    reason: str


@dataclass
class TagResult:
    hits: dict[str, TagHit] = field(default_factory=dict)
    amount: str = ""
    amount_value: float | None = None
    currency: str = ""
    due_date: str = ""
    vendor: str = ""

    def add(self, tag: str, confidence: float, reason: str) -> None:
        current = self.hits.get(tag)
        if current is None or confidence > current.confidence:
            self.hits[tag] = TagHit(tag, round(min(0.99, confidence), 2), reason)

    def confident(self) -> set[str]:
        return {k for k, h in self.hits.items() if h.confidence >= CONFIDENT}

    def uncertain(self) -> bool:
        """True when a model could help: a money/tax/compliance tag below
        rule-level confidence, or nothing at all on mail that is not bulk."""
        weak = [h for h in self.hits.values() if h.confidence < CONFIDENT
                and h.tag in MONEY_TAGS | {"compliance"}]
        return bool(weak)


def tag_message(
    *,
    subject: str,
    text: str,
    from_addr: str = "",
    from_name: str = "",
    attachments: Iterable[str] = (),
    header_meta: dict[str, Any] | None = None,
    screening_status: str = "",
    category: str = "",
    allowlisted: bool = False,
) -> TagResult:
    """Run the deterministic rules on one message."""
    subj = " ".join(str(subject or "")[:2000].split())  # a header can be megabytes
    body = str(text or "")[:8000]
    meta = header_meta or {}
    dom = sender_domain(from_addr)
    local = str(from_addr or "").split("@", 1)[0].lower()
    result = TagResult()
    forwarded = not re.match(_FWD, subj, re.I)
    bulk = bool(meta.get("list_unsubscribe") or meta.get("list_id")
                or str(meta.get("precedence") or "").lower() in {"bulk", "list", "junk"})
    promo = bool(_PROMO.search(subj) or _MONEY_PITCH.search(subj))

    for tag, rules in SUBJECT_RULES.items():
        for pattern, conf, why in rules:
            if pattern.search(subj):
                result.add(tag, conf - (0.15 if forwarded else 0.0), f"rule: {why} (subject)")
                break
    for tag, rules in BODY_RULES.items():
        if tag in result.hits:
            continue
        for pattern, conf, why in rules:
            if pattern.search(body[:3000]):
                result.add(tag, conf, f"rule: {why}")
                break
    names = [str(n or "") for n in attachments]
    for name in names:
        if not name.lower().endswith((".pdf", ".png", ".jpg", ".jpeg", ".html", ".xlsx", ".csv")):
            continue
        for pattern, tag in ATTACHMENT_RULES:
            if pattern.search(name):
                current = result.hits.get(tag)
                base = current.confidence if current else 0.75
                result.add(tag, max(base + 0.1, 0.85), f"rule: attachment {name[:60]}")

    # Sender classes.
    financial = bool(_FINANCIAL.search(dom))
    if _GOV.search(dom):
        result.add("compliance", 0.85, f"rule: government sender ({dom})")
        if _TAX_AUTH.search(dom):
            result.add("tax", 0.9, f"rule: tax authority ({dom})")

    # Facts (only where the mail is about money).
    amount = find_amount(body) if result.hits.keys() & MONEY_TAGS else None
    if amount:
        result.amount, result.amount_value, result.currency = amount
        for tag in ("receipt", "payment", "invoice"):
            if tag in result.hits and result.hits[tag].confidence < CONFIDENT:
                result.add(tag, CONFIDENT, result.hits[tag].reason + " + amount")
    if "invoice" in result.hits:
        result.due_date = find_due_date(body) or ""

    # Look-alikes: a promotion that says "receipt" or "payment" is not one.
    if promo and not amount:
        for tag in ("receipt", "payment", "invoice"):
            if tag in result.hits:
                result.hits[tag] = TagHit(tag, 0.5, result.hits[tag].reason + "; looks promotional")

    # Receipt XOR Payment.
    if "receipt" in result.hits and "payment" in result.hits:
        moved = financial or bool(_TRANSFER_WORDS.search(subj))
        drop = "receipt" if moved else "payment"
        keep = "payment" if moved else "receipt"
        result.hits[keep] = TagHit(
            keep, max(result.hits[keep].confidence, result.hits[drop].confidence),
            result.hits[keep].reason + ("; financial sender" if financial else ""),
        )
        del result.hits[drop]
    elif "receipt" in result.hits and financial and _TRANSFER_WORDS.search(subj):
        hit = result.hits.pop("receipt")
        result.add("payment", hit.confidence, hit.reason + "; financial sender")
    # A paid invoice is not money owed.
    if "invoice" in result.hits and ("receipt" in result.hits or "payment" in result.hits):
        if re.search(r"(?i)\bpaid\b|received|thank|完了|領収", subj):
            del result.hits["invoice"]
    # A tax payment is a Payment and Tax; a donation receipt is Receipt and Tax.

    # Bulk / promotion / spam / people.
    status = str(screening_status or "").upper()
    if status == "SPAM" or str(category or "").upper() == "SPAM":
        result.add("spam", 0.9, "screened as spam")
    elif status == "POTENTIAL_SPAM":
        result.add("spam", 0.6, "screened as potential spam")
    if bulk and (promo or not (result.hits.keys() - {"newsletter", "spam"})):
        result.add("newsletter", 0.85 if promo else 0.8,
                   "rule: mailing-list headers" + (" + promotion" if promo else ""))
    elif promo and not result.confident():
        result.add("newsletter", 0.6, "rule: promotion wording")
    is_person = (
        not bulk and not _NOREPLY.match(local) and dom
        and (allowlisted or dom in _FREEMAIL)
        and not (result.hits.keys() - {"personal", "compliance"})
        and status not in {"SPAM", "POTENTIAL_SPAM", "FILED"}
    )
    if is_person:
        result.add("personal", 0.85 if allowlisted else 0.7,
                   "rule: a person (" + ("you have written to them" if allowlisted
                                         else "personal mail service, no list headers") + ")")
    elif (
        # Someone new writing from a company or their own domain. Missing a person who
        # asks something costs more than one wrong chip, so hand-written signs are enough
        # for the People tag (below CONFIDENT: nothing files or restores on it).
        not bulk and not promo and dom and not financial and not _GOV.search(dom)
        and not _NOREPLY.match(local)
        and status not in {"SPAM", "POTENTIAL_SPAM", "POTENTIAL_ISSUE", "FILED"}
        and not (result.hits.keys() - {"personal", "compliance", "newsletter"} - _TOPIC_TAGS)
        and "newsletter" not in result.hits
        and len(body.strip()) >= 30 and _GREETS.search(body[:3000]) and not _FORM_LETTER.search(body)
    ):
        result.add("personal", 0.65, "rule: reads like a person wrote it (greeting or sign-off, "
                                     "no list headers)")

    result.vendor = find_vendor(from_name, from_addr) if result.hits.keys() & MONEY_TAGS else ""
    for key in [k for k, h in result.hits.items() if h.confidence < FLOOR]:
        del result.hits[key]
    return result
