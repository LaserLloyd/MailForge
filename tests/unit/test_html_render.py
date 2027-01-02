"""Mail HTML rendering: text extraction, previews and the sandboxed display copy.

The corpus in tests/fixtures/mail_html is synthetic. The layout-table mail
reproduces a live defect: the old converter turned layout grids into Markdown
tables, so the list preview read ``Example Ads | | | --- | ...`` and the
Formatted view showed an empty grid.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

import lxml.html
import pytest

from mailforge.mail import html_render as hr
from mailforge.mail.normalize import normalize_email
from mailforge.mail.sanitize import legacy_sanitize_html, sanitize_html

CORPUS = Path(__file__).resolve().parents[1] / "fixtures" / "mail_html"


def _load(name: str) -> str:
    return (CORPUS / name).read_text(encoding="utf-8")


SCAFFOLD = re.compile(r"\|\s*\||---")


def test_old_pipeline_produced_table_scaffolding_for_layout_mail():
    # Documents the defect the new extractor fixes.
    assert SCAFFOLD.search(legacy_sanitize_html(_load("layout_marketing.html")))


def test_layout_tables_are_flattened_to_reading_order():
    text = sanitize_html(_load("layout_marketing.html"))
    assert not SCAFFOLD.search(text)
    assert "|" not in text
    assert text.index("Example Ads") < text.index("one more step") < text.index(
        "Finish verification"
    )
    # Hidden preheader, boilerplate and tracking pixel are gone.
    assert "Get started with ads today" not in text
    assert "View in browser" not in text
    assert "͏" not in text and "‌" not in text


def test_layout_preview_is_the_first_sentence():
    text = normalize_email(_load("layout_marketing.html"), is_html=True).text
    p = hr.preview(text)
    assert "|" not in p and "---" not in p
    assert p.startswith("Example Ads Your business account needs one more step")


def test_preview_repairs_text_stored_by_the_old_pipeline():
    old = legacy_sanitize_html(_load("layout_marketing.html"))
    p = hr.preview(old)
    assert "|" not in p and "---" not in p
    # The old text kept the hidden preheader as ordinary text; it is words now,
    # and the backfill re-extracts from the stored HTML anyway.
    assert re.search(r"[A-Za-z]{4,}", p)


def test_receipt_items_table_stays_a_table():
    text = sanitize_html(_load("receipt_items.html"))
    assert "| Item | Qty | Price |" in text
    assert "| --- | --- | --- |" in text
    assert "| Walnut desk shelf | 1 | $84.00 |" in text
    assert hr.preview(text).startswith("Thanks for your order.")


def test_data_table_heuristic():
    def table(html):
        return lxml.html.fragment_fromstring(html)

    assert hr.is_data_table(table(
        "<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table>"))
    # Numbers in a column also count as data, even without a header.
    assert hr.is_data_table(table(
        "<table><tr><td>Coffee</td><td>¥980</td></tr><tr><td>Tea</td><td>¥640</td></tr></table>"))
    # Spacer grid: empty cells.
    assert not hr.is_data_table(table(
        "<table><tr><td></td><td>x</td><td></td></tr><tr><td></td><td></td><td></td></tr></table>"))
    # Nested tables mean layout.
    assert not hr.is_data_table(table(
        "<table><tr><th>A</th><th>B</th></tr><tr><td><table><tr><td>1</td></tr></table></td>"
        "<td>2</td></tr></table>"))
    # One column is never a data table.
    assert not hr.is_data_table(table(
        "<table><tr><th>A</th></tr><tr><td>1</td></tr><tr><td>2</td></tr></table>"))
    # Long prose cells are layout.
    prose = "word " * 30
    assert not hr.is_data_table(table(
        f"<table><tr><th>A</th><th>B</th></tr><tr><td>{prose}</td><td>{prose}</td></tr></table>"))


def test_newsletter_hidden_preheader_and_boilerplate():
    text = sanitize_html(_load("newsletter.html"))
    assert "Preheader text" not in text
    assert "Having trouble viewing" not in text
    assert "|" not in text
    assert hr.preview(text).startswith("This week in gardening Autumn is the best time")


def test_japanese_mail():
    text = sanitize_html(_load("japanese.html"))
    assert "メールが正しく表示されない" not in text
    assert "領収書を添付いたします" in text
    assert "| 商品 | 金額 |" in text and "| コーヒー豆 500g | 1,980円 |" in text
    assert hr.preview(text).startswith("山田様")


def test_plain_text_mail_is_not_turned_into_a_table():
    plain = "Hi Sam,\n\nThe meeting moved to 3pm | room B.\nSee you there.\n"
    ne = normalize_email(plain, is_html=False)
    assert "3pm | room B" in ne.text  # left as written
    assert hr.preview(ne.text) == "Hi Sam, The meeting moved to 3pm | room B. See you there."


def test_hostile_mail_text_has_no_active_content():
    text = sanitize_html(_load("hostile.html"))
    for bad in ("document.cookie", "alert(", "steal()", "javascript:", "password"):
        assert bad not in text
    assert "Account notice: please review." in text


def test_display_copy_strips_active_content():
    body, blocked = hr.sanitize_display_html(_load("hostile.html"))
    low = body.lower()
    for bad in ("<script", "onload", "onclick", "onerror", "javascript:", "<form", "<input",
                "<iframe", "<object", "<svg", "<link", "<meta", "<base", "url(", "@font-face",
                "position:fixed", "behavior", "evil.example"):
        assert bad not in low, bad
    assert "Account notice" in body
    assert "track.example" not in low  # tracking pixel removed


def test_display_copy_blocks_remote_images_until_allowed():
    html = _load("layout_marketing.html")
    body, blocked = hr.sanitize_display_html(html)
    assert "cdn.example.test" not in body and blocked == 1
    assert "[Example Ads]" in body  # alt text stands in
    body2, blocked2 = hr.sanitize_display_html(html, allow_images=True)
    assert 'src="https://cdn.example.test/logo.png"' in body2 and blocked2 == 0
    assert "track.example.test" not in body2  # pixels never load
    assert 'referrerpolicy="no-referrer"' in body2


def test_display_links_inert_until_shown():
    html = _load("layout_marketing.html")
    body, _ = hr.sanitize_display_html(html)
    assert "href=" not in body and "mf-inert" in body
    shown, _ = hr.sanitize_display_html(html, show_links=True)
    assert 'href="https://ads.example.test/verify"' in shown
    assert 'target="_blank"' in shown and 'rel="noopener noreferrer nofollow"' in shown
    assert "(ads.example.test)" in shown


def test_display_keeps_layout_tables_as_html():
    body, _ = hr.sanitize_display_html(_load("layout_marketing.html"))
    assert "<table" in body and "one more step" in body
    style_blocks = re.findall(r"<style>(.*?)</style>", body, re.S)
    assert all("url(" not in s and "@import" not in s for s in style_blocks)


def test_frame_document_and_sandbox():
    doc, _ = hr.display_document(_load("receipt_items.html"))
    assert "Content-Security-Policy" in doc and "default-src 'none'" in doc
    assert "img-src data:;" in doc
    assert "<table" in doc and "Walnut desk shelf" in doc
    doc2, _ = hr.display_document("<p>x</p>", allow_images=True)
    assert "img-src data: https:" in doc2
    for value in (hr.frame_sandbox(False), hr.frame_sandbox(True)):
        assert "allow-scripts" not in value and "allow-same-origin" not in value


def test_huge_mail_is_handled_quickly():
    html = "<html><body><table><tr><td>" + "".join(
        f"<p>Paragraph {i} of a very long message body.</p>" for i in range(4000)
    ) + "</td></tr></table></body></html>"
    start = time.perf_counter()
    text = sanitize_html(html)
    hr.display_document(html)
    assert time.perf_counter() - start < 5
    assert "Paragraph 3999" in text
    assert hr.preview(text, 60).startswith("Paragraph 0 of a very long message body.")


@pytest.mark.parametrize("value", ["", None, "   ", b""])
def test_empty_inputs(value):
    assert hr.extract_text(value) == ""
    assert hr.preview(value) == ""


def test_a_mail_whose_wrappers_are_at_font_size_zero_keeps_its_text():
    """What the common newsletter and receipt builders emit: zero on every wrapper, the real size on
    the text. The mail was stored empty."""
    text = hr.extract_text(_load("builder_receipt.html"))
    assert "Thanks for your order at Example Tea." in text
    assert "| Total | $115.00 |" in text
    assert "[View the order](https://tea.example/order/7)" in text
    for unseen in ("Preheader", "hidden line", "this one"):
        assert unseen not in text


@pytest.mark.parametrize(("style", "seen"), [
    ("font-size:0", False), ("font-size:0px !important", False), ("font:0/0 a", False), ("font-size:0.0em", False),
    ("color:red", False), ("font-size:1em", False), ("font-size:120%", False), ("font:inherit", False),
    ("font-size:14px", True), ("font-size:.9rem", True), ("font:bold 12pt/1.4 Arial", True), ("font-size:small", True),
])
def test_text_inside_a_zero_size_wrapper_shows_only_at_a_size_of_its_own(style, seen):
    text = hr.extract_text(f'<div style="font-size:0px">outer<p style="{style}">inner</p>tail</div><p>after</p>')
    assert ("inner" in text) is seen
    assert "outer" not in text and "tail" not in text and "after" in text
