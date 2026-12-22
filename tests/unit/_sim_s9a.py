"""Page-level tests for S9a (editor in the reader, Send confirm), run by
test_s9a_editor.py in a separate process."""

from __future__ import annotations

import asyncio

import pytest
from nicegui import ui
from nicegui.testing import UserInteraction, user_simulation

from mailforge.agents import ops
from mailforge.agents.ops import Ctx
from mailforge.config import IMAPAccount, Settings, SMTPAccount
from mailforge.ui import presend
from mailforge.ui.pages import compose, detail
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
        assert store.get_draft(did)["state"] != "REJECTED"  # it asks first
        yes = next(e for e in user.client.elements.values()
                   if e._props.get("data-testid") == "ask-first-yes")
        UserInteraction(user, {yes}, None).click()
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


def _full_settings() -> Settings:
    return Settings(
        imap_accounts=[IMAPAccount(name="main", host="imap.example", username="me@example.com",
                                   site_id="main")],
        smtp=SMTPAccount(host="smtp.example", username="me@example.com"),
    )


class _Spy:
    """Wraps a store and records the order of the calls that matter."""

    def __init__(self, store, log):
        self._s, self._log = store, log

    def __getattr__(self, name):
        attr = getattr(self._s, name)
        if name in {"mark_draft_human_opened", "get_draft", "get_manual_draft"}:
            def call(*a, **k):
                self._log.append(name)
                return attr(*a, **k)
            return call
        return attr


async def test_agent_compose_draft_confirm_end_to_end(tmp_path, monkeypatch):
    """Agent compose -> the owner's /compose review -> Send... names the agent and
    needs the read tick for a first-time address; nothing goes out before both ticks
    and Send now."""
    store, _ = build_store(tmp_path / "c.db", MAILS + EN_JA)
    settings = _full_settings()
    ctx = Ctx(store=store, settings=settings, agent_id="mailreader", key_id="k", mailbox="main",
              site="main", account_username="me@example.com")
    out = ops._compose(ctx, {"to": "stranger@new.example", "subject": "Hello",
                             "body": "Hi, could you send the file? Thanks."})
    sent: list = []
    monkeypatch.setattr(compose, "_do_send", lambda *a, **k: sent.append((a[3], a[5])) or 1)

    def root():
        compose.render(store, settings, draft_id=out["draft_id"])

    async with user_simulation(root) as user:
        await user.open("/")
        await user.should_see("Written by mailreader")
        user.find(kind=ui.button, content="Send...").click()
        await user.should_see("Written by mailreader")
        await user.should_see("Not edited by you.")
        await user.should_see("I have read this draft")
        btn = user.find(kind=ui.button, content="Send now").elements.pop()
        user.find(kind=ui.checkbox, content="I've read these warnings").click()
        await asyncio.sleep(0.2)
        assert not btn.enabled and sent == []
        user.find(kind=ui.checkbox, content="I have read this draft").click()
        await asyncio.sleep(0.2)
        assert btn.enabled and sent == []
        user.find(kind=ui.button, content="Send now").click()
        for _ in range(40):
            await asyncio.sleep(0.1)
            if sent:
                break
        assert len(sent) == 1
    store.close()


async def test_owner_opening_marks_before_reading_the_text(tmp_path, monkeypatch):
    store, mid, did = _setup(tmp_path, author="agent:mailreader")
    log: list[str] = []
    spy = _Spy(store, log)
    settings = Settings(imap_accounts=[])

    def root():
        mail_page.render_detail(spy, settings, mid, None, open_draft=True)

    async with user_simulation(root) as user:
        await user.open("/")
        await user.should_see("Send...")
    first_get = log.index("get_draft") if "get_draft" in log else 10**6
    assert "mark_draft_human_opened" in log
    assert log.index("mark_draft_human_opened") < first_get
    # the same on the compose page
    log.clear()
    cid = store.create_manual_draft("me@example.com", "x@new.example", "S", "B")
    cs = _full_settings()

    def root2():
        compose.render(spy, cs, draft_id=cid)

    async with user_simulation(root2) as user2:
        await user2.open("/")
    assert log.index("mark_draft_human_opened") < log.index("get_manual_draft")
    store.close()


async def test_reply_disabled_with_reason_on_withheld_mail(tmp_path):
    store, ids = build_store(tmp_path / "q.db", MAILS + EN_JA)
    mid = ids["ask_en"]
    store.conn.execute("UPDATE messages SET quarantined=1 WHERE id=?", (mid,))
    store.conn.commit()
    settings = Settings(imap_accounts=[])

    def root():
        mail_page.render_detail(store, settings, mid, None)

    async with user_simulation(root) as user:
        await user.open("/")
        btn = user.find(marker="reader-reply").elements.pop()
        assert "disable" in btn._props
        await user.should_see("Use New mail")
        assert any("Use New mail" in t for t in _labels(user))
    store.close()


