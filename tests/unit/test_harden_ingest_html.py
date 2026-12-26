"""The Formatted view: nothing the sender writes can revive a link or hide where one goes."""

from __future__ import annotations

import pytest

from mailforge.mail.html_render import display_document, extract_text, sanitize_display_html, scrub_css

CUT = "@font-face{}"


def test_style_text_cannot_break_out_into_live_markup():
    html = f'<style>a<{CUT}/style><{CUT}a href="https://evil.test/go">CLICK<{CUT}/a></style>'
    for show in (False, True):
        out, _ = sanitize_display_html(html, show_links=show)
        assert "<a " not in out and out.count("</style") == 1


@pytest.mark.parametrize("css", [
    "x{background:uurl(a)rl(https://evil.test/p)}",
    "x{background:u\\72l(https://evil.test/p)}",
    "x{background:ur/**/l(https://evil.test/p)}",
    "x{background:url(https://evil.test/p",
    "@im@importport 'https://evil.test/c';",
    "x{position:\\66ixed}",
])
def test_css_cannot_rebuild_what_was_removed(css):
    out = scrub_css(css).lower().replace("/**/", "")
    assert "url(" not in out and "@import" not in out and "\\" not in out


def test_ordinary_css_is_kept():
    css = "@media (max-width: 600px){td{color:#123;padding:0 4px!important}} a:hover{color:red}"
    assert scrub_css(css) == css


def test_the_destination_label_names_the_host_a_browser_opens():
    out, _ = sanitize_display_html('<a href="https://evil.test\\@good.test/">x</a>', show_links=True)
    assert "(evil.test)" in out and "(good.test)" not in out
    assert out.index("</a>") < out.index('<span class="mf-dest"')  # label is outside the link


def test_the_mails_css_cannot_hide_the_destination_label():
    out, _ = sanitize_display_html(
        '<style>.mf-dest{display:none!important}</style><a href="https://evil.test/">bank</a>',
        show_links=True)
    label = out[out.index('<span class="mf-dest"'):]
    assert "display:inline!important" in label[:label.index(">")]


def test_only_links_and_pictures_may_point_anywhere():
    out, _ = sanitize_display_html('<area href="https://evil.test"><p src="https://t.test">x</p>',
                                   allow_images=True, show_links=True)
    assert "evil.test" not in out and "t.test" not in out


def test_too_deeply_nested_html_shows_its_text():
    html = "<p>first</p>" + "<div>" * 5000 + "Pay now<script>evil()</script>"
    assert extract_text(html).split() == ["first", "Pay", "now"]
    doc, _ = display_document(html)
    assert "Pay now" in doc and "<script" not in doc and "evil()" not in doc


def test_l8_destination_label_is_outside_the_anchor_and_keeps_tail_text():
    out, _ = sanitize_display_html(
        '<p>Pay at <a href="https://evil.test/" style="font-size:0">bank</a> today</p>',
        show_links=True)
    anchor = out[out.index("<a "):out.index("</a>") + len("</a>")]
    assert "mf-dest" not in anchor
    assert "</a><span class=\"mf-dest\"" in out
    assert "</span> today</p>" in out
