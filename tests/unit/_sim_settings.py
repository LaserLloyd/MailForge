"""Page-level tests of the Settings panes, run by test_settings_standard.py in their own process
(NiceGUI's user simulation resets NiceGUI's global state)."""

from __future__ import annotations

import pytest
from nicegui.testing import user_simulation

from mailforge.config import IMAPAccount, Settings, SMTPAccount
from mailforge.db.store import open_store
from mailforge.ui.pages import settings as settings_page

pytestmark = pytest.mark.asyncio


def _settings() -> Settings:
    return Settings(
        imap_accounts=[IMAPAccount(name="main", host="imap.example", username="inbox@main.example",
                                   site_id="main", auth_method="password")],
        smtp=SMTPAccount(host="smtp.example", username="inbox@main.example"),
    )


def _ids(user) -> dict[str, object]:
    return {e._props["id"]: e for e in user.client.elements.values() if "id" in e._props}


async def _render(tmp_path, section, sub="", arg=""):
    store = open_store(tmp_path / f"{section}.db")
    settings = _settings()

    def root():
        settings_page.render_page(section, sub, arg, {}, store, settings, None)

    return store, root


@pytest.mark.parametrize("section", list(settings_page.SECTIONS))
async def test_every_section_opens_with_one_intro_and_one_primary_per_card(tmp_path, section):
    store, root = await _render(tmp_path, section)
    async with user_simulation(root) as user:
        await user.open("/")
        els = list(user.client.elements.values())
        intros = [e for e in els if "set-intro" in e.classes]
        assert len(intros) == 1, f"{section}: {len(intros)} intro lines"
        assert len([e for e in els if "set-band" in e.classes]) <= 2  # status band + restart band
        titles = [e for e in els if "mf-pane-title" in e.classes]
        assert len(titles) == 1 and titles[0]._text == settings_page.SECTIONS[section].TITLE
        # at most one primary button per card / section (descendant walk)
        def primaries(el) -> int:
            own = 1 if "btn-primary" in el.classes else 0
            return own + sum(primaries(c) for c in el.default_slot.children)
        for e in els:
            if "ui-settings" in e.classes or "dev-group" in e.classes:
                assert primaries(e) <= 1, f"{section}: a card holds {primaries(e)} primary buttons"
        # every control the standard draws as a switch has the switch role, and nothing else does
        for e in els:
            if e.tag == "input" and e._props.get("type") == "checkbox" and "ui-checkbox" not in e.classes:
                assert e._props.get("role") == "switch", f"{section}: {e._props.get('id')} is not a switch"
    store.close()


async def test_search_index_points_at_rows_that_exist(tmp_path):
    missing = []
    for section in settings_page.SECTIONS:
        store, root = await _render(tmp_path, section)
        async with user_simulation(root) as user:
            await user.open("/")
            have = set(_ids(user))
            missing += [a for s, a, _l, _w in settings_page.INDEX if s == section and a not in have]
        store.close()
    assert not missing, f"index entries with no row on their pane: {missing}"


async def test_secret_fields_never_echo(tmp_path):
    store, root = await _render(tmp_path, "ai")
    async with user_simulation(root) as user:
        await user.open("/")
        secrets = [e for e in user.client.elements.values()
                   if e.tag == "input" and e._props.get("type") == "password"]
        assert secrets, "the AI pane has an API key field"
        for e in secrets:
            assert not e._props.get("value"), "a secret field is always rendered empty"
            assert e._props.get("autocomplete") == "new-password"
            assert (e._props.get("placeholder") or "").startswith(("Paste", "Saved. Type a new one"))
    store.close()


async def test_secret_placeholder_says_when_one_is_stored(tmp_path, monkeypatch):
    from mailforge.llm import providers

    monkeypatch.setattr(providers, "resolve_api_key", lambda _cfg: "a-stored-key-value")
    store, root = await _render(tmp_path, "ai")
    async with user_simulation(root) as user:
        await user.open("/")
        field = next(e for e in user.client.elements.values()
                     if e.tag == "input" and e._props.get("type") == "password")
        assert field._props["placeholder"] == "Saved. Type a new one to replace it."
        assert "a-stored-key-value" not in str(field._props) and not field._props.get("value")
        page = " ".join(str(e._props) + (getattr(e, "text", "") or "") for e in user.client.elements.values())
        assert "a-stored-key-value" not in page
    store.close()


async def test_sub_pages_render_inside_their_section(tmp_path):
    store, root = await _render(tmp_path, "ai", "models")
    async with user_simulation(root) as user:
        await user.open("/")
        els = list(user.client.elements.values())
        assert any("mf-pane--wide" in e.classes for e in els)
        assert any(getattr(e, "_text", None) == "Models" and "mf-pane-title" in e.classes for e in els)
    store.close()
    store, root = await _render(tmp_path, "ai", "nonsense")
    async with user_simulation(root) as user:
        await user.open("/")
        await user.should_see("There is no such settings page")
    store.close()


async def test_old_addresses_redirect_to_their_section(tmp_path):
    """Registered on the real app: the old pages answer with a redirect, query string kept."""
    from starlette.testclient import TestClient
    from nicegui import app as nicegui_app

    from mailforge.ui import app as ui_app

    store, root = await _render(tmp_path, "about")
    async with user_simulation(root) as user:
        await user.open("/")
        ui_app._register_old_addresses()
        client = TestClient(nicegui_app, follow_redirects=False)
        for old, new in {
            "/models": "/settings/ai/models",
            "/templates?to=a%40b.example&subject=Hi": "/settings/drafting/templates?to=a%40b.example&subject=Hi",
            "/references": "/settings/drafting/knowledge",
            "/knowledge/main?full=true": "/settings/drafting/knowledge/main?full=true",
            "/activity": "/settings/privacy/activity",
        }.items():
            r = client.get(old)
            assert r.status_code in (301, 302, 307, 308), (old, r.status_code)
            assert r.headers["location"] == new, (old, r.headers["location"])
    store.close()
