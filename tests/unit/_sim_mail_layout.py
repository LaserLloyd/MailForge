"""Page-level tests for the mail page's layout, run by test_mail_layout.py in a separate process."""

from __future__ import annotations

import pytest
from nicegui import ui
from nicegui.testing import user_simulation

from mailforge.config import Settings
from mailforge.triage.needs import NEEDS
from mailforge.triage.tags import TAGS
from mailforge.ui import triage_view as TV
from mailforge.ui.pages import mail as mail_page

from _sim_list_sync import _button, _buttons, _click, _name, _pane, _rows
from _triage_data import build_store

pytestmark = pytest.mark.asyncio


def _by_class(user, name: str):
    return [e for e in user.client.elements.values() if name in e.classes]


def _acts(container) -> list[str]:
    return [e._props["data-act"] for e in container.descendants() if "data-act" in e._props]


async def test_one_row_of_views_and_everything_else_under_filter(tmp_path):
    store, _ids = build_store(tmp_path / "a.db")

    def root():
        mail_page.render(store, Settings(imap_accounts=[]), None, filter="new")

    async with user_simulation(root) as user:
        await user.open("/")
        (tabs,) = _by_class(user, "mf-tabs")
        assert [next(c.text for c in b.descendants() if isinstance(c, ui.label)) for b in _buttons(tabs)] \
            == ["Today", "New", "Later", "Done", "Drafts", "Sent"]
        (panel,) = [e for e in user.client.elements.values() if e._props.get("data-filter") == "1"]
        marks = {(k, e._props[k]) for e in panel.descendants()
                 for k in ("data-needs", "data-tag", "data-view") if k in e._props}
        assert {("data-needs", k) for k in (*NEEDS, "ready")} <= marks
        assert {("data-tag", k) for k in TAGS} <= marks
        assert {("data-view", k) for k, _l in TV.MORE_VIEWS} <= marks
        assert {("data-view", "trash"), ("data-view", "spam")} <= marks
        assert not _by_class(user, "mf-active")  # nothing narrows the list
    store.close()


async def test_a_narrowed_list_says_so_and_offers_the_way_back(tmp_path):
    store, _ids = build_store(tmp_path / "b.db")

    def root():
        mail_page.render(store, Settings(imap_accounts=[]), None, filter="new", needs="pay")

    async with user_simulation(root) as user:
        await user.open("/")
        (line,) = _by_class(user, "mf-active")
        assert [b._props["aria-label"] for b in _buttons(line)] == ["Remove the filter Needs: Pay"]
    store.close()


async def test_open_mail_has_four_actions_and_the_rest_under_more(tmp_path):
    store, ids = build_store(tmp_path / "c.db")

    def root():
        mail_page.render(store, Settings(imap_accounts=[]), None, filter="new", message_id=ids["friend"])

    async with user_simulation(root) as user:
        await user.open("/")
        (row,) = _by_class(user, "mf-reader-actions")
        shown = [b for b in row.default_slot.children if isinstance(b, ui.button)]
        assert [b.text for b in shown] == ["Reply", "AI draft", "Done", "Until…", "More"]
        assert [b.text for b in shown if b._props.get("unelevated")] == ["Done"]  # one leads
        assert {"archive", "new", "spam", "delete", "forward", "template", "flag"} <= set(_acts(shown[-1]))
        await _click(user, _button(_pane(user), "Delete"))
        assert ids["friend"] not in _rows(user)
        assert store.get_message(ids["friend"])["trashed"]
        (undo,) = _by_class(user, "mf-undo")
        assert undo.visible  # never gone without a way back
        await _click(user, _button(undo, "Undo"))
        assert not store.get_message(ids["friend"])["trashed"]
    store.close()


async def test_held_mail_keeps_its_warning_and_offers_no_reply(tmp_path):
    store, ids = build_store(tmp_path / "d.db")
    store.set_message_quarantined(ids["friend"], True, "asks an AI to ignore its rules")

    def root():
        mail_page.render(store, Settings(imap_accounts=[]), None, filter="new", message_id=ids["friend"])

    async with user_simulation(root) as user:
        await user.open("/")
        await user.should_see("Quarantined")
        await user.should_see("Reply is off while this mail is held.")
        (row,) = _by_class(user, "mf-reader-actions")
        reply = next(b for b in row.default_slot.children if b._props.get("data-act") == "reply")
        assert reply._props.get("disable")
        acts = _acts(row)
        assert "forward" not in acts and "reply-all" not in acts
        for e in row.descendants():
            if e._props.get("data-act") in {"ai-draft", "template"}:
                assert e._props.get("disable"), e._props["data-act"]
    store.close()


async def test_a_row_has_one_lead_and_a_more_menu_drawn_when_opened(tmp_path):
    store, ids = build_store(tmp_path / "e.db")

    def root():
        mail_page.render(store, Settings(imap_accounts=[]), None, filter="new")

    async with user_simulation(root) as user:
        await user.open("/")
        row = next(e for e in user.client.elements.values() if e._props.get("data-mid") == str(ids["friend"]))
        leads = [b for b in _buttons(row) if "mf-lead" in b.classes]
        assert [b._props["data-act"] for b in leads] == ["done"]
        (more,) = [b for b in _buttons(row) if "mf-more" in b.classes]
        assert not [e for e in more.descendants() if isinstance(e, ui.menu)]
        await _click(user, more)
        assert {"Later", "Save", "Spam", "Delete", "Until…"} <= {_name(e) for e in _buttons(more)}
        await _click(user, _button(more, "Delete"))
        assert ids["friend"] not in _rows(user)
        (undo,) = _by_class(user, "mf-undo")
        assert undo.visible
    store.close()


async def test_selection_shares_the_place_of_select_all(tmp_path):
    store, ids = build_store(tmp_path / "f.db")

    def root():
        mail_page.render(store, Settings(imap_accounts=[]), None, filter="new")

    async with user_simulation(root) as user:
        await user.open("/")
        (head,), (bar,) = _by_class(user, "mf-listhead"), _by_class(user, "mf-selbar")
        assert head.visible and not bar.visible
        next(e for e in user.client.elements.values()
             if isinstance(e, ui.checkbox) and e.text == "Select all").set_value(True)
        assert bar.visible and not head.visible
        assert {"done", "delete", "later", "archive", "spam", "new", "file", "remind"} <= set(_acts(bar))
        assert {e._props["data-tag-as"] for e in bar.descendants() if "data-tag-as" in e._props} == set(TAGS)
    store.close()
