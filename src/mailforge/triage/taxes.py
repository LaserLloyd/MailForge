"""The Taxes view: Receipts, Payments, Tax and Statement mail for one year,
with the amounts the rules found, and local exports (CSV, zip).

Amounts are read from the mail text by pattern and are NOT verified: the view
and every export say so. Totals add Receipt and Payment amounts per currency
only (a statement or a tax form restates money already counted, and a bill
still to pay has not been paid).
"""

from __future__ import annotations

import csv
import io
import logging
import unicodedata
import zipfile
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import format_datetime, parsedate_to_datetime
from datetime import datetime
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

TAX_VIEW_TAGS = ("receipt", "payment", "tax", "statement", "invoice")
COUNTED_TAGS = ("receipt", "payment")
UNVERIFIED_NOTE = "Amounts are read from the mail text and are not verified."
CSV_HEADER = ["date", "vendor", "amount", "currency", "tag", "confidence", "mailbox", "subject",
              "message_id", "status"]


def row_status(tag: str) -> str:
    """paid / unpaid / not a payment: what the CSV says about a row's money.

    Only receipts and payments are added into the totals; a bill still to pay
    ("invoice") is marked unpaid so a row outside the total is never mistaken for one
    inside it; a tax form or statement restates money and is neither.
    """
    if tag in COUNTED_TAGS:
        return "paid"
    return "unpaid" if tag == "invoice" else "not a payment"


@dataclass
class TaxRow:
    id: int
    date: str
    month: str
    vendor: str
    amount: str
    amount_value: float | None
    currency: str
    tag: str
    confidence: float
    mailbox: str
    subject: str
    message_id: str
    has_attachments: bool


@dataclass
class TaxYear:
    year: int
    rows: list[TaxRow] = field(default_factory=list)
    totals: dict[str, float] = field(default_factory=dict)  # currency -> sum (receipts+payments)
    by_month: dict[str, list[TaxRow]] = field(default_factory=dict)
    by_vendor: dict[str, list[TaxRow]] = field(default_factory=dict)


def years(store: Any) -> list[int]:
    rows = store.conn.execute(
        "SELECT DISTINCT strftime('%Y',m.received_at,'localtime') AS y FROM messages m JOIN message_tags t "
        "ON t.message_id=m.id WHERE t.removed=0 AND t.tag IN (" + ",".join("?" * len(TAX_VIEW_TAGS))
        + ") AND m.purged_at IS NULL ORDER BY y DESC",
        TAX_VIEW_TAGS,
    ).fetchall()
    return [int(r["y"]) for r in rows if str(r["y"] or "").isdigit()]


def _local_date(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone().date().isoformat()
    except (TypeError, ValueError):
        return str(iso or "")[:10]


def tax_year(store: Any, year: int, *, tags: tuple[str, ...] = TAX_VIEW_TAGS,
             min_confidence: float = 0.6, mailbox: str | None = None) -> TaxYear:
    """Every live (not deleted) message of ``year`` with one of ``tags`` at
    ``min_confidence`` or more (a tag set by hand always counts). Mail the
    rules call uncertain (a promotion that mentions receipts) stays out.
    Tags an agent added never count, whatever their confidence. ``mailbox``
    limits the list to one mailbox (an agent's export). The year is this
    machine's, as the date in each row is, not UTC's."""
    placeholders = ",".join("?" * len(tags))
    extra = " AND a.name=?" if mailbox else ""
    rows = store.conn.execute(
        "SELECT m.id, m.received_at, m.subject, m.message_id, m.from_addr, m.from_name, "
        "m.has_attachments, a.name AS mailbox, t.tag, t.confidence, f.amount, f.amount_value, "
        "f.currency, f.vendor FROM messages m JOIN accounts a ON a.id=m.account_id "
        "JOIN message_tags t ON t.message_id=m.id LEFT JOIN message_facts f ON f.message_id=m.id "
        f"WHERE t.removed=0 AND t.tag IN ({placeholders}) "
        "AND (t.confidence>=? OR t.source IN ('user','sender_rule')) "
        "AND t.source NOT LIKE 'agent:%' "
        "AND m.purged_at IS NULL AND m.trashed=0 AND m.found_in_trash=0 "
        "AND datetime(m.received_at,'localtime')>=datetime(?) "
        "AND datetime(m.received_at,'localtime')<datetime(?)"
        + extra + " ORDER BY datetime(m.received_at), m.id",
        (*tags, float(min_confidence), f"{int(year):04d}-01-01", f"{int(year) + 1:04d}-01-01",
         *((mailbox,) if mailbox else ())),
    ).fetchall()
    order = {t: i for i, t in enumerate(TAX_VIEW_TAGS)}
    best: dict[int, Any] = {}
    for r in rows:
        cur = best.get(int(r["id"]))
        if cur is None or order[str(r["tag"])] < order[str(cur["tag"])]:
            best[int(r["id"])] = r
    from .tags import find_vendor

    out = TaxYear(year=int(year))
    for r in sorted(best.values(), key=lambda x: (str(x["received_at"]), int(x["id"]))):
        day = _local_date(str(r["received_at"] or ""))
        vendor = str(r["vendor"] or "") or find_vendor(r["from_name"] or "", r["from_addr"] or "")
        row = TaxRow(
            id=int(r["id"]), date=day, month=day[:7], vendor=vendor,
            amount=str(r["amount"] or ""), amount_value=r["amount_value"],
            currency=str(r["currency"] or ""), tag=str(r["tag"]),
            confidence=float(r["confidence"]), mailbox=str(r["mailbox"] or ""),
            subject=" ".join(str(r["subject"] or "").split()), message_id=str(r["message_id"] or ""),
            has_attachments=bool(r["has_attachments"]),
        )
        out.rows.append(row)
        out.by_month.setdefault(row.month, []).append(row)
        out.by_vendor.setdefault(row.vendor or "(unknown)", []).append(row)
        if row.tag in COUNTED_TAGS and row.amount_value is not None and row.currency:
            out.totals[row.currency] = round(out.totals.get(row.currency, 0.0) + row.amount_value, 2)
    return out


def _safe_cell(value: str) -> str:
    """Keep spreadsheet programs from running a cell as a formula."""
    v = str(value or "")
    first = unicodedata.normalize("NFKC", v[:1])  # full-width = + - @ count too
    return "'" + v if first in ("=", "+", "-", "@", "\t", "\r", "\n") else v


def to_csv(year: TaxYear) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_HEADER)
    for r in year.rows:
        w.writerow([r.date, _safe_cell(r.vendor), r.amount, r.currency, r.tag,
                    f"{r.confidence:.2f}", _safe_cell(r.mailbox), _safe_cell(r.subject),
                    _safe_cell(r.message_id),
                    row_status(r.tag)])
    w.writerow([])
    w.writerow(["# " + UNVERIFIED_NOTE])
    for cur, total in sorted(year.totals.items()):
        w.writerow([f"# total receipts and payments {cur}", f"{total:.2f}"])
    return buf.getvalue()


