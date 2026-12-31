"""The Drafts page, autosave, completion and the new reply paths in a simulated page,
run by test_mail_client_ui.py in its own process."""

from __future__ import annotations

import asyncio
import smtplib

import pytest
from nicegui import events, ui
from nicegui.client import Client
from nicegui.testing import user_simulation
from pydantic import SecretStr

from mailforge.config import IMAPAccount, Settings, SMTPAccount
from mailforge.mail import smtp_sender
from mailforge.ui import autosave
from mailforge.ui.pages import compose, detail, drafts
from mailforge.ui.pages import mail as mail_page

from _triage_data import MAILS, build_store
from test_needs import EN_JA, _with_draft

pytestmark = pytest.mark.asyncio


def _settings() -> Settings:
    return Settings(
        imap_accounts=[IMAPAccount(name="main", host="imap.example", username="me@example.com",
                                   site_id="main")],
        smtp=SMTPAccount(host="smtp.example", username="me@example.com"),
    )


@pytest.fixture(autouse=True)
def sends(monkeypatch):
    """Every way out of the app, counted. A test that means to send replaces its own."""
    calls: list = []

    def refuse(*a, **k):
        calls.append(a)
        raise AssertionError("a send function ran")

    monkeypatch.setattr(compose, "_do_send", refuse)
    monkeypatch.setattr(detail, "_do_send", refuse)
    monkeypatch.setattr(smtp_sender, "send_email", refuse)
    monkeypatch.setattr(smtplib, "SMTP", refuse)
    monkeypatch.setattr(smtplib, "SMTP_SSL", refuse)
    monkeypatch.setattr(autosave, "DELAY_S", 0.1)
    monkeypatch.setattr(autosave, "_TICK_S", 0.05)
    yield calls
    assert calls == []


@pytest.fixture
def scripts(monkeypatch):
    ran: list[str] = []
    real = Client.run_javascript

    def run(self, code, *a, **k):
        ran.append(code)
        return real(self, code, *a, **k)

    monkeypatch.setattr(Client, "run_javascript", run)
    return ran


def _store(tmp_path, name="s.db"):
    return build_store(tmp_path / name, MAILS + EN_JA)


def _labels(user):
    return [e.text for e in user.client.elements.values() if isinstance(e, ui.label)]


def _by_testid(user, testid):
    return [e for e in user.client.elements.values() if e._props.get("data-testid") == testid]


def _input(user, testid):
    return _by_testid(user, testid)[0]


def _labelled(user, kind, label):
    return next(e for e in user.client.elements.values()
                if isinstance(e, kind) and e._props.get("label") == label)


def _status(user):
    return _by_testid(user, "save-status")[0].text


def _fire(element, kind, args=None):
    found = [h for h in element._event_listeners.values() if h.type == kind]
    assert found, f"nothing listens for {kind}"
    for listener in found:
        with element:
            events.handle_event(listener.handler, events.GenericEventArguments(
                sender=element, client=element.client, args=args))


async def _until(check, tries=60):
    for _ in range(tries):
        if check():
            return True
        await asyncio.sleep(0.05)
    return False


def _compose_root(store, **kw):
    def root():
        compose.render(store, _settings(), **kw)
    return root


def _rows(store):
    return store.conn.execute("SELECT * FROM drafts ORDER BY id").fetchall()


def _manual(store, to="bob@example.test", subject="Hello", body="Hi Bob"):
    return store.create_manual_draft("me@example.com", to, subject, body, site_id="main")


# --- the Drafts page -------------------------------------------------------
def _friend(store, ids) -> str:
    return store.get_message(ids["friend"])["from_addr"]


