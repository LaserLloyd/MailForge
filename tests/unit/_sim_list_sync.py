"""Page-level tests for "what I did shows in the list I return to", run by
test_list_sync.py in a separate process (NiceGUI's user simulation resets
global state other tests build on).

The owner's report (2026-12-07): "I click delete and it doesn't go away when
I'm back in the inbox". A list page is drawn once; these tests pin that every
list follows the store: after an action anywhere on the page (row, reader,
selection bar, Undo) and when the person comes back to a page left open while
the mail changed elsewhere (another tab, window or the DisPatch frame).
"""

from __future__ import annotations

import asyncio
import re

import pytest
from nicegui import ui
from nicegui.events import GenericEventArguments
from nicegui.testing import UserInteraction, user_simulation

from mailforge.config import Settings
from mailforge.triage import actions as A
from mailforge.ui.pages import mail as mail_page
from mailforge.ui.pages import spam as spam_page
from mailforge.ui.pages import taxes as taxes_page

from _triage_data import build_store

pytestmark = pytest.mark.asyncio

#: what the browser sends on a return (mailforge.ui.freshness.EVENT; spelled out so
#: these tests also run, and fail for the right reason, against code without it)
RETURN_EVENT = "mf_return"


# ------------------------------------------------------------------ helpers
def _rows(user) -> list[int]:
    """Message ids of the rows on the page, in order."""
    out = []
    for e in user.client.elements.values():
        if "bb-row" in e.classes and "data-mid" in e._props:
            out.append(int(e._props["data-mid"]))
    return out


def _pane(user):
    return next(e for e in user.client.elements.values() if "bb-mail-pane" in e.classes)


def _buttons(container) -> list:
    """Buttons, and the entries of the menus inside ``container`` (the reader's More menu)."""
    return [e for e in container.descendants() if isinstance(e, ui.button | ui.menu_item)]


def _name(b) -> str:
    """What the person reads on a button or a menu entry."""
    words = [e.text for e in b.descendants() if isinstance(e, ui.label) and "mf-legend" not in e.classes]
    return getattr(b, "text", "") or (words[0] if words else "")


def _button(container, text: str):
    found = [b for b in _buttons(container) if _name(b) == text]
    assert found, f"no {text!r} button; have {[_name(b) for b in _buttons(container)]}"
    return found[0]


async def _settle() -> None:
    # Refreshes run as background tasks (NiceGUI 3.18+): let them finish.
    for _ in range(10):
        await asyncio.sleep(0)


async def _click(user, element) -> None:
    UserInteraction(user, {element}, None).click()
    await _settle()


def _tab_counts(user) -> dict[str, str]:
    """{"New": "3", "Later": "1", ...} from the view tabs and the needs chips."""
    out = {}
    for e in user.client.elements.values():
        if isinstance(e, ui.button) and "mf-tab" in e.classes:
            labels = [c.text for c in e.descendants() if isinstance(c, ui.label)]
            counts = [c.content for c in e.descendants()
                      if isinstance(c, ui.html) and "mf-count" in c.content]
            if labels and counts:
                out[labels[0]] = re.sub(r"<[^>]+>", "", counts[0]).strip()
    return out


def _html(user) -> list[str]:
    return [e.content for e in user.client.elements.values() if isinstance(e, ui.html)]


async def _return(user) -> None:
    """What the browser sends when the person comes back to the tab or window."""
    listeners = [li for li in user.client.layout._event_listeners.values()
                 if li.type == RETURN_EVENT]
    assert listeners, "the page does not re-check itself on return"
    for li in listeners:
        li.handler(GenericEventArguments(sender=user.client.layout, client=user.client, args={}))
    await _settle()


def _later(store, *ids) -> None:
    store.set_triage_state(list(ids), "later")
    store.conn.commit()


