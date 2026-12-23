"""Page tests for Today, opening mail in place and moving on after an action; run by
test_today_page.py in a separate process (NiceGUI's user simulation resets global state)."""

from __future__ import annotations

import pytest
from nicegui import ui
from nicegui.testing import user_simulation

from mailforge.config import Settings
from mailforge.mail.sync_state import registry
from mailforge.ui import triage_view as TV
from mailforge.ui.pages import mail as mail_page

from _sim_list_sync import _button, _click, _pane, _rows, _settle, _tab_counts
from _triage_data import build_store

pytestmark = pytest.mark.asyncio


def _page(tmp_path, *, view="now", **tagging):
    store, ids = build_store(tmp_path / "a.db")
    settings = Settings(imap_accounts=[], tagging=tagging) if tagging else Settings(imap_accounts=[])
    return store, ids, lambda: mail_page.render(store, settings, None, filter=view)


def _row(user, mid):
    return next(e for e in user.client.elements.values()
                if "bb-row" in e.classes and e._props.get("data-mid") == str(mid))


def _texts(user):
    return [e.text for e in user.client.elements.values() if isinstance(e, ui.label)]


def _title(user):
    return next(e.text for e in _pane(user).descendants() if "bb-subject--full" in e.classes)


async def test_today_puts_needs_first_and_folds_newsletters(tmp_path):
    store, ids, root = _page(tmp_path)
    async with user_simulation(root) as user:
        await user.open("/")
        shown = _rows(user)
        assert shown[0] == ids["friend"] or shown[0] == ids["invoice"]
        assert {ids["friend"]} <= set(shown) and ids["newsletter"] not in shown
        assert any(t.startswith("Needs you (") for t in _texts(user))
        fold = next(e for e in user.client.elements.values() if "mf-fold" in e.classes)
        await _click(user, _button(fold, "Show"))
        assert ids["newsletter"] in _rows(user)
        fold = next(e for e in user.client.elements.values() if "mf-fold" in e.classes)
        await _click(user, _button(fold, "All done"))
        assert ids["newsletter"] not in _rows(user)
        assert store.get_message(ids["newsletter"])["triage_state"] == "done"
        assert store.get_message(ids["friend"])["triage_state"] == "new"


async def test_a_mail_opens_in_place_keeps_its_row_and_counts_as_read(tmp_path):
    store, ids, root = _page(tmp_path, view="new")
    async with user_simulation(root) as user:
        await user.open("/")
        client, before = user.client, int(_tab_counts(user)["New"])
        mid = _rows(user)[1]
        await _click(user, _row(user, mid))
        assert user.client is client  # no page load
        assert store.get_message(mid)["triage_state"] == "later" and mid in _rows(user)
        assert int(_tab_counts(user)["New"]) == before - 1
        assert _title(user) == store.get_message(mid)["subject"]


async def test_done_opens_the_next_mail_which_stays_new_until_it_was_really_seen(tmp_path, monkeypatch):
    monkeypatch.setattr(TV, "DWELL_S", 0.3)
    store, ids, root = _page(tmp_path, view="new")
    async with user_simulation(root) as user:
        await user.open("/")
        first, second = _rows(user)[:2]
        await _click(user, _row(user, first))
        await _click(user, _button(_pane(user), "Done"))
        assert _title(user) == store.get_message(second)["subject"]
        assert store.get_message(second)["triage_state"] == "new"  # nobody has read it yet
        import asyncio

        await asyncio.sleep(0.6)
        await _settle()
        assert store.get_message(second)["triage_state"] == "later"


async def test_undo_goes_back_to_the_mail_it_was_about(tmp_path):
    store, ids, root = _page(tmp_path, view="new")
    async with user_simulation(root) as user:
        await user.open("/")
        first, second = _rows(user)[:2]
        await _click(user, _row(user, first))
        await _click(user, _button(_pane(user), "Delete"))
        assert store.get_message(first)["trashed"] == 1 and _title(user) == store.get_message(second)["subject"]
        bar = next(e for e in user.client.elements.values() if "mf-undo" in e.classes)
        await _click(user, _button(bar, "Undo"))
        assert store.get_message(first)["trashed"] == 0
        assert store.get_message(second)["triage_state"] == "new"


async def test_the_owner_can_choose_to_go_back_to_the_list_instead(tmp_path):
    store, ids, root = _page(tmp_path, view="new", after_action="list")
    async with user_simulation(root) as user:
        await user.open("/")
        first = _rows(user)[0]
        await _click(user, _row(user, first))
        await _click(user, _button(_pane(user), "Done"))
        assert "Select a message to read" in _texts(user)