async def test_list_tabs_and_an_untouched_reply_is_hidden(tmp_path):
    store, ids = _store(tmp_path)
    mine = _manual(store, body="\n\nOn x, Bob wrote:\n> old\n")
    store.create_draft(ids["friend"], "friend", _friend(store, ids), "Re: Lunch", "> quoted",
                       "DRAFT", kind="reply")  # nobody typed in it
    agent = _with_draft(store, ids["ask_en"], "DRAFT")
    store.conn.execute("UPDATE drafts SET author='agent:mailreader' WHERE id=?", (agent,))
    store.conn.commit()

    def root_for(view):
        def root():
            drafts.render(store, _settings(), view=view)
        return root

    async with user_simulation(root_for("all")) as user:
        await user.open("/")
        assert len(_by_testid(user, "draft-row")) == 2
        await user.should_see("To: bob@example.test")
        await user.should_see("Written by mailreader")
        await user.should_see("Drafts stay on this computer. Nothing here can send.")
        assert "> old" not in _labels(user)
    async with user_simulation(root_for("yours")) as user:
        await user.open("/")
        assert len(_by_testid(user, "draft-row")) == 1
    async with user_simulation(root_for("prepared")) as user:
        await user.open("/")
        assert len(_by_testid(user, "draft-row")) == 1
        await user.should_see("Written by mailreader")
    assert mine
    store.close()


async def test_delete_one_and_many(tmp_path):
    store, _ = _store(tmp_path)
    for n in range(3):
        _manual(store, subject=f"S{n}")

    def root():
        drafts.render(store, _settings())

    async with user_simulation(root) as user:
        await user.open("/")
        _fire(_by_testid(user, "draft-delete")[0], "click")
        await user.should_see("gone for good")
        user.find(kind=ui.button, content="Delete draft").click()
        assert await _until(lambda: len(store.list_open_drafts()) == 2)
        assert await _until(lambda: "Deleted 1 of 1 draft." in user.notify.messages)
        assert await _until(lambda: len(_by_testid(user, "draft-row")) == 2)
        await asyncio.sleep(0.3)
        user.find(marker="drafts-select-all").click()
        await user.should_see("Delete 2 drafts")
        user.find(kind=ui.button, content="Delete 2 drafts").click()
        await user.should_see("They are gone for good")
        first = store.list_open_drafts()[0]["id"]
        store.delete_open_draft(first)  # gone elsewhere before the press
        _fire(_by_testid(user, "ask-first-yes")[0], "click")
        assert await _until(lambda: store.list_open_drafts() == [])
        assert await _until(lambda: any("Deleted 1 of 2 drafts." in m for m in user.notify.messages))
        await user.should_see("No drafts here")
    store.close()


async def test_a_list_that_cannot_be_read_is_never_shown_empty(tmp_path, monkeypatch):
    store, _ = _store(tmp_path)

    def boom(*a, **k):
        raise OSError("database is locked")

    monkeypatch.setattr(store, "list_open_drafts", boom)

    def root():
        drafts.render(store, _settings())

    async with user_simulation(root) as user:
        await user.open("/")
        await user.should_see("could not be loaded")
        await user.should_see("Try again")
        await user.should_not_see("No drafts here")
    store.close()


# --- autosave, compose -----------------------------------------------------
async def test_opening_a_prefilled_reply_saves_nothing(tmp_path):
    store, ids = _store(tmp_path)
    root = _compose_root(store, to="bob@example.test", subject="Re: x", reply_to=ids["ask_en"],
                         cc="carol@example.test")
    async with user_simulation(root) as user:
        await user.open("/")
        assert _by_testid(user, "compose-title")[0].text == "Reply"
        assert _input(user, "compose-cc").value == "carol@example.test"
        await asyncio.sleep(0.4)
        assert _rows(store) == []
    store.close()


async def test_typing_saves_a_working_copy_and_the_address_leads_back(tmp_path, scripts):
    store, _ = _store(tmp_path)
    async with user_simulation(_compose_root(store)) as user:
        await user.open("/")
        _input(user, "compose-to").value = "bob@example.test"
        _labelled(user, ui.textarea, "Message").value = "first words"
        assert await _until(lambda: _status(user).startswith("Saved "))
        row = _rows(store)[0]
        assert len(_rows(store)) == 1 and row["autosave_only"] == 1 and row["body"] == ""
        assert store.working_copy(row["id"])["body"] == "first words"
        assert any(f"'/compose?draft_id={row['id']}'" in c.replace('"', "'") for c in scripts)
    async with user_simulation(_compose_root(store, draft_id=row["id"])) as user:
        await user.open("/")
        assert _labelled(user, ui.textarea, "Message").value == "first words"
        assert _input(user, "compose-to").value == "bob@example.test"
        await asyncio.sleep(0.3)
        assert store.draft_for_editor(row["id"])["edit_rev"] == 1
    store.close()


