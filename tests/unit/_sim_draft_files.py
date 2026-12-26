"""Page-level tests for files on drafts and the preview panel, run by
test_draft_files.py in a separate process."""

from __future__ import annotations

import asyncio

import pytest
from nicegui import ui
from nicegui.testing import user_simulation

from mailforge.config import IMAPAccount, Settings, SMTPAccount
from mailforge.ui.pages import compose, detail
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


def _texts(user):
    return [e.text for e in user.client.elements.values() if isinstance(e, ui.label)]


def _of(user, kind):
    return [e for e in user.client.elements.values() if isinstance(e, kind)]


def _marked(user, marker):
    return [e for e in user.client.elements.values() if marker in e._markers]


def _panels(user):
    return _marked(user, "file-panel")


def _manual_ids(store):
    return [int(r["id"]) for r in store.list_manual_drafts()]


def _names(store, did):
    return [f.name for f in store.list_draft_attachments(did)]


async def _until(check, tries=40):
    for _ in range(tries):
        if check():
            return True
        await asyncio.sleep(0.05)
    return False


async def _upload(user, *names):
    upload = _of(user, ui.upload)[0]
    await upload.handle_uploads(
        [ui.upload.SmallFileUpload(n, "application/octet-stream", b"body of " + n.encode())
         for n in names])
    await asyncio.sleep(0.2)


def _compose_root(store, **kw):
    def root():
        compose.render(store, _settings(), **kw)
    return root


async def test_two_files_on_an_unsaved_mail_make_one_draft(tmp_path):
    store, _ = build_store(tmp_path / "a.db", MAILS + EN_JA)
    assert _manual_ids(store) == []
    async with user_simulation(_compose_root(store)) as user:
        await user.open("/")
        await user.should_see("Files (0, 0 B of 18 MB)")
        await _upload(user, "a.pdf", "b.txt")
        assert len(_manual_ids(store)) == 1
        assert _names(store, _manual_ids(store)[0]) == ["a.pdf", "b.txt"]
        await user.should_see("a.pdf")
        await user.should_see("b.txt")
        await user.should_see("Files (2,")
        assert not any("added by" in t for t in _texts(user))  # his own files name nobody
        await _upload(user, "c.txt")
        assert len(_manual_ids(store)) == 1
    store.close()


async def test_a_refused_file_is_named_and_the_rest_go_on(tmp_path):
    store, _ = build_store(tmp_path / "r.db", MAILS + EN_JA)
    async with user_simulation(_compose_root(store)) as user:
        await user.open("/")
        upload = _of(user, ui.upload)[0]
        await upload.handle_uploads([
            ui.upload.SmallFileUpload("empty.txt", "text/plain", b""),
            ui.upload.SmallFileUpload("ok.txt", "text/plain", b"x"),
        ])
        await user.should_see("ok.txt")
        assert _names(store, _manual_ids(store)[0]) == ["ok.txt"]
        assert any("empty.txt" in m for m in user.notify.messages)
    store.close()


async def test_remove_and_rename_survive_a_reload(tmp_path):
    store, _ = build_store(tmp_path / "b.db", MAILS + EN_JA)
    did = store.create_manual_draft("me@example.com", "bob@example.test", "s", "b", site_id="main")
    store.add_draft_attachment(did, "one.txt", b"1")
    store.add_draft_attachment(did, "two.txt", b"2")
    async with user_simulation(_compose_root(store, draft_id=did)) as user:
        await user.open("/")
        user.find(marker="file-remove").click()  # the first row
        assert await _until(lambda: _names(store, did) == ["two.txt"])
        # the list redraws after the click, not inside it
        assert await _until(lambda: [e.text for e in _marked(user, "file-open")] == ["two.txt"])
        user.find(marker="file-rename").click()
        await user.should_see("Rename file")
        user.find(marker="rename-input").elements.pop().value = "renamed"
        user.find(marker="rename-save").click()
        assert await _until(lambda: _names(store, did) == ["renamed.txt"])
        await user.open("/")
        await user.should_see("renamed.txt")
        assert [e.text for e in _marked(user, "file-open")] == ["renamed.txt"]
    store.close()


async def test_send_dialog_lists_the_files_of_a_new_mail(tmp_path, monkeypatch):
    store, _ = build_store(tmp_path / "c.db", MAILS + EN_JA)
    monkeypatch.setattr(compose, "_do_send", lambda *a, **k: 1)
    did = store.create_manual_draft("me@example.com", "bob@example.test", "s", "b", site_id="main")
    store.add_draft_attachment(did, "offer.pdf", b"%PDF-1")
    bot = store.add_draft_attachment(did, "bot.txt", b"x")
    store.conn.execute("UPDATE draft_attachments SET added_by='agent:mailreader' WHERE id=?", (bot.id,))
    store.conn.commit()
    async with user_simulation(_compose_root(store, draft_id=did)) as user:
        await user.open("/")
        user.find(kind=ui.button, content="Send…").click()
        await user.should_see("Send now")
        dialog_text = " ".join(_texts_in(_of(user, ui.dialog)))
        assert "offer.pdf" in dialog_text and "bot.txt" in dialog_text
        assert "mailreader" in dialog_text
    store.close()


def _texts_in(dialogs):
    return [e.text for d in dialogs for e in d.descendants() if isinstance(e, ui.label)]


