"""Page-level tests for S9a (editor in the reader, Send confirm), run by
test_s9a_editor.py in a separate process."""

from __future__ import annotations

import asyncio

import pytest
from nicegui import ui
from nicegui.testing import user_simulation

from mailforge.config import Settings
from mailforge.ui import presend
from mailforge.ui.pages import detail
from mailforge.ui.pages import mail as mail_page

from _triage_data import MAILS, build_store
from test_needs import EN_JA, _with_draft

pytestmark = pytest.mark.asyncio


def _labels(user):
    return [e.text for e in user.client.elements.values() if isinstance(e, ui.label)]


def _setup(tmp_path, *, author=None, recipient=None, body="Sure, Friday works."):
    store, ids = build_store(tmp_path / "s.db", MAILS + EN_JA)
    mid = ids["ask_en"]
    did = _with_draft(store, mid, "DRAFT")
    store.conn.execute("UPDATE drafts SET body=?, author=?, recipient=COALESCE(?, recipient) WHERE id=?",
                       (body, author, recipient, did))
    store.conn.commit()
    return store, mid, did


def _sender(monkeypatch):
    sent: list[tuple] = []
    monkeypatch.setattr(detail, "_do_send", lambda store, settings, draft, body, approval: sent.append((body, approval.recipient)) or 5)
    return sent


async def _root_open(user, store, mid, **kw):
    await user.open("/")


async def test_send_requires_confirm_dialog(tmp_path, monkeypatch):
    store, mid, did = _setup(tmp_path)
    sent = _sender(monkeypatch)
    settings = Settings(imap_accounts=[])

    def root():
        mail_page.render_detail(store, settings, mid, None, open_draft=True)

    async with user_simulation(root) as user:
        await user.open("/")
        await user.should_see("Send...")
        user.find(kind=ui.button, content="Send...").click()
        await user.should_see("Back to editing")
        await user.should_see("Send now")
        assert sent == []  # pressing Send... alone sends nothing
        user.find(kind=ui.button, content="Back to editing").click()
        await asyncio.sleep(0.3)
        assert sent == [] and store.get_draft(did)["state"] == "DRAFT"
        user.find(kind=ui.button, content="Send...").click()
        await user.should_see("Send now")
        user.find(kind=ui.button, content="Send now").click()
        for _ in range(40):
            await asyncio.sleep(0.1)
            if sent:
                break
        assert len(sent) == 1 and sent[0][0] == "Sure, Friday works."
    store.close()


async def test_send_confirm_marks_new_recipient(tmp_path, monkeypatch):
    store, mid, did = _setup(tmp_path, recipient="stranger@new.example")
    _sender(monkeypatch)
    settings = Settings(imap_accounts=[])

    def root():
        mail_page.render_detail(store, settings, mid, None, open_draft=True)

    async with user_simulation(root) as user:
        await user.open("/")
        user.find(kind=ui.button, content="Send...").click()
        await user.should_see("first time")
        await user.should_see("To: stranger@new.example")
    store.close()


async def test_known_recipient_is_not_marked_first_time(tmp_path, monkeypatch):
    store, mid, did = _setup(tmp_path)  # replying to the person who wrote
    _sender(monkeypatch)
    settings = Settings(imap_accounts=[])

    def root():
        mail_page.render_detail(store, settings, mid, None, open_draft=True)

    async with user_simulation(root) as user:
        await user.open("/")
        user.find(kind=ui.button, content="Send...").click()
        await user.should_see("Back to editing")
        assert not any(l == "first time" for l in
                       [getattr(e, "text", "") for e in user.client.elements.values()])
    store.close()


async def test_send_confirm_agent_draft_banner(tmp_path, monkeypatch):
    store, mid, did = _setup(tmp_path, author="agent:mailreader")
    _sender(monkeypatch)
    settings = Settings(imap_accounts=[])

    def root():
        mail_page.render_detail(store, settings, mid, None, open_draft=True)

    async with user_simulation(root) as user:
        await user.open("/")
        user.find(kind=ui.button, content="Send...").click()
        await user.should_see("Written by mailreader")
        await user.should_see("Not edited by you.")
    store.close()