async def test_a_failed_save_is_said_and_the_text_stays(tmp_path, monkeypatch, scripts):
    store, _ = _store(tmp_path)
    real = store.autosave_draft

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(store, "autosave_draft", boom)
    async with user_simulation(_compose_root(store)) as user:
        await user.open("/")
        _labelled(user, ui.textarea, "Message").value = "keep me"
        assert await _until(lambda: _status(user).startswith("Not saved: disk full"))
        assert _labelled(user, ui.textarea, "Message").value == "keep me"
        assert any("window.mfLeave.failed = true" in c for c in scripts)
        monkeypatch.setattr(store, "autosave_draft", real)
        user.find(kind=ui.button, content="Try again").click()
        assert await _until(lambda: _status(user).startswith("Saved "))
    store.close()


async def test_conflict_load_the_other_version_or_keep_mine(tmp_path, monkeypatch):
    gone: list[str] = []
    store, _ = _store(tmp_path)
    did = _manual(store)

    def other_window(body):
        row = store.draft_for_editor(did)
        store.autosave_draft(did, from_addr="me@example.com", recipient="bob@example.test", cc="",
                             bcc="", subject="Hello", body=body, expect_rev=row["edit_rev"])

    async with user_simulation(_compose_root(store, draft_id=did)) as user:
        await user.open("/")
        monkeypatch.setattr(ui.navigate, "to", lambda url, *a, **k: gone.append(url))
        other_window("theirs")
        _labelled(user, ui.textarea, "Message").value = "mine"
        await user.should_see("This draft was changed in another window.")
        assert store.working_copy(did)["body"] == "theirs"
        user.find(kind=ui.button, content="Load the other version").click()
        assert gone == [f"/compose?draft_id={did}"]
    async with user_simulation(_compose_root(store, draft_id=did)) as user:
        await user.open("/")
        assert _labelled(user, ui.textarea, "Message").value == "theirs"
        other_window("theirs again")
        _labelled(user, ui.textarea, "Message").value = "mine"
        await user.should_see("This draft was changed in another window.")
        user.find(kind=ui.button, content="Keep mine as a new draft").click()
        assert await _until(lambda: len(_rows(store)) == 2)
        new = _rows(store)[1]["id"]
        assert store.working_copy(new)["body"] == "mine"
        assert store.working_copy(did)["body"] == "theirs again"
        _labelled(user, ui.textarea, "Message").value = "mine, more"
        assert await _until(lambda: store.working_copy(new)["body"] == "mine, more")
    store.close()


async def test_an_agents_text_kept_as_a_new_draft_still_names_the_agent(tmp_path):
    """Its Send confirm asks for the read tick, after a reload too, and no agent owns it."""
    from mailforge.ui import presend

    store, _ = _store(tmp_path)
    did = _manual(store)
    store.conn.execute("UPDATE drafts SET author='agent:helper' WHERE id=?", (did,))
    store.conn.commit()
    async with user_simulation(_compose_root(store, draft_id=did)) as user:
        await user.open("/")
        store.mark_manual_draft_sent(did)
        _labelled(user, ui.textarea, "Message").value = "Hi Bob, changed"
        await user.should_see("This draft was already sent or deleted.")
        user.find(kind=ui.button, content="Keep mine as a new draft").click()
        assert await _until(lambda: len(_rows(store)) == 2)
    row = store.draft_for_editor(_rows(store)[1]["id"])
    assert presend.draft_author(row) == "agent:helper"
    assert row["human_opened_at"] and row["human_edited"] == 1
    info = presend.make_confirm_info(store, recipients="new@example.test", subject="s", body=row["body"],
                                     author=presend.draft_author(row), draft_id=row["id"])
    assert info.needs_read_tick
    store.close()