async def test_a_hostile_sender_address_stays_text(tmp_path):
    """A header is attacker text: it must not become an attribute or script on the Newsletters page."""
    from mailforge.ui.pages import senders as senders_page

    from test_today import _add

    bad = '"n :title=alert(1) onclick=x x={a}"@e.example\\'
    store, ids = build_store(tmp_path / "a.db")
    for i in range(2):
        _add(store, f"bad{i}", bad, "Weekly tips", "Prune.", days=i, bulk=True)
    async with user_simulation(lambda: senders_page.render(store)) as user:
        await user.open("/")
        cards = [e for e in user.client.elements.values() if "mf-sender" in e.classes]
        assert bad.lower() in [c._props["data-sender"] for c in cards]
        assert all(set(c._props) <= {"data-sender"} for c in cards)


async def test_tag_chips_stay_on_rows_outside_today(tmp_path):
    store, ids, root = _page(tmp_path, view="new")
    async with user_simulation(root) as user:
        await user.open("/")
        row = _row(user, ids["friend"])
        shown = " ".join(e.content for e in row.descendants() if isinstance(e, ui.html))
        assert ">Reply<" in shown and ">People<" in shown


async def test_a_mailbox_in_trouble_is_said_above_the_list_in_words(tmp_path):
    store, ids, root = _page(tmp_path)
    registry.update("work", state="backoff", last_error="_ssl.c:1015: The handshake operation timed out")
    try:
        async with user_simulation(root) as user:
            await user.open("/")
            said = [t for t in _texts(user) if t.startswith("work:")]
            assert said and "cannot be reached" in said[0] and "ssl" not in said[0]
    finally:
        registry.unregister("work")


# ------------------------------------------------------------------ reply all, forward
def _own():
    return Settings(imap_accounts=[{"name": "main", "host": "imap.example", "username": "me@example.com"}])


def _values(user):
    return {e._props.get("label"): e.value for e in user.client.elements.values() if isinstance(e, ui.input)}


async def test_the_reader_offers_reply_all_and_forward_and_neither_for_held_mail(tmp_path):
    store, ids = build_store(tmp_path / "a.db")
    store.conn.execute("UPDATE messages SET cc_addrs='bo@x.example' WHERE id=?", (ids["friend"],))
    store.conn.execute("UPDATE messages SET screening_status='POTENTIAL_ISSUE' WHERE id=?", (ids["invoice"],))
    store.conn.commit()

    def marks(user):
        return {e._props.get("data-testid") for e in user.client.elements.values()}

    for key, there in (("friend", True), ("invoice", False)):
        async with user_simulation(lambda k=key: mail_page.render_detail(store, _own(), ids[k])) as user:
            await user.open("/")
            assert ("reader-forward" in marks(user), "reader-reply-all" in marks(user)) == (there, there)


async def test_a_forward_starts_with_nobody_in_to_and_names_what_stays_behind(tmp_path):
    from mailforge.ui.pages import compose

    store, ids = build_store(tmp_path / "a.db")
    async with user_simulation(lambda: compose.render(store, _own(), forward=ids["invoice"])) as user:
        await user.open("/")
        assert _values(user)["To"] == "" and _values(user)["Subject"] == "Fwd: Invoice INV-9"
        assert any("Only the text is forwarded" in t and "INV-9.pdf" in t for t in _texts(user))
        body = next(e.value for e in user.client.elements.values() if isinstance(e, ui.textarea))
        assert "Forwarded message" in body and "Amount due: $300.00" in body
    store.conn.execute("UPDATE messages SET screening_status='POTENTIAL_ISSUE' WHERE id=?", (ids["invoice"],))
    store.conn.commit()
    async with user_simulation(lambda: compose.render(store, _own(), forward=ids["invoice"])) as user:
        await user.open("/")
        assert _values(user)["Subject"] == ""


async def test_with_the_editor_open_there_is_one_way_to_answer(tmp_path):
    store, ids = build_store(tmp_path / "a.db")
    for draft in (False, True):
        if draft:
            assert mail_page.start_reply_draft(store, _own(), store.get_message(ids["friend"]))
        async with user_simulation(lambda: mail_page.render_detail(store, _own(), ids["friend"])) as user:
            await user.open("/")
            reply = next(e for e in user.client.elements.values() if e._props.get("data-testid") == "reader-reply")
            assert reply.visible is not draft
