"""Security audit fixes: each test fails without its fix."""

from __future__ import annotations

from types import SimpleNamespace

from nicegui import Client, ui

from mailforge.mail.normalize import normalize_email
from mailforge.ui import links as links_ui
from mailforge.ui import triage_view


def test_m1_formatted_warning_lists_html_links_not_only_stored_text_links():
    text_mail = normalize_email("Open the invoice https://shop.example/pay", is_html=False)
    stored = [links_ui.analyze(sym, tgt, disp) for sym, tgt, disp in text_mail.links]
    raw_html = '<p><a href="https://evil.example/pay">Open the invoice</a></p>'
    msg = {"raw_html": raw_html, "from_addr": "sender@example.test"}

    def no_text() -> None:
        raise AssertionError("the formatted view should draw the HTML frame")

    with Client(ui.page("/")):
        triage_view.message_body(
            SimpleNamespace(images_allowed=lambda _sender: False),
            msg,
            render_text=no_text,
            links=stored,
            risky=False,
            on_links_revealed=lambda: None,
        )
        labels = [str(e.text) for e in Client.instances.values()
                  for e in e.elements.values() if isinstance(e, ui.label)]
        # wait for the warning to name the host in the HTML part, not the text
        assert "evil.example" in labels
        assert "shop.example" not in labels


def test_m2_bare_links_after_paren_or_uppercase_in_text_and_html():
    for raw, is_html in (
        ("(https://evil.example/a)", False),
        ("HTTPS://evil.example/a", False),
        ("<p>(https://evil.example/a)</p>", True),
        ("<p>HTTPS://evil.example/a</p>", True),
    ):
        ne = normalize_email(raw, is_html=is_html)
        assert "[link_0]" in ne.text, (raw, ne.text)
        assert ne.text.count("[link_0]") == 1 and "[link_1]" not in ne.text, ne.text
        assert "evil.example" not in ne.text, ne.text
        assert len(ne.links) == 1 and ne.links[0][1].lower() == "https://evil.example/a", (raw, ne.links)
    for raw in ("[read](https://evil.example/a)", "[read](HTTPS://evil.example/a)"):
        ne = normalize_email(raw, is_html=False)
        assert ne.text.count("[link_0]") == 1 and "[link_1]" not in ne.text, (raw, ne.text)
        assert len(ne.links) == 1 and ne.links[0][1].lower() == "https://evil.example/a", (raw, ne.links)