async def test_a_draft_sent_elsewhere_offers_only_keeping_mine(tmp_path):
    store, _ = _store(tmp_path)
    did = _manual(store)
    async with user_simulation(_compose_root(store, draft_id=did)) as user:
        await user.open("/")
        store.mark_manual_draft_sent(did)
        _labelled(user, ui.textarea, "Message").value = "late words"
        await user.should_see("This draft was already sent or deleted.")
        assert not _by_testid(user, "save-load-other")[0].visible
        user.find(kind=ui.button, content="Send…").click()
        await asyncio.sleep(0.3)
        await user.should_not_see("Send now")
    async with user_simulation(_compose_root(store, draft_id=did)) as user:
        await user.open("/")
        await user.should_see("This mail was already sent")
        assert _by_testid(user, "compose-unavailable")
        assert not [e for e in user.client.elements.values() if isinstance(e, ui.textarea)]
    store.close()


async def test_discard_deletes_the_draft(tmp_path):
    store, _ = _store(tmp_path)
    did = _manual(store)
    async with user_simulation(_compose_root(store, draft_id=did)) as user:
        await user.open("/")
        _fire(_by_testid(user, "compose-discard")[0], "click")
        await user.should_see("Discard this draft?")
        _fire(_by_testid(user, "ask-first-yes")[0], "click")
        assert await _until(lambda: _rows(store) == [])
    store.close()


# --- the save bar ------------------------------------------------------------
def _bar(user):
    return next(e for e in user.client.elements.values() if e._props.get("id") == "mf-savebar")


async def test_discarding_a_new_mail_leaves_an_empty_form_and_no_draft(tmp_path):
    store, _ = _store(tmp_path)
    async with user_simulation(_compose_root(store)) as user:
        await user.open("/")
        assert not _bar(user).visible, "nothing typed, nothing shown"
        message = _labelled(user, ui.textarea, "Message")
        opened = message.value
        message.value = "half a thought"
        assert _bar(user).visible
        assert await _until(lambda: len(_rows(store)) == 1)
        user.find(marker="save-bar-discard").click()
        assert await _until(lambda: _rows(store) == [])
        await asyncio.sleep(0.3)  # the autosave does not bring it back
        assert _rows(store) == [] and message.value == opened and not _bar(user).visible
    store.close()


async def test_discard_changes_goes_back_to_what_the_button_saved(tmp_path):
    store, _ = _store(tmp_path)
    did = _manual(store)
    async with user_simulation(_compose_root(store, draft_id=did)) as user:
        await user.open("/")
        message = _labelled(user, ui.textarea, "Message")
        message.value = "Hi Bob, and more"
        user.find(marker="save-bar-save").click()
        assert await _until(lambda: store.get_draft(did)["body"] == "Hi Bob, and more")
        assert await _until(lambda: not _bar(user).visible)
        message.value = "scrap that"
        assert _bar(user).visible
        user.find(marker="save-bar-discard").click()
        assert message.value == "Hi Bob, and more" and not _bar(user).visible
        assert store.get_draft(did)["body"] == "Hi Bob, and more"
    store.close()


# --- sending keeps the thread, then a clean form ---------------------------
class _Server:
    sent: list = []

    def __init__(self, *a, **k):
        self.esmtp_features: dict = {}

    def ehlo(self):
        pass

    starttls = login = quit = close = lambda self, *a, **k: None

    def send_message(self, msg, to_addrs=None):
        _Server.sent.append((msg, to_addrs))
        return {}


