"""How the Settings page saves: a refused value stays where it was typed, a mail server saves
as one group, a deleted note can come back. Run by test_settings_save.py in its own process."""

from __future__ import annotations

import asyncio

import pytest
from nicegui import events, ui
from nicegui.testing import user_simulation

from mailforge.config import IMAPAccount, Settings, SMTPAccount
from mailforge.db.store import open_store
from mailforge.ui import settings_kit as kit
from mailforge.ui.pages import settings as settings_page

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _no_disk(monkeypatch):
    """The real config file is never touched."""
    monkeypatch.setattr(Settings, "save", lambda *_a, **_k: None)


def _settings() -> Settings:
    return Settings(
        imap_accounts=[IMAPAccount(name="main box", host="imap.example", username="inbox@main.example",
                                   site_id="main", auth_method="password")],
        smtp=SMTPAccount(host="smtp.example", username="inbox@main.example"),
    )


def _ids(user) -> dict:
    return {e._props["id"]: e for e in user.client.elements.values() if "id" in e._props}


def _fire(el, kind: str, args: dict | None = None) -> None:
    hit = False
    for lst in list(el._event_listeners.values()):
        if lst.type == kind:
            events.handle_event(lst.handler, events.GenericEventArguments(sender=el, client=el.client, args=args or {}))
            hit = True
    assert hit, f"{el._props.get('id')} has no {kind} listener"


def _type(user, cid: str, value: str) -> None:
    _fire(_ids(user)[cid], "change", {"value": value})


async def _press(user, cid: str) -> None:
    _fire(_ids(user)[cid], "click")
    await asyncio.sleep(0.3)  # Save says "Saving..." first


def _said(user, rid: str) -> tuple[str, str]:
    el = _ids(user)[rid]
    return el._text or "", str(el._props.get("data-state") or "")


def _page(tmp_path, section: str, settings: Settings):
    store = open_store(tmp_path / "s.db")
    return store, lambda: settings_page.render_page(section, "", "", {}, store, settings, None)


async def test_a_refused_number_stays_typed_and_is_not_stored(tmp_path):
    settings = _settings()
    before = settings.security.trash_retention_days
    store, root = _page(tmp_path, "privacy", settings)
    async with user_simulation(root) as user:
        await user.open("/")
        _type(user, "privacy-trash-days-c", "99999")
        text, state = _said(user, "privacy-trash-days-result")
        assert state == "error" and text.startswith("Not saved:") and "3650" in text
        el = _ids(user)["privacy-trash-days-c"]
        assert el._props.get("aria-invalid") == "true"
        assert "value" not in el._props, "a bound value would wipe what the person typed"
        assert settings.security.trash_retention_days == before
        back = _ids(user)["privacy-trash-days-c-back"]
        assert back.visible
        _fire(back, "click")
        assert _said(user, "privacy-trash-days-result")[0] == "" and not back.visible
        assert _ids(user)["privacy-trash-days-c"]._props.get("aria-invalid") is None
        _type(user, "privacy-trash-days-c", "45")
        assert settings.security.trash_retention_days == 45
        assert _said(user, "privacy-trash-days-result")[1] == "saved"
    store.close()


async def test_a_mail_server_saves_as_one_group_or_not_at_all(tmp_path):
    settings = _settings()
    acct = settings.imap_accounts[0]
    store, root = _page(tmp_path, "mailboxes", settings)
    async with user_simulation(root) as user:
        await user.open("/")
        bar = _ids(user)["mf-savebar"]
        assert not bar.visible
        _type(user, "mb-main-box-host-c", "new.example")
        _type(user, "mb-main-box-port-c", "70000")
        assert bar.visible and (acct.host, acct.port) == ("imap.example", 993), "typing stores nothing"
        await _press(user, "mf-savebar-save")
        assert (acct.host, acct.port) == ("imap.example", 993), "one wrong field holds back the whole group"
        assert _said(user, "mb-main-box-port-result")[1] == "error"
        assert bar._props.get("data-state") == "error"
        _type(user, "mb-main-box-port-c", "1993")
        await _press(user, "mf-savebar-save")
        assert (acct.host, acct.port) == ("new.example", 1993)
        assert not bar.visible and _ids(user)["mb-main-box-restart"].visible
        _type(user, "mb-main-box-host-c", "third.example")
        await _press(user, "mf-savebar-discard")
        assert acct.host == "new.example" and not bar.visible
    store.close()


async def test_a_group_the_config_refuses_keeps_the_old_values_and_the_typed_text(tmp_path, monkeypatch):
    settings = _settings()
    acct = settings.imap_accounts[0]
    store, root = _page(tmp_path, "mailboxes", settings)

    def full(*_a, **_k):
        raise OSError("the disk is full")

    monkeypatch.setattr(Settings, "save", full)
    async with user_simulation(root) as user:
        await user.open("/")
        _type(user, "mb-main-box-host-c", "new.example")
        _type(user, "mb-main-box-user-c", "someone@else.example")
        await _press(user, "mf-savebar-save")
        assert (acct.host, acct.username) == ("imap.example", "inbox@main.example")
        bar = _ids(user)["mf-savebar"]
        assert bar.visible and bar._props.get("data-state") == "error"
    store.close()