def _set_header(msg: EmailMessage, name: str, value: Any) -> None:
    """Set one header from a stored (sender-written) value, or leave it out: a
    value the email package refuses must not cost the whole export."""
    text = " ".join(str(value or "").split())[:20_000]
    if not text:
        return
    try:
        msg[name] = text
        msg.policy.fold(name, msg[name])
    except Exception as e:  # noqa: BLE001 — ValueError, HeaderParseError, IndexError...
        log.info("Tax export: header %s left out (%s)", name, type(e).__name__)
        del msg[name]


def _eml(store: Any, message_id: int) -> bytes:
    """The message rebuilt from MailForge's copy: headers, text, and the
    attachment files it saved. The original stays on the mail server."""
    m = store.get_message(int(message_id))
    msg = EmailMessage()
    _set_header(msg, "From", m["from_addr"])
    _set_header(msg, "To", m["to_addrs"])
    _set_header(msg, "Subject", m["subject"])
    try:
        msg["Date"] = format_datetime(datetime.fromisoformat(str(m["received_at"])))
    except (TypeError, ValueError):
        pass
    _set_header(msg, "Message-ID", m["message_id"])
    msg["X-MailForge-Note"] = "Rebuilt from the MailForge copy for export"
    msg.set_content(str(m["sanitized_text"] or ""))
    for a in store.list_attachments(int(message_id)):
        path = a["stored_path"]
        if not path or not Path(path).is_file():
            continue
        ctype = str(a["content_type"] or "application/octet-stream")
        main, _, sub = ctype.partition("/")
        if main in ("", "multipart", "message") or not sub:  # a saved file is just bytes
            main, sub = "application", "octet-stream"
        msg.add_attachment(Path(path).read_bytes(), maintype=main,
                           subtype=sub, filename=str(a["filename"]))
    return bytes(msg)


def to_zip(store: Any, year: TaxYear, *, include_eml: bool = True) -> bytes:
    """A zip with the CSV, each message as .eml, and its PDF attachments."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"mailforge-taxes-{year.year}.csv", to_csv(year))
        z.writestr("README.txt", (
            f"MailForge tax export for {year.year}.\n{UNVERIFIED_NOTE}\n"
            "Each .eml is rebuilt from MailForge's copy (text and saved attachments); "
            "the original message stays on the mail server.\n"
        ))
        for r in year.rows:
            stem = f"{r.date}_{r.tag}_{r.id}"
            if include_eml:
                try:
                    z.writestr(f"messages/{stem}.eml", _eml(store, r.id))
                except Exception as e:  # noqa: BLE001 — one odd mail must not cost the export
                    log.warning("Tax export: message %d could not be rebuilt (%s)",
                                r.id, type(e).__name__)
                    z.writestr(f"messages/{stem}-NOT-REBUILT.txt", (
                        "MailForge could not rebuild this message. "
                        "The original is on the mail server.\n"))
            used: set[str] = set()
            for a in store.list_attachments(r.id):
                path = a["stored_path"]
                name = str(a["filename"] or "")
                if path and name.lower().endswith(".pdf") and Path(path).is_file():
                    base = Path(name).name
                    if base.lower() in used:  # two "invoice.pdf" in one mail: keep both
                        base = f"{Path(base).stem}-{a['id']}.pdf"
                    used.add(base.lower())
                    z.writestr(f"attachments/{stem}_{base}", Path(path).read_bytes())
    return buf.getvalue()


def parse_header_date(value: str) -> str:  # pragma: no cover - small helper for callers
    try:
        return parsedate_to_datetime(value).isoformat()
    except (TypeError, ValueError):
        return ""