async def test_a_reopened_reply_stays_in_its_thread_and_the_form_is_clean(
        tmp_path, monkeypatch, sends, scripts):
    store, ids = _store(tmp_path)
    mid = ids["ask_en"]
    subject = "Re: thread"
    async with user_simulation(
            _compose_root(store, to="bob@example.test", subject=subject, reply_to=mid)) as user:
        await user.open("/")
        body = _labelled(user, ui.textarea, "Message")
        body.value = "My answer.\n" + body.value
        assert await _until(lambda: bool(_rows(store)) and _status(user).startswith("Saved "))
    did = _rows(store)[0]["id"]
    original = store.get_message(mid)["message_id"]
    # the real send path, with a fake server
    for name in ("SMTP", "SMTP_SSL"):
        monkeypatch.setattr(smtplib, name, _Server)
    monkeypatch.setattr(compose, "_do_send", _REAL_DO_SEND)
    monkeypatch.setattr(smtp_sender, "send_email", _REAL_SEND_EMAIL)
    monkeypatch.setattr("mailforge.secrets.get_smtp_secret", lambda _u: SecretStr("test-only"))
    _Server.sent = []
    monkeypatch.setattr("mailforge.mail.sent_append.append_to_sent", lambda *a: ("OK", "Sent", ""))
    async with user_simulation(_compose_root(store, draft_id=did)) as user:
        await user.open("/")
        assert _by_testid(user, "compose-title")[0].text == "Reply"
        user.find(kind=ui.button, content="Send…").click()
        await user.should_see("Send now")
        for box in [e for e in user.client.elements.values() if isinstance(e, ui.checkbox)]:
            box.value = True
        await asyncio.sleep(0.2)
        assert _Server.sent == []  # nothing before the press
        user.find(kind=ui.button, content="Send now").click()
        assert await _until(lambda: len(_Server.sent) == 1)
        msg = _Server.sent[0][0]
        assert msg["In-Reply-To"] == original and original in msg["References"]
        assert await _until(lambda: _labelled(user, ui.textarea, "Message").value == "")
        assert _input(user, "compose-to").value == ""
        await asyncio.sleep(0.4)
        assert len(_rows(store)) == 1 and _rows(store)[0]["state"] == "SENT"
        assert store.get_message(mid)["answered_at"]
        assert not _bar(user).visible, "after Send nothing waits"
        # a new mail begun before the page would have gone to a fresh one is kept, and stays
        gone: list[str] = []
        monkeypatch.setattr(ui.navigate, "to", lambda url, *a, **k: gone.append(url))
        _labelled(user, ui.textarea, "Message").value = "the next mail"
        assert _bar(user).visible
        assert await _until(lambda: len(_rows(store)) == 2)
        new = _rows(store)[1]
        assert store.working_copy(new["id"])["body"] == "the next mail"
        assert (new["compose_kind"], new["about_message_id"]) == ("new", None)
        await asyncio.sleep(2.8)
        assert gone == [] and len(_Server.sent) == 1
        assert _labelled(user, ui.textarea, "Message").value == "the next mail"
    store.close()


# --- completion --------------------------------------------------------------
async def test_picking_a_suggestion_fills_the_part_being_typed(tmp_path):
    store, ids = _store(tmp_path)
    friend = _friend(store, ids)
    store.conn.execute("UPDATE messages SET answered_at='2026-01-01' WHERE from_addr=?", (friend,))
    store.conn.commit()
    async with user_simulation(_compose_root(store)) as user:
        await user.open("/")
        field = _input(user, "compose-to")
        _fire(field, "keydown", "Enter")  # no list: nothing happens
        field.value = "kept@example.test, sam"
        assert await _until(lambda: len(_by_testid(user, "addr-option")) == 1)
        _fire(field, "keydown", "ArrowDown")
        _fire(field, "keydown", "Escape")
        assert _by_testid(user, "addr-option") == []
        field.value = "kept@example.test, sa"
        _fire(field, "keydown", "Enter")
        assert field.value == f"kept@example.test, {friend}, "
        assert _by_testid(user, "addr-option") == []
        field.value = "sam"
        _fire(_by_testid(user, "addr-option")[0], "click")
        assert field.value == f"{friend}, "
    store.close()


