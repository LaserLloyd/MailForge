"""Page-level tests of Settings > Agents, run by test_agents_settings_ui.py in their own process
(NiceGUI's user simulation resets NiceGUI's global state)."""

from __future__ import annotations

import pytest
from nicegui import events, ui
from nicegui.testing import user_simulation

from mailforge.agents import store as astore
from mailforge.config import IMAPAccount, Settings, SMTPAccount
from mailforge.db.store import open_store
from mailforge.ui.pages import settings as settings_page
from mailforge.ui.pages.settings import agents as agents_pane
from mailforge.ui.pages.settings._ctx import Ctx

pytestmark = pytest.mark.asyncio


def _settings() -> Settings:
    accts = [IMAPAccount(name=n, host="imap.example", username=f"{n}@example.test", site_id="main",
                         auth_method="password") for n in ("sales", "support")]
    return Settings(imap_accounts=accts, smtp=SMTPAccount(host="smtp.example", username="a@example.test"))


def _by_id(user):
    return {e._props["id"]: e for e in user.client.elements.values() if "id" in e._props}


def fire(el, kind, args):
    hit = False
    for lst in el._event_listeners.values():
        if lst.type == kind:
            events.handle_event(lst.handler, events.GenericEventArguments(sender=el, client=el.client, args=args))
            hit = True
    assert hit, f"{el._props.get('id')} has no {kind} listener"


async def _open(tmp_path, sub="agent", arg="bot", section="agents"):
    store = open_store(tmp_path / "a.db")
    settings = _settings()
    astore.add_agent(store, "bot", "Bot")
    astore.grant(store, "bot", "sales", ["read_list", "tag"], known_mailboxes=["sales", "support"])

    def root():
        settings_page.render_page(section, sub, arg, {}, store, settings, None)

    return store, settings, root


async def test_grid_tick_saves_grant(tmp_path):
    store, settings, root = await _open(tmp_path)
    async with user_simulation(root) as user:
        await user.open("/")
        ids = _by_id(user)
        # sales ticked for tag, support not; the grid has one column per mailbox
        assert ids["grid-bot-tag-c0"]._props["checked"] is True
        assert ids["grid-bot-tag-c1"]._props["checked"] is False
        archive_sales, _archive_support = ids["grid-bot-archive-c0"], ids["grid-bot-archive-c1"]
        fire(archive_sales, "change", {"checked": True})
        assert astore.has_grant(store, "bot", "sales", astore.Capability.ARCHIVE)
        assert not astore.has_grant(store, "bot", "support", astore.Capability.ARCHIVE)  # per mailbox
        fire(archive_sales, "change", {"checked": False})
        assert not astore.has_grant(store, "bot", "sales", astore.Capability.ARCHIVE)
        # the change is in the hash-chained audit log, by the owner
        events_ = [r["event"] for r in store.conn.execute("SELECT event FROM audit_log")]
        assert events_.count("agent_admin") == 2
    store.close()


async def test_tick_beyond_reading_warns_and_reading_does_not(tmp_path):
    store, settings, root = await _open(tmp_path)
    async with user_simulation(root) as user:
        await user.open("/")
        ids = _by_id(user)
        warn = ids["grid-bot-trash-warn"]
        assert warn.text == agents_pane.KEY_WARNING == "Any program that can read this agent's key can then do this."
        assert not warn.visible
        fire(ids["grid-bot-trash-c0"], "change", {"checked": True})
        assert warn.visible
        fire(ids["grid-bot-trash-c0"], "change", {"checked": False})
        assert not warn.visible
        # reading and tagging carry no warning row at all
        for cap in ("read_list", "read_body", "search", "tag", "knowledge_read", "read_settings"):
            assert f"grid-bot-{cap}-warn" not in ids, cap
        for cap in ("change_state", "archive", "file", "mark_spam", "trash", "draft_reply", "draft_new",
                    "draft_edit", "draft_attach", "export", "knowledge_write", "read_attachments", "annotate"):
            assert f"grid-bot-{cap}-warn" in ids, cap
    store.close()


async def test_a_refused_tick_goes_back_with_a_reason(tmp_path, monkeypatch):
    store, settings, root = await _open(tmp_path)

    def boom(*a, **k):
        raise astore.AgentError("this would not save")

    monkeypatch.setattr(astore, "set_tick", boom)
    async with user_simulation(root) as user:
        await user.open("/")
        ids = _by_id(user)
        fire(ids["grid-bot-archive-c0"], "change", {"checked": True})
        assert "Not saved: this would not save" in ids["grid-bot-archive-result"].text
        assert not astore.has_grant(store, "bot", "sales", astore.Capability.ARCHIVE)
        assert not ids["grid-bot-archive-warn"].visible
    store.close()