async def test_agent_draft_first_time_needs_tick(tmp_path, monkeypatch):
    store, mid, did = _setup(tmp_path, author="agent:mailreader", recipient="stranger@new.example")
    sent = _sender(monkeypatch)
    settings = Settings(imap_accounts=[])

    def root():
        mail_page.render_detail(store, settings, mid, None, open_draft=True)

    async with user_simulation(root) as user:
        await user.open("/")
        user.find(kind=ui.button, content="Send...").click()
        await user.should_see("I have read this draft")
        btn = user.find(kind=ui.button, content="Send now").elements.pop()
        # the ordinary warnings tick alone does not enable it
        user.find(kind=ui.checkbox, content="I've read these warnings").click()
        await asyncio.sleep(0.2)
        assert not btn.enabled
        user.find(kind=ui.checkbox, content="I have read this draft").click()
        await asyncio.sleep(0.2)
        assert btn.enabled
        assert sent == []
    store.close()


async def test_known_recipient_agent_draft_needs_no_extra_tick(tmp_path, monkeypatch):
    store, mid, did = _setup(tmp_path, author="agent:mailreader")
    _sender(monkeypatch)
    settings = Settings(imap_accounts=[])

    def root():
        mail_page.render_detail(store, settings, mid, None, open_draft=True)

    async with user_simulation(root) as user:
        await user.open("/")
        user.find(kind=ui.button, content="Send...").click()
        await user.should_see("Send now")
        btn = user.find(kind=ui.button, content="Send now").elements.pop()
        await asyncio.sleep(0.2)
        assert btn.enabled
    store.close()


async def test_discard_removes_the_draft(tmp_path, monkeypatch):
    store, mid, did = _setup(tmp_path)
    sent = _sender(monkeypatch)
    settings = Settings(imap_accounts=[])

    def root():
        mail_page.render_detail(store, settings, mid, None, open_draft=True)

    async with user_simulation(root) as user:
        await user.open("/")
        user.find(kind=ui.button, content="Discard draft").click()
        await asyncio.sleep(0.3)
        assert store.get_draft(did)["state"] == "REJECTED" and sent == []
    # the reader no longer offers it
    async with user_simulation(root) as user2:
        await user2.open("/")
        await user2.should_not_see("Send...")
    store.close()


async def test_opening_agent_draft_stops_agent_edits(tmp_path, monkeypatch):
    store, mid, did = _setup(tmp_path, author="agent:mailreader")
    settings = Settings(imap_accounts=[])

    def root():
        mail_page.render_detail(store, settings, mid, None)  # no open_draft: just reading

    async with user_simulation(root) as user:
        await user.open("/")
        await user.should_see("Open draft")
        # reading the mail does not lock the agent out
        assert store.get_draft(did)["human_opened_at"] is None
        assert store.update_draft_state(did, "DRAFT", expect_states=["DRAFT"], expect_unopened=True,
                                        body="agent v2")
        user.find(kind=ui.button, content="Open draft").click()
        await user.should_see("Send...")
        assert store.get_draft(did)["human_opened_at"] is not None
        # an agent write guarded by expect_unopened is now refused
        assert not store.update_draft_state(did, "DRAFT", expect_states=["DRAFT"], expect_unopened=True,
                                            body="agent v3")
        assert store.get_draft(did)["body"] == "agent v2"
    store.close()


async def test_reply_without_a_draft_opens_the_editor(tmp_path, monkeypatch):
    store, ids = build_store(tmp_path / "r.db", MAILS + EN_JA)
    mid = ids["ask_en"]
    settings = Settings(imap_accounts=[])
    assert store.latest_draft_for_message(mid) is None

    def root():
        mail_page.render_detail(store, settings, mid, None)

    async with user_simulation(root) as user:
        await user.open("/")
        user.find(marker="reader-reply").click()
        await asyncio.sleep(0.5)
        d = store.latest_draft_for_message(mid)
        assert d is not None and d["state"] == "DRAFT" and not d["author"]
        assert d["recipient"] and d["subject"].startswith("Re:")
    store.close()
