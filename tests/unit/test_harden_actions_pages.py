"""Page-level tests, run by test_harden_actions_ui.py in their own process (NiceGUI's user
simulation resets global state other tests build on). Skipped when collected directly."""

from __future__ import annotations

import asyncio
import os

import pytest

if os.environ.get("MAILFORGE_PAGE_TESTS") != "1":
    pytest.skip("run by test_harden_actions_ui.py", allow_module_level=True)

from nicegui import events, ui
from nicegui.testing import UserInteraction, user_simulation

from mailforge.agents.gate import call
from mailforge.db.store import open_store
from mailforge.db.triage_store import MoveInProgress
from mailforge.triage import actions as A
from mailforge.ui.pages import drafts as drafts_page
from mailforge.ui.pages import mail as mail_page
from mailforge.ui.pages import spam as spam_page

from _agentkit import _registry_and_limits  # noqa: F401
from _agentkit import agent, inbound, settings

pytestmark = pytest.mark.asyncio


@pytest.fixture
def store(tmp_path):
    with open_store(tmp_path / "p.db") as s:
        yield s


def _all(user, kind):
    return [e for e in user.client.elements.values() if isinstance(e, kind)]


async def _click(user, text, *, last=False):
    found = [b for b in _all(user, ui.button) if b.text == text]
    assert found, (text, [b.text for b in _all(user, ui.button)])
    UserInteraction(user, {found[-1 if last else 0]}, None).click()
    for _ in range(10):
        await asyncio.sleep(0)


def _yes(user):
    """The confirm dialog's button, or None when nothing asked."""
    found = [b for b in _all(user, ui.button) if b._props.get("data-testid") == "ask-first-yes"]
    return found[-1] if found else None


async def _confirm(user):
    UserInteraction(user, {_yes(user)}, None).click()
    for _ in range(10):
        await asyncio.sleep(0)


@pytest.mark.parametrize("reason", [
    "x style=position:fixed;inset:0 onmouseover=location=/javascript:alert%281%29/.source \\",
    "x a=[b(1)] \\",  # crashed the page
    'plain "quoted" & <b>',
])
async def test_an_agents_tag_reason_is_only_ever_a_tooltip(store, reason):
    s = settings()
    mid = inbound(store)
    key = agent(store, grants={"sales": ["tag"]})
    call(store, s, key, "tag", "sales", {"ids": [mid], "add": ["receipt"], "reason": reason})

    async with user_simulation(lambda: mail_page.render_detail(store, s, mid)) as user:
        await user.open("/")
        chip = next(e for e in user.client.elements.values()
                    if e.tag == "span" and "mf-chip" in e.classes)
        assert dict(chip._props) == {"title": reason}


async def test_release_from_quarantine_asks_first(store):
    mid = inbound(store, quarantined=1)
    async with user_simulation(lambda: mail_page.render_detail(store, settings(), mid)) as user:
        await user.open("/")
        await _click(user, "Release")
        assert store.is_quarantined(mid) and _yes(user) is not None
        await _confirm(user)
        assert not store.is_quarantined(mid)


@pytest.mark.parametrize("button, status", [
    ("Spam & learn", "SPAM"), ("Mark as content & learn", "CONTENT"),
])
async def test_teaching_a_rule_from_the_reader_asks_first(store, button, status):
    mid = inbound(store, status="POTENTIAL_SPAM")
    async with user_simulation(lambda: mail_page.render_detail(store, settings(), mid)) as user:
        await user.open("/")
        await _click(user, button)
        assert store.screening_examples("main") == [] and _yes(user) is not None
        await _confirm(user)
        assert store.get_message(mid)["screening_status"] == status
        assert len(store.screening_examples("main")) == 1


async def test_teaching_rules_from_the_spam_page_asks_first(store):
    mid = inbound(store, status="POTENTIAL_SPAM")
    async with user_simulation(lambda: spam_page.render(store, settings())) as user:
        await user.open("/")
        next(b for b in _all(user, ui.checkbox) if b.text == "Select all").set_value(True)
        await _click(user, "Mark as spam & learn")
        assert store.screening_examples("main") == [] and _yes(user) is not None
        await _confirm(user)
        assert store.get_message(mid)["screening_status"] == "SPAM"


async def test_deleting_a_saved_draft_asks_first(store):
    did = store.create_manual_draft("sales@example.test", "b@example.test", "s", "text")
    async with user_simulation(lambda: drafts_page.render(store, settings())) as user:
        await user.open("/")
        button = next(b for b in _all(user, ui.button) if "draft-delete" in b._markers)
        for listener in [h for h in button._event_listeners.values() if h.type == "click"]:
            with button:
                events.handle_event(listener.handler, events.GenericEventArguments(
                    sender=button, client=button.client, args=None))
        assert store.get_manual_draft(did) is not None and _yes(user) is not None
        await _confirm(user)
        assert store.get_manual_draft(did) is None


async def test_discarding_a_reply_draft_asks_first(store):
    mid = inbound(store)
    did = store.create_draft(mid, "t", "customer@example.test", "Re", "text", "DRAFT")
    async with user_simulation(lambda: mail_page.render_detail(store, settings(), mid)) as user:
        await user.open("/")
        await _click(user, "Discard draft")
        assert store.get_draft(did)["state"] == "DRAFT" and _yes(user) is not None
        await _confirm(user)
        assert store.get_draft(did)["state"] == "REJECTED"


async def test_undo_stays_on_offer_while_a_move_runs_and_ends_with_the_bar(store, monkeypatch):
    from mailforge.ui import triage_view as TV

    mid = inbound(store)
    bars = []
    real = TV.UndoBar.__init__

    def spy(self, on_undo):
        real(self, on_undo)
        bars.append(self)

    monkeypatch.setattr(TV.UndoBar, "__init__", spy)
    async with user_simulation(lambda: mail_page.render(store, settings(), filter="new")) as user:
        await user.open("/")
        await _click(user, "Later", last=True)  # the row's, not the tab
        aid = bars[0].action_id
        assert aid and bars[0].el.visible

        def running(*_a):
            raise MoveInProgress("running")

        with monkeypatch.context() as m:
            m.setattr(A, "undo", running)
            await _click(user, "Undo")
        assert bars[0].action_id == aid and bars[0].el.visible  # still there to press again
        with user.client:
            bars[0].hide()
        assert bars[0].action_id == 0  # the z key has nothing left to undo
        assert store.get_message(mid)["triage_state"] == "later"