async def test_nothing_offers_send_and_folder_moves_are_not_tickable(tmp_path):
    store, settings, root = await _open(tmp_path)
    async with user_simulation(root) as user:
        await user.open("/")
        ids = _by_id(user)
        rows = {i.split("grid-bot-")[1] for i in ids if i.startswith("grid-bot-") and i.count("-") == 2
                and not i.endswith(("warn", "result"))}
        assert not any("send" in r or "approve" in r for r in rows), rows
        assert ids["grid-bot-move_folder-c0"]._props.get("disabled") is True
        text = " ".join(str(getattr(e, "text", "") or "") for e in user.client.elements.values()).lower()
        assert "send" not in text.replace("never sends", "").replace("never send", "").replace("you press send", "") \
            .replace("sender", "").replace("send in mailforge", "").replace("sent", "")
    store.close()


async def test_folder_choice_switches_move_folder_and_the_grid_follows(tmp_path):
    from mailforge.mail import folders as mfolders

    store, settings, root = await _open(tmp_path)
    mfolders._FOLDER_CACHE["sales"] = (__import__("time").monotonic(), ["Clients", "Projects"])
    try:
        async with user_simulation(root) as user:
            await user.open("/")
            ids = _by_id(user)
            # a mailbox never read shows a button, a read one shows a switch per folder
            assert "fold-bot-1-read" in ids and "fold-bot-0-0" in ids and "fold-bot-0-1" in ids
            text = " ".join(str(getattr(e, "text", "") or "") for e in user.client.elements.values())
            assert "Any program that can read this agent's key" in text and "Undo" in text
            assert not astore.has_grant(store, "bot", "sales", astore.Capability.MOVE_FOLDER)
            fire(ids["fold-bot-0-1-c"], "change", {"checked": True})
            assert astore.grant_scope(store, "bot", "sales", astore.Capability.MOVE_FOLDER) == {
                "folders": ["Projects"]}
            fire(ids["fold-bot-0-1-c"], "change", {"checked": False})
            assert not astore.has_grant(store, "bot", "sales", astore.Capability.MOVE_FOLDER)
    finally:
        mfolders._FOLDER_CACHE.pop("sales", None)
    store.close()


async def test_key_shown_once(tmp_path):
    store = open_store(tmp_path / "k.db")
    settings = _settings()
    ctx = Ctx(store=store, settings=settings)
    made = agents_pane.create_agent(ctx, "newbie", "Newbie", "reader", ["sales"])
    key = made["key"]
    done: list[int] = []

    def root():
        ui.label("page")
        agents_pane.show_key(key, made["key_id"], "Newbie", lambda: done.append(1))

    def text_of(user):
        return " ".join(str(getattr(e, "text", "") or "") + str(e._props) for e in user.client.elements.values())

    async with user_simulation(root) as user:
        await user.open("/")
        assert key in text_of(user)  # shown while the dialog is open
        btn = next(e for e in user.client.elements.values() if isinstance(e, ui.button) and "copied" in e.text)
        events.handle_event(next(iter(btn._event_listeners.values())).handler,
                            events.GenericEventArguments(sender=btn, client=btn.client, args={}))
        assert done == [1]
        assert key not in text_of(user)  # gone from the page once closed
    # the stored side holds a fingerprint only, and the agent's own page never lists it
    store2 = store

    def page():
        settings_page.render_page("agents", "agent", "newbie", {}, store2, settings, None)

    async with user_simulation(page) as user:
        await user.open("/")
        assert key not in text_of(user) and key.split("_", 2)[2] not in text_of(user)
        assert made["key_id"] in text_of(user)
    store.close()


async def test_new_agent_grants_only_chosen_mailboxes(tmp_path):
    store = open_store(tmp_path / "n.db")
    ctx = Ctx(store=store, settings=_settings())
    agents_pane.create_agent(ctx, "one", "One", "sorter", ["sales"])
    agents_pane.create_agent(ctx, "two", "Two", "none", ["sales", "support"])
    assert set(astore.grants_for(store, "one")) == {"sales"}
    assert astore.grants_for(store, "two") == {}
    with pytest.raises(astore.AgentError):
        agents_pane.create_agent(ctx, "three", "Three", "reader", ["nowhere"])
    with pytest.raises(astore.AgentError):
        agents_pane.create_agent(ctx, "one", "Again", "reader", [])
    assert agents_pane.agent_id_from_name("Mail Reader #2") == "mail-reader-2"
    store.close()


async def test_list_pane_shows_agents_and_is_in_the_menu(tmp_path):
    store, settings, root = await _open(tmp_path, sub="", arg="")
    async with user_simulation(root) as user:
        await user.open("/")
        ids = _by_id(user)
        assert "agent-bot" in ids and "agents-list" in ids and "agents-add" in ids
        await user.should_see("Agents never send mail")
    assert "agents" in settings_page.SECTIONS
    store.close()