# --- forward -----------------------------------------------------------------
async def test_attach_the_files_of_a_forwarded_mail(tmp_path):
    store, ids = _store(tmp_path)
    mid = ids["ask_en"]
    path = tmp_path / "in.txt"
    path.write_bytes(b"received")
    store.add_attachment(mid, "received.txt", "text/plain", 8, str(path))
    store.add_attachment(mid, "lost.txt", "text/plain", 8, None)
    store.conn.execute("UPDATE messages SET has_attachments=1 WHERE id=?", (mid,))
    store.conn.commit()
    async with user_simulation(_compose_root(store, forward=mid)) as user:
        await user.open("/")
        await user.should_see("2 files are not attached yet: received.txt, lost.txt")
        assert _rows(store) == []
        user.find(kind=ui.button, content="Attach them").click()
        assert await _until(lambda: bool(_rows(store)))
        did = _rows(store)[0]["id"]
        assert [f.name for f in store.list_draft_attachments(did)] == ["received.txt"]
        await user.should_see("1 file is not attached yet: lost.txt")
        await user.should_see("lost.txt: It was not stored with the mail.")
        assert await _until(lambda: store.working_copy(did) is not None)
        user.find(kind=ui.button, content="Attach them").click()  # still offered for lost.txt
        await asyncio.sleep(0.3)
        assert [f.name for f in store.list_draft_attachments(did)] == ["received.txt"]
        assert len(_rows(store)) == 1
    store.close()


# --- the reply editor and the reader ----------------------------------------
def _reply_area(user):
    return next(e for e in user.client.elements.values()
                if isinstance(e, ui.textarea)
                and e._props.get("aria-label") == "The text of your reply")


def _type_reply(user, text):
    """What typing does in a browser: the value changes, then the editor is told."""
    area = _reply_area(user)
    area.value = text
    _fire(area, "update:modelValue", text)


def _reader_root(store, mid):
    def root():
        mail_page.render(store, _settings(), None, message_id=mid)
    return root


async def test_reply_editor_autosaves_and_save_is_one_write(tmp_path):
    store, ids = _store(tmp_path)
    mid = ids["ask_en"]
    did = _with_draft(store, mid, "DRAFT")

    def root():
        detail.render(store, _settings(), did, None, embedded=True)

    async with user_simulation(root) as user:
        await user.open("/")
        await asyncio.sleep(0.3)
        assert store.working_copy(did) is None
        _type_reply(user, "typed by hand")
        assert await _until(lambda: store.working_copy(did) is not None)
        assert store.get_draft(did)["body"] == "Sure."  # machines still see the saved text
        user.find(marker="save-bar-save").click()
        assert await _until(lambda: store.get_draft(did)["body"] == "typed by hand")
        assert store.working_copy(did) is None and store.get_draft(did)["edit_rev"] == 2
    async with user_simulation(root) as user:
        await user.open("/")
        assert _reply_area(user).value == "typed by hand"
    store.close()


async def test_swapping_mails_saves_first_and_a_failed_save_keeps_the_mail_open(
        tmp_path, monkeypatch):
    store, ids = _store(tmp_path)
    mid = ids["ask_en"]
    did = _with_draft(store, mid, "DRAFT")
    real = store.autosave_draft

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(autosave, "DELAY_S", 30)  # only the leaving saves
    monkeypatch.setattr(store, "autosave_draft", boom)
    async with user_simulation(_reader_root(store, mid)) as user:
        await user.open("/")
        _type_reply(user, "not yet saved")
        user.find(kind=ui.button, content="Back").click()
        assert await _until(lambda: any("The mail stays open." in m for m in user.notify.messages))
        assert _reply_area(user).value == "not yet saved"
        monkeypatch.setattr(store, "autosave_draft", real)
        user.find(kind=ui.button, content="Back").click()
        assert await _until(lambda: store.working_copy(did) is not None)
        assert store.working_copy(did)["body"] == "not yet saved"
        assert not [e for e in user.client.elements.values()
                    if isinstance(e, ui.textarea)
                    and e._props.get("aria-label") == "The text of your reply"]
    store.close()


