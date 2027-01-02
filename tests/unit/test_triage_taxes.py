"""Taxes view: grouping, totals per currency, CSV and zip exports."""

from __future__ import annotations

import csv
import io
import time
import zipfile

import pytest

from mailforge.triage import taxes as T
from mailforge.triage.tags import tag_message

from _triage_data import build_one_year


def test_receipts_and_payments_are_exclusive():
    # scrub-check: begin-allow
    cases = [
        ("Your receipt from Example Coffee", "Total: $4.00", "receipts@coffee.example", "receipt"),
        ("Payment received", "We received your payment of $40.00", "alerts@bank.example", "payment"),
        ("口座振替のお知らせ", "お支払い金額 12,000円", "info@bank.example.jp", "payment"),
        ("領収書の送付", "合計 1,980円", "shop@store.example.jp", "receipt"),
    ]
    # scrub-check: end-allow
    for subject, body, sender, want in cases:
        hits = tag_message(subject=subject, text=body, from_addr=sender).hits
        assert want in hits, subject
        assert not {"receipt", "payment"} <= set(hits), subject


def test_year_view_totals_and_csv(tmp_path):
    store, ids, year_of_mail = build_one_year(tmp_path / "t.db")
    store.set_user_tag(ids["newsletter"], "receipt", True)  # no amount: listed, not totalled
    # A formula-looking subject must not run in a spreadsheet.
    store.conn.execute("UPDATE messages SET subject='=HYPERLINK(\"x\")' WHERE id=?",
                       (ids["receipt_coffee"],))
    store.conn.commit()
    year = T.tax_year(store, year_of_mail)
    tags = {r.id: r.tag for r in year.rows}
    assert tags[ids["receipt_coffee"]] == "receipt" and tags[ids["invoice"]] == "invoice"
    assert ids["friend"] not in tags and ids["spammy"] not in tags
    assert year.totals.get("JPY") == 1980.0
    assert year.totals.get("USD", 0) >= 12.5
    assert sum(len(v) for v in year.by_month.values()) == len(year.rows)
    text = T.to_csv(year)
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[0] == T.CSV_HEADER
    assert any(r[7].startswith("'=") for r in rows[1:] if len(r) > 7)
    assert T.UNVERIFIED_NOTE in text
    store.close()


def test_zip_export_holds_csv_eml_and_pdfs(tmp_path):
    store, ids, year_of_mail = build_one_year(tmp_path / "z.db")
    pdf = tmp_path / "INV-9.pdf"
    pdf.write_bytes(b"%PDF-1.4 x")
    store.conn.execute("UPDATE attachments SET stored_path=? WHERE message_id=?",
                       (str(pdf), ids["invoice"]))
    store.conn.commit()
    data = T.to_zip(store, T.tax_year(store, year_of_mail))
    z = zipfile.ZipFile(io.BytesIO(data))
    names = z.namelist()
    assert f"mailforge-taxes-{year_of_mail}.csv" in names and "README.txt" in names
    assert any(n.startswith("messages/") and n.endswith(".eml") for n in names)
    assert any(n.endswith("_INV-9.pdf") for n in names)
    store.close()


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="the zone of a process cannot be set here")
def test_the_tax_year_is_cut_at_local_midnight(tmp_path, monkeypatch):
    store, ids, _year = build_one_year(tmp_path / "y.db")
    put = "UPDATE messages SET received_at=? WHERE id=?"
    store.conn.execute(put, ("2026-12-31T14:59:00+00:00", ids["invoice"]))  # 23:59 on the 31st in Tokyo
    store.conn.execute(put, ("2026-12-31T15:30:00+00:00", ids["receipt_coffee"]))  # 00:30 on 1 January
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    time.tzset()
    try:
        assert T.years(store)[:2] == [2027, 2026]
        assert [(r.id, r.date) for r in T.tax_year(store, 2027).rows] == [(ids["receipt_coffee"], "2027-01-01")]
        assert ids["invoice"] in {r.id for r in T.tax_year(store, 2026).rows}
    finally:
        monkeypatch.undo()
        time.tzset()
        store.close()