async def test_approved_draft_shows_a_line_and_reply_does_not_start_another(tmp_path):
    store, mid, did = _setup(tmp_path)
    store.update_draft_state(did, "APPROVED", expect_states=None)
    settings = Settings(imap_accounts=[])

    def root():
        mail_page.render_detail(store, settings, mid, None)

    async with user_simulation(root) as user:
        await user.open("/")
        await user.should_see("Sending, or not confirmed yet: see Outbox.")
        user.find(marker="reader-reply").click()
        await asyncio.sleep(0.4)
        assert store.conn.execute("SELECT COUNT(*) FROM drafts WHERE message_id=?", (mid,)).fetchone()[0] == 1
    store.close()


async def test_first_contact_note_only_when_the_check_will_fire(tmp_path):
    store, mid, did = _setup(tmp_path)  # the thread's own sender
    settings = Settings(imap_accounts=[])

    def root():
        mail_page.render_detail(store, settings, mid, None, open_draft=True)

    async with user_simulation(root) as user:
        await user.open("/")
        await user.should_see("Send...")
        assert not any("haven't emailed this address" in t for t in _labels(user))
    store.close()


async def test_first_contact_note_shown_for_a_stranger(tmp_path):
    store, mid, did = _setup(tmp_path, recipient="stranger@new.example")
    settings = Settings(imap_accounts=[])

    def root():
        mail_page.render_detail(store, settings, mid, None, open_draft=True)

    async with user_simulation(root) as user:
        await user.open("/")
        await user.should_see("Send...")
        assert any("haven't emailed this address" in t for t in _labels(user))
    store.close()


async def test_saving_an_agent_draft_records_the_owners_edit(tmp_path):
    store, mid, did = _setup(tmp_path, author="agent:mailreader")
    settings = Settings(imap_accounts=[])

    def root():
        mail_page.render_detail(store, settings, mid, None, open_draft=True)

    async with user_simulation(root) as user:
        await user.open("/")
        from nicegui import events

        area = next(e for e in user.find(kind=ui.textarea).elements
                    if any(l.type == "update:modelValue" for l in e._event_listeners.values()))
        for lst in list(area._event_listeners.values()):
            if lst.type == "update:modelValue":
                events.handle_event(lst.handler, events.GenericEventArguments(
                    sender=area, client=area.client, args="Sure, Friday works. And a change."))
        await asyncio.sleep(0.3)
        user.find(kind=ui.button, content="Save draft").click()
        await asyncio.sleep(0.6)
        assert store.get_draft(did)["body"].endswith("And a change.")
        assert int(store.get_draft(did)["human_edited"]) == 1
    store.close()


async def test_next_new_mail_after_an_agent_send_is_the_owners_own(tmp_path, monkeypatch):
    store, _ = build_store(tmp_path / "n.db", MAILS + EN_JA)
    settings = _full_settings()
    ctx = Ctx(store=store, settings=settings, agent_id="mailreader", key_id="k", mailbox="main",
              site="main", account_username="me@example.com")
    out = ops._compose(ctx, {"to": "stranger@new.example", "subject": "Hello",
                             "body": "Hi, could you send the file? Thanks."})
    sent: list = []
    monkeypatch.setattr(compose, "_do_send", lambda *a, **k: sent.append(a[5]) or 1)

    def root():
        compose.render(store, settings, draft_id=out["draft_id"])

    async with user_simulation(root) as user:
        await user.open("/")
        user.find(kind=ui.button, content="Send...").click()
        await user.should_see("I have read this draft")
        user.find(kind=ui.checkbox, content="I've read these warnings").click()
        user.find(kind=ui.checkbox, content="I have read this draft").click()
        await asyncio.sleep(0.2)
        user.find(kind=ui.button, content="Send now").click()
        for _ in range(40):
            await asyncio.sleep(0.1)
            if sent:
                break
        assert len(sent) == 1
        await asyncio.sleep(0.5)
        user.find(kind=ui.input, content="To").type("other@new.example")
        user.find(kind=ui.input, content="Subject").type("Mine")
        user.find(kind=ui.textarea).type("My own words to a stranger.")
        await asyncio.sleep(0.3)
        user.find(kind=ui.button, content="Send...").click()
        await user.should_see("Send now")
        await user.should_not_see("Written by mailreader")
        await user.should_not_see("I have read this draft")
    store.close()