# ------------------------------------------------------------------ the report
async def test_mail_deleted_elsewhere_leaves_the_list_on_return(tmp_path):
    """The inbox is open in one tab; the mail is deleted in another (or in the
    DisPatch frame). Coming back, the row and the counts are gone."""
    store, ids = build_store(tmp_path / "a.db")
    settings = Settings(imap_accounts=[])
    gone = ids["newsletter"]

    def root():
        mail_page.render(store, settings, None, filter="new")

    async with user_simulation(root) as user:
        await user.open("/")
        assert gone in _rows(user)
        new_before = int(_tab_counts(user)["New"])
        A.apply(store, "delete", [gone])  # the other tab
        assert gone in _rows(user)  # nothing pushes it: the page is as it was drawn
        await _return(user)
        assert gone not in _rows(user)
        assert int(_tab_counts(user)["New"]) == new_before - 1
    store.close()


async def test_return_without_changes_does_not_redraw(tmp_path):
    store, ids = build_store(tmp_path / "q.db")
    settings = Settings(imap_accounts=[])

    def root():
        mail_page.render(store, settings, None, filter="new")

    async with user_simulation(root) as user:
        await user.open("/")
        first = [e for e in user.client.elements.values() if "bb-row" in e.classes]
        await _return(user)
        again = [e for e in user.client.elements.values() if "bb-row" in e.classes]
        assert [e.id for e in first] == [e.id for e in again]  # same elements: not redrawn
    store.close()


async def test_new_mail_and_undo_elsewhere_appear_on_return(tmp_path):
    store, ids = build_store(tmp_path / "u.db")
    settings = Settings(imap_accounts=[])
    mid = ids["friend"]
    res = A.apply(store, "delete", [mid])

    def root():
        mail_page.render(store, settings, None, filter="new")

    async with user_simulation(root) as user:
        await user.open("/")
        assert mid not in _rows(user)
        A.undo(store, res.action_id)  # restored in another window
        await _return(user)
        assert mid in _rows(user)
    store.close()


# ------------------------------------------------------------------ reader actions
async def test_delete_from_reader_updates_counts(tmp_path):
    store, ids = build_store(tmp_path / "b.db")
    settings = Settings(imap_accounts=[])
    a, b = ids["newsletter"], ids["friend"]
    _later(store, a, b)

    def root():
        mail_page.render(store, settings, None, filter="later", message_id=a)

    async with user_simulation(root) as user:
        await user.open("/")
        later = int(_tab_counts(user)["Later"])
        await _click(user, _button(_pane(user), "Delete"))
        assert a not in _rows(user) and b in _rows(user)
        assert int(_tab_counts(user)["Later"]) == later - 1  # the count follows, no reload
        assert int(store.get_message(a)["trashed"]) == 1
    store.close()


async def test_done_in_all_view_redraws_row_and_reader(tmp_path):
    """The mail stays in All: its reader must offer Later (not Done again) and
    its row must lose the New dot."""
    store, ids = build_store(tmp_path / "c.db")
    settings = Settings(imap_accounts=[])
    mid = ids["invoice"]

    def root():
        mail_page.render(store, settings, None, filter="all", message_id=mid)

    async with user_simulation(root) as user:
        await user.open("/")
        await _click(user, _button(_pane(user), "Done"))
        assert mid in _rows(user)
        texts = [_name(b) for b in _buttons(_pane(user))]
        assert "Later" in texts and "Done" not in texts
        assert _tab_counts(user)["Done"] == "1"
        assert "mf-dot--off" in next(
            e for e in user.client.elements.values()
            if "mf-dot" in e.classes and e.parent_slot.parent.parent_slot.parent._props.get(
                "data-mid") == str(mid)).classes
    store.close()