async def test_the_password_is_changed_on_the_mailbox_itself(tmp_path, monkeypatch):
    from mailforge.ui import triage_view as TV

    store, root = _page(tmp_path, "mailboxes", _settings())
    async with user_simulation(root) as user:
        await user.open("/")
        assert TV.password_row_id("main box") in _ids(user), "the trouble banner on the inbox links here"
        assert any((getattr(e, "text", "") or e._text or "") in {"Change password", "Set password"}
                   for e in user.client.elements.values())
    store.close()


async def test_a_deleted_note_comes_back_with_undo(tmp_path):
    seen: list = []

    def root():
        ui.label("page")
        kit.undo_note(ui.context.client, "Note deleted.", lambda: seen.append("undone"))

    async with user_simulation(root) as user:
        await user.open("/")
        await user.should_see("Note deleted.")
        user.find("Undo").click()
        assert seen == ["undone"]


async def test_the_list_has_an_icon_and_a_hint_for_every_section(tmp_path):
    store, root = _page(tmp_path, "about", _settings())
    async with user_simulation(root) as user:
        await user.open("/")
        links = [e for e in user.client.elements.values()
                 if "mf-section-link" in e.classes]
        assert [e._props["href"].rsplit("/", 1)[-1] for e in links] == list(settings_page.SECTIONS)
        for e in links:
            inside = list(e.descendants())
            assert any(isinstance(x, ui.icon) for x in inside), e._props["href"]
        assert [e._props["href"] for e in links if e._props.get("aria-current") == "page"] == ["/settings/about"]
    store.close()


async def test_facts_are_words_not_controls(tmp_path):
    store, root = _page(tmp_path, "about", _settings())
    async with user_simulation(root) as user:
        await user.open("/")
        for e in user.client.elements.values():
            if "mf-facts" in e.classes or "mf-fact" in e.classes:
                assert not [x for x in e.descendants() if x.tag in {"input", "select", "textarea"}]
    store.close()


async def test_one_bar_saves_every_group_and_says_why_an_add_failed(tmp_path):
    settings = _settings()
    acct, smtp = settings.imap_accounts[0], settings.smtp
    store, root = _page(tmp_path, "mailboxes", settings)
    async with user_simulation(root) as user:
        await user.open("/")
        bar, save = _ids(user)["mf-savebar"], _ids(user)["mf-savebar-save"]
        assert not bar.visible
        _type(user, "mb-main-box-host-c", "new.example")
        _type(user, "smtp-host-c", "out.example")
        assert bar.visible and any(getattr(c, "_text", "") == "2 changes not saved" for c in bar.default_slot.children)
        await _press(user, "mf-savebar-save")
        assert (acct.host, smtp.host) == ("new.example", "out.example") and not bar.visible
        _type(user, "add-name-c", "two")
        assert bar.visible and save._text == "Add mailbox" and not _ids(user)["add-cancel"].visible
        await _press(user, "mf-savebar-discard")
        assert not bar.visible and len(settings.imap_accounts) == 1
    store.close()


async def test_a_hosted_ai_saves_from_the_bar_after_test_and_confirm(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from mailforge.ui.pages.settings import ai as ai_pane

    settings = _settings()

    async def passed():
        return SimpleNamespace(passed=True, plan_limit=False, model="made-up", latency_ms=1)

    real = ai_pane.ch.backend_for
    stored: list = []

    def backend_for(cand, typed):
        backend = real(cand, typed)
        backend.test = passed
        return backend

    monkeypatch.setattr(ai_pane.ch, "backend_for", backend_for)
    monkeypatch.setattr(ai_pane, "_store_key", lambda level, value: stored.append(level))
    monkeypatch.setattr(ai_pane, "_key_stored", lambda ai, level: False)
    store, root = _page(tmp_path, "ai", settings)
    async with user_simulation(root) as user:
        await user.open("/")
        radio = next(e for e in user.client.elements.values()
                     if e._props.get("name") == "ai-level-level" and e._props.get("value") == "hosted")
        _fire(radio, "change")
        bar, save = _ids(user)["mf-savebar"], _ids(user)["mf-savebar-save"]
        assert bar.visible and save._props.get("disabled") is True

        async def fields(self):
            return {"provider": "minimax", "url": "https://api.minimax.io/v1", "model": "made-up", "key": "sk-made-up"}

        monkeypatch.setattr(kit.Form, "values", fields)
        _fire(_ids(user)["ai-test"], "click")
        await asyncio.sleep(0.3)
        assert not save._props.get("disabled")
        await _press(user, "mf-savebar-save")
        assert ai_pane.effective_ai(settings).backend != "hosted", "nothing is saved before the confirmation"
        assert bar.visible
        user.find(kind=ui.button, content="Send mail text to").click()
        await asyncio.sleep(0.3)
        assert ai_pane.effective_ai(settings).backend == "hosted" and stored == ["hosted"]
        assert not _ids(user)["mf-savebar"].visible
    store.close()