async def test_add_form_names_the_preset_and_mailbox_choices(tmp_path):
    """The preset radios and the mailbox ticks carry a visible heading (not only a screen-reader
    label) and sit outside the Name/Short id card, so they do not draw over its border."""
    store, settings, root = await _open(tmp_path, sub="", arg="")
    async with user_simulation(root) as user:
        await user.open("/")
        await user.should_not_see("Start from")  # the form waits behind its button
        fire(_by_id(user)["newagent-open"], "click", {})
        await user.should_see("Start from")
        await user.should_see("Mailboxes it may use")
        sections = [e for e in user.client.elements.values() if e._props.get("id") in ("agents-add-preset", "agents-add-mailboxes")]
        assert len(sections) == 2
        for el in user.client.elements.values():
            if "set-choices" in el.classes or "set-checks" in el.classes:
                p = el.parent_slot.parent
                while p is not None and p.classes is not None:
                    assert "ui-settings" not in p.classes, "choice list nested inside a card"
                    p = getattr(getattr(p, "parent_slot", None), "parent", None)
    store.close()


async def test_undo_since_window_is_one_of_the_offered_choices():
    assert agents_pane.since_seconds("3600") == 3600 and agents_pane.since_seconds(86400) == 86400
    for bad in ("1", "-5", "abc", "", None, "36000", "0"):
        assert agents_pane.since_seconds(bad) is None, bad


async def test_undo_since_run_reports_and_audits_even_when_it_crashes(tmp_path, monkeypatch):
    store = open_store(tmp_path / "u.db")
    ctx = Ctx(store=store, settings=_settings())
    astore.add_agent(store, "bot", "Bot")

    def boom(*a, **k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(agents_pane.agate, "owner_undo_since", boom)
    line, good = agents_pane.undo_since_run(ctx, "bot", "2020-01-01T00:00:00+00:00", 5)
    assert good is False and "database is locked" in line and line.startswith("Undid 0.")
    rows = [r for r in store.conn.execute("SELECT detail_json FROM audit_log WHERE event='agent_admin'")]
    assert rows and "undo since" in str(rows[-1][0])
    store.close()


async def test_grants_on_mailboxes_no_longer_set_up_are_listed_and_removable(tmp_path):
    store, settings, root = await _open(tmp_path)
    astore.grant(store, "bot", "gone", ["read_list", "tag"], known_mailboxes=["gone"])
    async with user_simulation(root) as user:
        await user.open("/")
        ids = _by_id(user)
        assert "agent-orphans" in ids and "orphan-bot-gone" in ids
        await user.should_see("Permissions on mailboxes no longer set up")
        assert "orphan-bot-sales" not in ids  # a configured mailbox is in the grid, not here
        btn = ids["orphan-bot-gone-remove"]
        fire(btn, "click", {})
    assert set(astore.grants_for(store, "bot")) == {"sales"}
    assert any("permission removed" in str(r[0]) for r in store.conn.execute("SELECT detail_json FROM audit_log"))
    store.close()


async def test_no_orphan_section_when_every_grant_has_its_mailbox(tmp_path):
    store, settings, root = await _open(tmp_path)
    async with user_simulation(root) as user:
        await user.open("/")
        assert "agent-orphans" not in _by_id(user)
    store.close()


async def test_add_form_previews_the_tidied_id_as_the_owner_types(tmp_path):
    store, settings, root = await _open(tmp_path, sub="", arg="")
    async with user_simulation(root) as user:
        await user.open("/")
        ids = _by_id(user)
        prev = ids["newagent-id-preview"]
        assert prev.text == ""
        fire(ids["newagent-name-c"], "input", {"name": "Bad Id!!", "id": ""})
        assert prev.text == "Its id will be: bad-id"
        fire(ids["newagent-id-c"], "input", {"name": "Bad Id!!", "id": "Sorter 2"})
        assert prev.text == "Its id will be: sorter-2"
        fire(ids["newagent-id-c"], "input", {"name": "", "id": "9"})
        assert "Its id will be: 9" in prev.text and "letter" in prev.text  # cannot work: says why
        fire(ids["newagent-id-c"], "input", {"name": "", "id": ""})
        assert prev.text == ""
    store.close()


async def test_duplicate_and_bad_ids_get_plain_sentences(tmp_path):
    store = open_store(tmp_path / "d.db")
    ctx = Ctx(store=store, settings=_settings())
    agents_pane.create_agent(ctx, "sorter", "Sorter", "reader", [])
    with pytest.raises(astore.AgentError) as e:
        agents_pane.create_agent(ctx, "sorter", "Again", "reader", [])
    assert str(e.value) == "An agent with the id sorter already exists. Pick another name."
    with pytest.raises(astore.AgentError) as e:
        agents_pane.create_agent(ctx, "9", "Nine", "reader", [])
    assert str(e.value).startswith("An id is 2 to 40 characters")
    store.close()


async def test_new_template_row_keeps_a_gap_above_the_first_card(tmp_path):
    from mailforge.ui.pages import templates as templates_page

    store = open_store(tmp_path / "t.db")
    settings = _settings()
    async with user_simulation(lambda: templates_page.render(store, settings, site="main")) as user:
        await user.open("/")
        btn = next(e for e in user.client.elements.values() if isinstance(e, ui.button) and e.text == "New template")
        header = btn.parent_slot.parent
        assert "margin-bottom" in str(header._style), header._style
    store.close()
