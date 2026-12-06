"""Inbox and reader side of agents (S6), run in its own process by test_agents_settings_ui.py."""

from __future__ import annotations

import pytest
from _triage_data import build_store
from nicegui import events, ui
from nicegui.testing import user_simulation

from mailforge.agents import store as astore
from mailforge.agents.gate import owner_undo
from mailforge.config import Settings
from mailforge.ui.pages import mail as mail_page

pytestmark = pytest.mark.asyncio


def _agent_done(store, mid, agent_id="sorter"):
    """What the gate records for an agent's 'Done': a ui action plus its agent_actions row."""
    astore.add_agent(store, agent_id, "Sorter") if astore.get_agent(store, agent_id) is None else None
    before = store.snapshot([mid])
    ua = store.record_action("agent:done", [mid], before, actor=f"agent:{agent_id}")
    store.set_triage_state([mid], "done")
    after = store.snapshot([mid])
    return astore.record_action(store, agent_id=agent_id, key_id="k", op="state", capability="change_state",
                                mailbox="main", message_ids=[mid], outcome="ok", before=before, after=after,
                                undo_ref=f"ui_action:{ua}")


def _texts(user):
    return [getattr(e, "text", "") or getattr(e, "_text", "") or "" for e in user.client.elements.values()]


async def test_changed_by_agents_filter_chip_and_row_chip(tmp_path):
    store, ids = build_store(tmp_path / "i.db")
    settings = Settings(imap_accounts=[])
    for k in ("friend", "invoice", "newsletter"):
        _agent_done(store, ids[k])
    root_new = lambda: mail_page.render(store, settings, None, filter="new")  # noqa: E731
    async with user_simulation(root_new) as user:
        await user.open("/")
        assert any("Changed by agents" in t for t in _texts(user))
        assert any('<span class="mf-count">3</span>' in str(getattr(e, "content", "")) for e in user.client.elements.values())
    root_agents = lambda: mail_page.render(store, settings, None, filter="agents")  # noqa: E731
    async with user_simulation(root_agents) as user:
        await user.open("/")
        html = " ".join(str(getattr(e, "content", "")) for e in user.client.elements.values())
        assert html.count('data-agent-chip="1"') == 3 and "Sorted by Sorter" in html
        subjects = " ".join(_texts(user))
        assert "Lunch on Friday?" in subjects and "Invoice INV-9" in subjects and "Weekly gardening tips" in subjects
        assert "Your receipt #1234" not in subjects  # mail no agent touched is not listed
    store.close()


async def test_no_chip_and_no_tab_without_agent_changes(tmp_path):
    store, ids = build_store(tmp_path / "n.db")
    settings = Settings(imap_accounts=[])
    async with user_simulation(lambda: mail_page.render(store, settings, None, filter="new")) as user:
        await user.open("/")
        assert not any("Changed by agents" in t for t in _texts(user))
    store.close()


async def test_reader_history_line_and_undo(tmp_path):
    store, ids = build_store(tmp_path / "r.db")
    settings = Settings(imap_accounts=[])
    mid = ids["friend"]
    aid = _agent_done(store, mid)
    async with user_simulation(lambda: mail_page.render(store, settings, None, filter="done", message_id=mid)) as user:
        await user.open("/")
        assert any("by Sorter" in t and "Moved between New, Later and Done" in t for t in _texts(user))
        btn = next(e for e in user.client.elements.values()
                   if isinstance(e, ui.button) and e.text == "Undo" and "mf-act" in e.classes
                   and e.parent_slot.parent.classes.__contains__("mf-history-line"))
        events.handle_event(next(iter(btn._event_listeners.values())).handler,
                            events.GenericEventArguments(sender=btn, client=btn.client, args={}))
    # the undo went through the owner path: recorded, mail back in New, a second undo refused
    assert store.get_message(mid)["triage_state"] == "new"
    assert astore.get_action(store, aid)["undone_by"] == "owner"
    from mailforge.agents.ops import OpConflict
    with pytest.raises(OpConflict):
        owner_undo(store, settings, aid)
    store.close()
