"""Page-level tests for S11 (the send path feeds learning), run by test_s11_learning.py in a
separate process like the other ``_sim_*`` files."""

from __future__ import annotations

import asyncio

import pytest
from nicegui import ui
from nicegui.testing import user_simulation

from mailforge.config import AiSettings, Settings
from mailforge.drafting import offers
from mailforge.ui.pages import detail
from mailforge.ui.pages import mail as mail_page

from _triage_data import MAILS, build_store
from test_needs import EN_JA, _with_draft

pytestmark = pytest.mark.asyncio

OFFERED = "Hi,\n\nSure, Friday works for me.\n\nBest regards,\nMailForge"
SENT = "Hi,\n\nSure, Friday works for me.\n\nCheers,\nJo"


def _setup(tmp_path, settings):
    store, ids = build_store(tmp_path / "s.db", MAILS + EN_JA)
    mid = ids["ask_en"]
    did = _with_draft(store, mid, "DRAFT")
    store.conn.execute("UPDATE drafts SET body=? WHERE id=?", (OFFERED, did))
    store.conn.commit()
    assert offers.record_offer(store, settings, draft_id=did, source="model", body=OFFERED)
    store.conn.execute("UPDATE drafts SET body=? WHERE id=?", (SENT, did))  # the owner's saved edit
    store.conn.commit()
    return store, mid, did


async def _send(user, sent):
    await user.open("/")
    user.find(kind=ui.button, content="Send...").click()
    await user.should_see("Send now")
    user.find(kind=ui.button, content="Send now").click()
    for _ in range(60):
        await asyncio.sleep(0.1)
        if sent:
            break
    await asyncio.sleep(0.3)


async def test_a_real_send_through_the_confirm_writes_the_pair(tmp_path, monkeypatch):
    settings = Settings(imap_accounts=[])
    store, mid, did = _setup(tmp_path, settings)
    sent: list = []
    monkeypatch.setattr(detail, "_do_send", lambda store, settings, draft, body, approval: sent.append(body) or 5)

    def root():
        mail_page.render_detail(store, settings, mid, None, open_draft=True)

    async with user_simulation(root) as user:
        await _send(user, sent)
    assert sent == [SENT] and store.get_draft(did)["state"] == "SENT"
    pair = store.learning_pairs()[0]
    assert pair["offered_body"] == OFFERED and pair["sent_body"] == SENT and pair["source"] == "model"
    store.close()


async def test_a_learning_failure_does_not_touch_the_send(tmp_path, monkeypatch):
    settings = Settings(imap_accounts=[])
    store, mid, did = _setup(tmp_path, settings)
    sent: list = []
    monkeypatch.setattr(detail, "_do_send", lambda store, settings, draft, body, approval: sent.append(body) or 5)

    def boom(*a, **k):
        raise RuntimeError("learning broke")

    monkeypatch.setattr(offers, "capture_sent", boom)

    def root():
        mail_page.render_detail(store, settings, mid, None, open_draft=True)

    async with user_simulation(root) as user:
        await _send(user, sent)
    assert sent == [SENT] and store.get_draft(did)["state"] == "SENT"  # sent, marked sent, no pair
    assert store.learning_counts()["pairs"] == 0
    store.close()


async def test_learning_off_the_send_writes_nothing(tmp_path, monkeypatch):
    settings = Settings(imap_accounts=[])
    settings.ai = AiSettings()
    store, mid, did = _setup(tmp_path, settings)
    settings.ai.features.learning = False
    sent: list = []
    monkeypatch.setattr(detail, "_do_send", lambda store, settings, draft, body, approval: sent.append(body) or 5)

    def root():
        mail_page.render_detail(store, settings, mid, None, open_draft=True)

    async with user_simulation(root) as user:
        await _send(user, sent)
    assert sent == [SENT] and store.learning_counts()["pairs"] == 0
    store.close()


async def test_the_editor_says_how_many_notes_it_uses(tmp_path, monkeypatch):
    settings = Settings(imap_accounts=[])
    settings.ai = AiSettings()
    store, mid, did = _setup(tmp_path, settings)
    who = store.get_draft(did)["recipient"]
    store.style_note_insert(scope="recipient", scope_key=who, rule="", sig="", text="Be warm.", source="user",
                            evidence=0, pair_ids=[])
    store.style_note_insert(scope="global", scope_key="", rule="", sig="", text="Be brief.", source="user",
                            evidence=0, pair_ids=[])

    def root():
        mail_page.render_detail(store, settings, mid, None, open_draft=True)

    async with user_simulation(root) as user:
        await user.open("/")
        await user.should_see("Using 2 notes for this recipient")
    settings.ai.features.learning = False
    async with user_simulation(root) as user:
        await user.open("/")
        await user.should_see("drafted reply")
        assert not any("Using" in (getattr(e, "text", "") or "") for e in user.client.elements.values())
    store.close()
