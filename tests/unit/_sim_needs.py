"""Page-level tests for S8, run by test_needs.py in a separate process."""

from __future__ import annotations

import re

import pytest
from nicegui import ui
from nicegui.testing import UserInteraction, user_simulation

from mailforge.config import Settings
from mailforge.ui.pages import mail as mail_page

from _triage_data import MAILS, build_store
from test_needs import EN_JA, _with_draft  # noqa: F401  (shared fixtures)

pytestmark = pytest.mark.asyncio


def _html(user):
    return [e.content for e in user.client.elements.values() if isinstance(e, ui.html)]


def _labels(user):
    return [e.text for e in user.client.elements.values() if isinstance(e, ui.label)]


async def test_every_row_has_one_needs_chip_and_a_line(tmp_path):
    store, ids = build_store(tmp_path / "p.db", MAILS + EN_JA)
    settings = Settings(imap_accounts=[])

    def root():
        mail_page.render(store, settings, None, filter="new")

    async with user_simulation(root) as user:
        await user.open("/")
        chips = [c for c in _html(user) if "data-needs-chip" in c]
        visible = len(store.list_received(limit=300, triage_state="new"))
        assert len(chips) == visible and visible >= 8
        kinds = {re.search(r'data-needs-chip="(\w+)"', c).group(1) for c in chips}
        assert {"pay", "file", "junk", "reply"} <= kinds
        lines = [e for e in user.client.elements.values()
                 if isinstance(e, ui.label) and "mf-line" in e.classes]
        assert len(lines) == visible and all(line.text.strip() for line in lines)
        texts = [line.text for line in lines]
        assert any(t.startswith("Invoice") and "due 15 Jan" in t for t in texts)  # a bill shows amount and due date
        assert any("¥" in t or "円" in t or "JPY" in t for t in texts)
        await user.should_see("Draft ready")  # the chip row is present even with none ready (count 0)
    store.close()


async def test_pay_filter_shows_only_bills(tmp_path):
    store, ids = build_store(tmp_path / "f.db", MAILS + EN_JA)
    settings = Settings(imap_accounts=[])

    def root():
        mail_page.render(store, settings, None, filter="new", needs="pay")

    async with user_simulation(root) as user:
        await user.open("/")
        chips = [re.search(r'data-needs-chip="(\w+)"', c).group(1) for c in _html(user) if "data-needs-chip" in c]
        assert chips and set(chips) == {"pay"} and len(chips) == 2
    store.close()


async def test_draft_ready_chip_opens_editor(tmp_path):
    store, ids = build_store(tmp_path / "d.db", MAILS + EN_JA)
    _with_draft(store, ids["ask_en"], "DRAFT")
    settings = Settings(imap_accounts=[])

    def root():
        mail_page.render(store, settings, None, filter="new")

    async with user_simulation(root) as user:
        await user.open("/")
        ready = [e for e in user.client.elements.values()
                 if isinstance(e, ui.link) and "mf-chip--draft" in e.classes]
        assert len(ready) == 1  # only the mail with a ready draft
        assert ready[0]._props["href"] == f"/mail/{ids['ask_en']}?draft=open"
    assert mail_page.draft_open_target(store, ids["ask_en"]) == f"/mail/{ids['ask_en']}?draft=open"  # and that link lands in the editor
    store.close()


async def test_reader_lets_the_person_change_the_label(tmp_path):
    store, ids = build_store(tmp_path / "r.db", MAILS + EN_JA)
    settings = Settings(imap_accounts=[])
    mid = ids["note_en"]

    def root():
        mail_page.render(store, settings, None, filter="new", message_id=mid)

    async with user_simulation(root) as user:
        await user.open("/")
        pick = next(e for e in user.client.elements.values() if e._props.get("data-needs-pick") == "pay")
        UserInteraction(user, {pick}, None).click()
        row = store.conn.execute("SELECT needs, needs_source FROM messages WHERE id=?", (mid,)).fetchone()
        assert (row["needs"], row["needs_source"]) == ("pay", "user")
    store.close()