async def test_delete_in_search_shows_in_trash_and_offers_restore(tmp_path):
    """Search spans every place, so the row stays: it must say it is in Trash,
    and the reader must offer Restore, which must work."""
    store, ids = build_store(tmp_path / "d.db")
    settings = Settings(imap_accounts=[])
    mid = ids["newsletter"]

    def root():
        mail_page.render(store, settings, None, q="gardening", message_id=mid)

    async with user_simulation(root) as user:
        await user.open("/")
        assert mid in _rows(user)
        assert not any('data-place="In Trash"' in h for h in _html(user))
        await _click(user, _button(_pane(user), "Delete"))
        assert any('data-place="In Trash"' in h for h in _html(user))
        texts = [_name(b) for b in _buttons(_pane(user))]
        assert "Restore" in texts and "Delete" not in texts
        await _click(user, _button(_pane(user), "Restore"))
    assert int(store.get_message(mid)["trashed"]) == 0
    store.close()


async def test_needs_change_in_reader_leaves_filtered_view_and_keeps_reading(tmp_path):
    store, ids = build_store(tmp_path / "e.db")
    settings = Settings(imap_accounts=[])
    mid = ids["invoice"]
    _later(store, mid)
    assert store.get_message(mid)["needs"] == "pay"

    def root():
        mail_page.render(store, settings, None, filter="later", needs="pay", message_id=mid)

    async with user_simulation(root) as user:
        await user.open("/")
        assert mid in _rows(user)
        bar = next(e for e in user.client.elements.values()
                   if e._props.get("data-reader-needs") == "1")
        await _click(user, _button(bar, "Reply"))
        assert mid not in _rows(user)  # no longer a bill: not in the Pay filter
        assert any(_name(b) == "Delete" for b in _buttons(_pane(user)))  # still reading it
    store.close()


async def test_tag_removed_in_reader_leaves_tag_view(tmp_path):
    store, ids = build_store(tmp_path / "f.db")
    settings = Settings(imap_accounts=[])
    mid = ids["receipt_coffee"]

    def root():
        mail_page.render(store, settings, None, filter="all", tag="t:receipt", message_id=mid)

    async with user_simulation(root) as user:
        await user.open("/")
        assert mid in _rows(user)
        chip = next(e for e in _pane(user).descendants()
                    if "mf-chip" in e.classes and any(
                        isinstance(c, ui.label) and c.text == "Receipt" for c in e.descendants()))
        close = next(c for c in chip.descendants() if isinstance(c, ui.button))
        await _click(user, close)
        assert mid not in _rows(user)
        assert any(_name(b) == "Delete" for b in _buttons(_pane(user)))  # still reading it
    store.close()


async def test_spam_from_reader_has_undo_that_brings_the_row_back(tmp_path):
    store, ids = build_store(tmp_path / "g.db")
    settings = Settings(imap_accounts=[])
    a, b = ids["spammy"], ids["friend"]
    _later(store, a, b)

    def root():
        mail_page.render(store, settings, None, filter="later", message_id=a)

    async with user_simulation(root) as user:
        await user.open("/")
        later = int(_tab_counts(user)["Later"])
        await _click(user, _button(_pane(user), "Spam"))
        assert a not in _rows(user)
        assert int(_tab_counts(user)["Later"]) == later - 1
        bar = next(e for e in user.client.elements.values() if "mf-undo" in e.classes)
        assert bar.visible  # Spam is undoable like every other pick
        await _click(user, _button(bar, "Undo"))
        assert a in _rows(user)  # back at once, no reload
        assert int(_tab_counts(user)["Later"]) == later
    assert store.get_message(a)["screening_status"] != "SPAM"
    store.close()


async def test_undo_of_row_delete_brings_row_back_at_once(tmp_path):
    store, ids = build_store(tmp_path / "h.db")
    settings = Settings(imap_accounts=[])
    a = ids["friend"]

    def root():
        mail_page.render(store, settings, None, filter="new")

    async with user_simulation(root) as user:
        await user.open("/")
        n = int(_tab_counts(user)["New"])
        row = next(e for e in user.client.elements.values() if e._props.get("data-mid") == str(a))
        await _click(user, _button(row, "Delete"))
        assert a not in _rows(user) and int(_tab_counts(user)["New"]) == n - 1
        bar = next(e for e in user.client.elements.values() if "mf-undo" in e.classes)
        await _click(user, _button(bar, "Undo"))
        assert a in _rows(user) and int(_tab_counts(user)["New"]) == n
    store.close()