async def test_reply_all_and_reply_to_other_people(tmp_path, scripts, monkeypatch):
    store, ids = _store(tmp_path)
    mid = ids["ask_en"]
    store.conn.execute("UPDATE messages SET cc_addrs='carol@example.test' WHERE id=?", (mid,))
    store.conn.commit()
    gone: list[str] = []

    def root():
        mail_page.render_detail(store, _settings(), mid, None)

    async with user_simulation(root) as user:
        await user.open("/")
        monkeypatch.setattr(ui.navigate, "to", lambda url, *a, **k: gone.append(url))
        for button in [e for e in user.client.elements.values()
                       if isinstance(e, ui.button) and "more" in str(e._props.get("data-testid", ""))]:
            _fire(button, "click")
        await asyncio.sleep(0.2)
        sender = store.get_message(mid)["from_addr"]
        _fire(_by_testid(user, "reader-reply-all")[0], "click")
        _fire(_by_testid(user, "reader-reply-others")[0], "click")
        from urllib.parse import parse_qs, urlsplit

        both = [parse_qs(urlsplit(u).query) for u in gone if u.startswith("/compose")]
        assert both[0]["to"] == [sender] and both[0]["cc"] == ["carol@example.test"]
        assert both[1]["to"] == [sender] and "cc" not in both[1]
        assert both[1]["reply_to"] == [str(mid)]
    store.close()


_REAL_DO_SEND = compose._do_send
_REAL_SEND_EMAIL = smtp_sender.send_email


async def test_send_saves_first_so_a_page_that_dies_in_the_dialog_loses_nothing(tmp_path, monkeypatch):
    store, _ = _store(tmp_path)
    did = _manual(store)
    async with user_simulation(_compose_root(store, draft_id=did)) as user:
        await user.open("/")
        _labelled(user, ui.textarea, "Message").value = "typed a moment ago"
        user.find(kind=ui.button, content="Send…").click()
        await user.should_see("Send now")
        assert store.working_copy(did)["body"] == "typed a moment ago"

    def broken(*a, **k):
        raise OSError("disk is full")

    async with user_simulation(_compose_root(store, draft_id=did)) as user:
        await user.open("/")
        monkeypatch.setattr(store, "autosave_draft", broken)
        _labelled(user, ui.textarea, "Message").value = "cannot be kept"
        user.find(kind=ui.button, content="Send…").click()
        await user.should_see("Nothing was sent.")
        await user.should_not_see("Send now")
    store.close()


async def test_a_complete_address_is_not_swapped_by_tab(tmp_path):
    store, _ = _store(tmp_path)
    for who in ("bob@pond.example", "jimbob@pond.example", "jimkim@example.com"):
        store.finish_send_record(store.begin_send_record("me@example.com", who, "s", "b"), "SENT")
    async with user_simulation(_compose_root(store)) as user:
        await user.open("/")
        field = _input(user, "compose-to")
        for typed in ("bob@pond.example", "kim@example.com"):
            field.value = typed
            _fire(field, "keydown", "Tab")
            assert field.value == typed
        field.value = "bob"
        _fire(field, "keydown", "Tab")
        assert field.value == "bob@pond.example, "
    store.close()


async def test_a_reply_kept_as_a_new_draft_stays_in_its_thread_and_in_the_list(tmp_path, monkeypatch):
    gone: list[str] = []
    store, ids = _store(tmp_path)
    mid = next(m for m in ids.values())
    about = store.get_message(mid)
    did = store.create_draft(mid, about["thread_id"], "sam@friend.example", "Re: x", "quoted", "DRAFT",
                             sender_addr="me@example.com", kind="reply")
    async with user_simulation(_reader_root(store, mid)) as user:
        await user.open("/")
        rev = store.draft_for_editor(did)["edit_rev"]
        store.autosave_draft(did, from_addr="", recipient="", cc="", bcc="", subject="",
                             body="theirs", expect_rev=rev)
        _type_reply(user, "mine")
        await user.should_see("This draft was changed in another window.")
        monkeypatch.setattr(ui.navigate, "to", lambda url, *a, **k: gone.append(url))
        user.find(kind=ui.button, content="Keep mine as a new draft").click()
        assert await _until(lambda: gone)
    new = int(gone[0].split("draft_id=")[1])
    row = store.draft_for_editor(new)
    assert (row["kind"], row["about_message_id"], row["body"]) == ("reply", mid, "mine")
    assert store.working_copy(did)["body"] == "theirs"
    assert {d["id"] for d in store.list_open_drafts()} >= {did, new}
    # and once more from the new-mail editor: still a reply in its thread
    async with user_simulation(_compose_root(store, draft_id=new)) as user:
        await user.open("/")
        store.autosave_draft(new, from_addr="me@example.com", recipient="sam@friend.example", cc="",
                             bcc="", subject="", body="theirs", expect_rev=store.draft_for_editor(new)["edit_rev"])
        _labelled(user, ui.textarea, "Message").value = "mine again"
        await user.should_see("This draft was changed in another window.")
        user.find(kind=ui.button, content="Keep mine as a new draft").click()
        assert await _until(lambda: _rows(store)[-1]["id"] != new)
    assert (_rows(store)[-1]["compose_kind"], _rows(store)[-1]["about_message_id"]) == ("reply", mid)
    store.close()


