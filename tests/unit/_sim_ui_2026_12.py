"""Page-level tests run by test_issues_2026_12_ui.py in a separate process."""

from __future__ import annotations

import pytest
from nicegui import ui
from nicegui.testing import UserInteraction, user_simulation

from mailforge.config import Settings
from mailforge.db.store import open_store
from mailforge.ui import markdown as markdown_ui
from mailforge.ui import nav_order, theme
from mailforge.ui.pages import mail as mail_page

from _triage_data import build_store

pytestmark = pytest.mark.asyncio


async def test_bulk_action_clears_selection_all_view(tmp_path):
    store, ids = build_store(tmp_path / "bulk.db")
    settings = Settings(imap_accounts=[])
    pair = [ids["receipt_coffee"], ids["invoice"]]

    def root():
        mail_page.render(store, settings, None, filter="all")

    async with user_simulation(root) as user:
        await user.open("/")
        rows = [b for b in user.find(kind=ui.checkbox).elements if b.text != "Select all"]
        assert len(rows) >= 2
        # (find() skips hidden elements, and the bar starts hidden: walk the page)
        bar = next(e for e in user.client.elements.values() if "mf-selbar" in e.classes)
        label = next(c for c in bar.default_slot.children if isinstance(c, ui.label))
        done = next(c for c in bar.default_slot.children if isinstance(c, ui.button) and c.text == "Done")
        for b in rows[:2]:
            b.set_value(True)
        assert label.text == "2 selected" and bar.visible
        UserInteraction(user, {done}, None).click()
        # Done leaves both rows in the All view: they must not stay ticked
        assert label.text == "0 selected" and not bar.visible
        assert not any(b.value for b in rows)
        assert len(user.find(kind=ui.checkbox).elements) >= len(rows)  # rows are still listed
    assert pair  # fixture ids exist
    store.close()


async def test_plain_text_label_renders_readable_links():
    def root():
        markdown_ui.plain_text("See [docs](https://docs.example.test/x) today")

    async with user_simulation(root) as user:
        await user.open("/")
        await user.should_see("See docs (https://docs.example.test/x) today")
        await user.should_not_see("](")




def _menu_labels(user):
    """The visible menu entries, top to bottom."""
    labels = [n[1] for n in theme.NAV]
    return [e.text for e in user.client.elements.values()
            if isinstance(e, ui.button) and e.text in labels]


async def test_menu_default_saved_arranged_and_reset(tmp_path):
    store = open_store(tmp_path / "nav.db")

    def root():
        theme._nav_menu("new", store)

    async with user_simulation(root) as user:
        await user.open("/")
        default = _menu_labels(user)
        assert default[:3] == ["Inbox", "Saved", "Sent"]
        assert default == [n[1] for n in theme.NAV]
        # Arrange: the Saved item moves up with its button, the order is stored
        arrange = next(e for e in user.client.elements.values()
                       if isinstance(e, ui.button) and e.text == "Arrange menu")
        UserInteraction(user, {arrange}, None).click()
        await user.should_see('Reset order')
        up = next(e for e in user.client.elements.values()
                  if isinstance(e, ui.button) and e._props.get("aria-label") == "Move Saved up")
        UserInteraction(user, {up}, None).click()
        assert nav_order.load_order(store, theme.NAV)[:3] == ["saved", "inbox", "sent"]
        assert nav_order.landing_route(store, theme.NAV) == "/mail?filter=archived"
        # Reset order
        reset = next(e for e in user.client.elements.values()
                     if isinstance(e, ui.button) and e.text == "Reset order")
        UserInteraction(user, {reset}, None).click()
        assert nav_order.load_order(store, theme.NAV) == nav_order.default_keys(theme.NAV)
    store.close()


async def test_menu_renders_with_unknown_or_stale_saved_items(tmp_path):
    store = open_store(tmp_path / "stale.db")
    store.set_triage_meta(nav_order.META_KEY, '["gone", "settings", "settings", 7, "taxes", "inbox", "saved", "sent", "spam"]')

    def root():
        theme._nav_menu("taxes", store)

    async with user_simulation(root) as user:
        await user.open("/")
        labels = _menu_labels(user)
        assert labels[:2] == ["Settings", "Taxes"] and len(labels) == len(theme.NAV)
    store.close()