async def test_mark_new_from_reader_puts_row_into_new_view(tmp_path):
    store, ids = build_store(tmp_path / "i.db")
    settings = Settings(imap_accounts=[])
    mid = ids["friend"]

    def root():
        mail_page.render(store, settings, None, filter="new", message_id=mid)

    async with user_simulation(root) as user:
        await user.open("/")
        assert mid not in _rows(user)  # opening it moved it to Later
        await _click(user, _button(_pane(user), "Mark new"))
        assert mid in _rows(user)
    store.close()


async def test_mailbox_switcher_counts_agree_with_the_tabs_when_a_mail_opens(tmp_path, monkeypatch):
    store, ids = build_store(tmp_path / "j.db")
    monkeypatch.setattr(mail_page, "_account_options", lambda _s: ["main", "second"])
    store.upsert_account("second", "imap", "imap.example", 993, "two@example.com", "main")
    settings = Settings(imap_accounts=[])
    mid = ids["friend"]

    def root():
        mail_page.render(store, settings, None, filter="new", message_id=mid)

    async with user_simulation(root) as user:
        await user.open("/")
        select = next(e for e in user.client.elements.values() if isinstance(e, ui.select))
        new_tab = int(_tab_counts(user)["New"])
        assert f"({new_tab} new)" in str(select.options), (new_tab, select.options)
    store.close()


# ------------------------------------------------------------------ other pages
async def test_spam_page_follows_changes_made_in_another_tab(tmp_path):
    store, ids = build_store(tmp_path / "k.db")
    settings = Settings(imap_accounts=[])
    mid = ids["spammy"]

    def root():
        spam_page.render(store, settings)

    async with user_simulation(root) as user:
        await user.open("/")
        await user.should_not_see("50% off receipt printers")
        store.record_screening_feedback(mid, "SPAM", learn_similar=False, note="t")
        store.conn.commit()
        await _return(user)
        await user.should_see("50% off receipt printers")
    store.close()


async def test_taxes_export_leaves_out_mail_deleted_after_the_page_was_drawn(tmp_path):
    store, ids = build_store(tmp_path / "l.db")
    year = int(str(store.get_message(ids["receipt_coffee"])["received_at"])[:4])  # the made-up mail's

    def root():
        taxes_page.render(store, year=year)

    async with user_simulation(root) as user:
        await user.open("/")
        await user.should_see("Your receipt #1234")
        A.apply(store, "delete", [ids["receipt_coffee"]])
        export = next(e for e in user.client.elements.values()
                      if isinstance(e, ui.button) and e.text == "Export CSV")
        await _click(user, export)
        for _ in range(20):
            if user.download.http_responses:
                break
            await asyncio.sleep(0.05)
        csv_text = user.download.http_responses[-1].content.decode("utf-8")
    assert "Order confirmation H-77" in csv_text or "1099" in csv_text  # the export ran
    assert "Your receipt #1234" not in csv_text  # deleted after drawing: left out
    store.close()


async def test_full_page_reader_follows_a_delete_made_elsewhere(tmp_path):
    store, ids = build_store(tmp_path / "m.db")
    settings = Settings(imap_accounts=[])
    mid = ids["friend"]

    def root():
        mail_page.render_detail(store, settings, mid)

    async with user_simulation(root) as user:
        await user.open("/")
        actions = next(e for e in user.client.elements.values() if "mf-actions" in e.classes)
        assert "Delete" in [_name(b) for b in _buttons(actions)]
        A.apply(store, "delete", [mid])
        await _return(user)
        actions = next(e for e in user.client.elements.values() if "mf-actions" in e.classes)
        assert "Restore" in [_name(b) for b in _buttons(actions)]
    store.close()