async def test_an_ai_revision_never_writes_over_another_windows_save(tmp_path):
    store, ids = _store(tmp_path)
    mid = ids["ask_en"]
    did = store.create_draft(mid, "t", str(store.get_message(mid)["from_addr"]), "Re: x", "quoted",
                             "DRAFT", sender_addr="me@example.com", kind="reply")
    store.create_ai_revision(did, "", "Thanks, Friday is fine.", "test-model")
    reply = {"from_addr": "", "recipient": "", "cc": "", "bcc": "", "subject": ""}
    async with user_simulation(_reader_root(store, mid)) as user:
        await user.open("/")
        store.save_draft_by_hand(did, **reply, body="saved in the other window", expect_rev=0)
        user.find(kind=ui.button, content="Apply this version").click()
        await user.should_see("the revision was not applied")
        assert store.get_draft(did)["body"] == "saved in the other window"
    async with user_simulation(_reader_root(store, mid)) as user:
        await user.open("/")
        # the editor's own drawer; the reader's is the first and is not offered beside an editor
        _fire([e for e in user.client.elements.values()
               if isinstance(e, ui.button) and e.text == "Apply this version"][-1], "click")
        assert await _until(lambda: "Friday is fine" in store.get_draft(did)["body"])
        _type_reply(user, "Friday is fine, really.")  # the editor carries the new number
        assert await _until(lambda: (store.working_copy(did) or {"body": ""})["body"] == "Friday is fine, really.")
        await user.should_not_see("This draft was changed in another window.")
    store.close()


async def test_a_draft_that_lost_files_to_a_purge_says_so(tmp_path):
    store, ids = _store(tmp_path)
    did = store.ensure_blank_draft("me@example.com", "main", kind="forward", about=ids["ask_en"])
    store.add_draft_attachment(did, "from-it.pdf", b"x", source_message_id=ids["ask_en"])
    store.autosave_draft(did, from_addr="me@example.com", recipient="", cc="", bcc="", subject="Fwd",
                         body="see this", expect_rev=0)
    store.purge_messages([ids["ask_en"]])
    async with user_simulation(_compose_root(store, draft_id=did)) as user:
        await user.open("/")
        await user.should_see("1 file came from a mail that was since deleted for good")
        assert _labelled(user, ui.textarea, "Message").value == "see this"
    store.close()


async def test_a_busy_database_is_tried_again_before_it_is_a_failure(tmp_path, monkeypatch):
    import sqlite3

    store, _ = _store(tmp_path)
    did = _manual(store)
    real, tries = store.autosave_draft, []

    def busy(*a, **k):
        tries.append(1)
        if len(tries) < 3:
            raise sqlite3.OperationalError("database is locked")
        return real(*a, **k)

    monkeypatch.setattr(store, "autosave_draft", busy)
    async with user_simulation(_compose_root(store, draft_id=did)) as user:
        await user.open("/")
        _labelled(user, ui.textarea, "Message").value = "patience"
        assert await _until(lambda: _status(user).startswith("Saved "))
        assert len(tries) == 3 and store.working_copy(did)["body"] == "patience"
    store.close()