async def test_send_dialog_lists_the_files_of_a_reply_and_a_late_file_stops_the_send(
        tmp_path, monkeypatch):
    store, ids = build_store(tmp_path / "d.db", MAILS + EN_JA)
    mid = ids["ask_en"]
    did = _with_draft(store, mid, "DRAFT")
    store.add_draft_attachment(did, "reply.txt", b"r")
    sent: list = []
    monkeypatch.setattr(detail, "_do_send", lambda *a, **k: sent.append(1) or 5)

    def root():
        mail_page.render_detail(store, Settings(imap_accounts=[]), mid, None, open_draft=True)

    async with user_simulation(root) as user:
        await user.open("/")
        await user.should_see("Files (1,")
        user.find(kind=ui.button, content="Send…").click()
        await user.should_see("Send now")
        assert "reply.txt" in " ".join(_texts_in(_of(user, ui.dialog)))
        store.add_draft_attachment(did, "late.txt", b"l")
        for box in _of(user, ui.checkbox):
            if "read these warnings" in box.text:
                box.value = True
        await asyncio.sleep(0.2)
        user.find(kind=ui.button, content="Send now").click()
        await user.should_see("files on this draft changed")
        assert sent == [] and store.get_draft(did)["state"] != "SENT"
    store.close()


async def test_a_sent_draft_shows_no_upload(tmp_path):
    store, ids = build_store(tmp_path / "e.db", MAILS + EN_JA)
    mid = ids["ask_en"]
    did = _with_draft(store, mid, "DRAFT")
    store.add_draft_attachment(did, "gone.txt", b"g")
    store.conn.execute("UPDATE drafts SET state='SENT' WHERE id=?", (did,))
    store.conn.commit()

    def root():
        detail.render(store, Settings(imap_accounts=[]), did, None, embedded=True)

    async with user_simulation(root) as user:
        await user.open("/")
        await user.should_see("gone.txt")
        assert _of(user, ui.upload) == []
        assert _marked(user, "file-remove") == [] and _marked(user, "file-rename") == []
        assert _marked(user, "file-download")
    store.close()


async def test_held_file_blocks_the_send_until_allowed(tmp_path):
    store, _ = build_store(tmp_path / "f.db", MAILS + EN_JA)
    did = store.create_manual_draft("me@example.com", "bob@example.test", "s", "b", site_id="main")
    f = store.add_draft_attachment(did, "bot.txt", b"x")
    store.conn.execute(
        "UPDATE draft_attachments SET added_by='agent:mailreader', allowed_at=NULL WHERE id=?", (f.id,))
    store.conn.commit()
    async with user_simulation(_compose_root(store, draft_id=did)) as user:
        await user.open("/")
        await user.should_see("added by mailreader, not yet allowed")
        user.find(kind=ui.button, content="Send…").click()
        await asyncio.sleep(0.3)
        await user.should_not_see("Send now")
        assert any("Allow or remove" in m for m in user.notify.messages)
        user.find(marker="file-allow").click()
        assert await _until(lambda: store.list_draft_attachments(did)[0].allowed)
        user.find(kind=ui.button, content="Send…").click()
        await user.should_see("Send now")
    store.close()


async def test_a_chip_opens_the_panel_with_the_name(tmp_path):
    store, _ = build_store(tmp_path / "g.db", MAILS + EN_JA)
    did = store.create_manual_draft("me@example.com", "bob@example.test", "s", "b", site_id="main")
    store.add_draft_attachment(did, "note.txt", b"hello")
    store.add_draft_attachment(did, "blob.bin", b"\x00\x01")
    async with user_simulation(_compose_root(store, draft_id=did)) as user:
        await user.open("/")
        assert _panels(user) == []
        user.find("note.txt").click()
        assert await _until(lambda: len(_panels(user)) == 1)
        panel = _panels(user)[0]
        assert "note.txt" in [e.text for e in panel.descendants() if isinstance(e, ui.label)]
        frames = [e for e in panel.descendants() if e.tag == "iframe"]
        assert len(frames) == 1 and frames[0]._props["sandbox"] == "allow-scripts"
        user.find("blob.bin").click()
        await asyncio.sleep(0.2)
        assert len(_panels(user)) == 1  # one at a time
        texts = [e.text for e in _panels(user)[0].descendants() if isinstance(e, ui.label)]
        assert any(t.startswith("No preview for this kind of file") for t in texts)
        user.find(marker="panel-close").click()
        assert await _until(lambda: _panels(user) == [])
    store.close()


def _with_attachment(store, tmp_path, mid):
    path = tmp_path / "in.txt"
    path.write_bytes(b"received text")
    store.add_attachment(mid, "received.txt", "text/plain", 13, str(path))
    store.conn.execute("UPDATE messages SET has_attachments=1 WHERE id=?", (mid,))
    store.conn.commit()


async def test_a_received_attachment_opens_the_panel_unless_held(tmp_path):
    store, ids = build_store(tmp_path / "h.db", MAILS + EN_JA)
    mid = ids["ask_en"]
    _with_attachment(store, tmp_path, mid)

    def root():
        mail_page.render_detail(store, Settings(imap_accounts=[]), mid, None)

    async with user_simulation(root) as user:
        await user.open("/")
        user.find("received.txt").click()
        assert await _until(lambda: len(_panels(user)) == 1)
    store.conn.execute("UPDATE messages SET quarantined=1 WHERE id=?", (mid,))
    store.conn.commit()
    async with user_simulation(root) as user:
        await user.open("/")
        await user.should_see("received.txt")
        assert _marked(user, "file-open") == []
        user.find("received.txt").click()
        await asyncio.sleep(0.2)
        assert _panels(user) == []
    store.close()
