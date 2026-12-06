"""Inbox and reader side of agents (S6), run in its own process by test_agents_settings_ui.py."""

from __future__ import annotations

import pytest
from _triage_data import build_store
from nicegui import events, ui
from nicegui.testing import user_simulation

from mailforge.agents import store as astore
from mailforge.agents.owner import owner_undo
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


def _many_agent_done(store, ids, agent_id="sorter"):
    """One agent action covering far more than 1000 messages (the id cap of the write paths)."""
    astore.add_agent(store, agent_id, "Sorter")
    before, after = [], []
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        before += store.snapshot(chunk)
        store.set_triage_state(chunk, "done")
        after += store.snapshot(chunk)
    return astore.record_action(store, agent_id=agent_id, key_id="k", op="state", capability="change_state",
                                mailbox="main", message_ids=ids, outcome="ok", before=before, after=after,
                                undo_ref="ui_action:1")


async def test_inbox_and_filter_view_render_with_over_1000_agent_changes(tmp_path):
    from _triage_data import MAILS

    mails = [("m%d" % n, "a%d@x.example" % n, "A", "Bulk %d" % n, "body", 1, [], 0) for n in range(1100)]
    store, ids = build_store(tmp_path / "big.db", mails=mails + list(MAILS))
    settings = Settings(imap_accounts=[])
    moved = [ids["m%d" % n] for n in range(1100)]
    _agent_done_many = _many_agent_done(store, moved)
    assert len(astore.moved_out_of_new(store)) == 1100 and _agent_done_many
    async with user_simulation(lambda: mail_page.render(store, settings, None, filter="new")) as user:
        await user.open("/")
        html = " ".join(str(getattr(e, "content", "")) for e in user.client.elements.values())
        assert "Changed by agents" in " ".join(_texts(user))
        assert '<span class="mf-count">1100</span>' in html
    async with user_simulation(lambda: mail_page.render(store, settings, None, filter="agents")) as user:
        await user.open("/")
        html = " ".join(str(getattr(e, "content", "")) for e in user.client.elements.values())
        assert html.count('data-agent-chip="1"') == 300  # one page, newest first
    store.close()


async def test_undo_from_the_reader_puts_the_mail_back_in_new_and_reopening_does_not_move_it(tmp_path):
    store, ids = build_store(tmp_path / "ru.db")
    settings = Settings(imap_accounts=[])
    mid = ids["friend"]
    _agent_done(store, mid)
    reader = lambda: mail_page.render(store, settings, None, filter="done", message_id=mid)  # noqa: E731
    async with user_simulation(reader) as user:
        await user.open("/")
        btn = next(e for e in user.client.elements.values()
                   if isinstance(e, ui.button) and e.text == "Undo" and "mf-act" in e.classes)
        events.handle_event(next(iter(btn._event_listeners.values())).handler,
                            events.GenericEventArguments(sender=btn, client=btn.client, args={}))
    assert store.get_message(mid)["triage_state"] == "new" and not store.get_message(mid)["seen"]
    # the browser reloads the page after the undo: that open must not turn New into Later again
    async with user_simulation(reader) as user:
        await user.open("/")
    assert store.get_message(mid)["triage_state"] == "new" and not store.get_message(mid)["seen"]
    # a later, ordinary open still moves it to Later (the rule itself is unchanged)
    from mailforge.ui import agent_history
    agent_history._RESTORED.clear()
    async with user_simulation(reader) as user:
        await user.open("/")
    assert store.get_message(mid)["triage_state"] == "later"
    store.close()
