"""Page-level tests of the Settings panes, run by test_settings_standard.py in their own process
(NiceGUI's user simulation resets NiceGUI's global state)."""

from __future__ import annotations

import pytest
from nicegui import events
from nicegui.testing import user_simulation

from mailforge.config import IMAPAccount, Settings, SMTPAccount
from mailforge.db.store import open_store
from mailforge.ui.pages import settings as settings_page
from mailforge.ui.pages.settings import ai as ai_pane

pytestmark = pytest.mark.asyncio


def _settings() -> Settings:
    return Settings(
        imap_accounts=[IMAPAccount(name="main", host="imap.example", username="inbox@main.example",
                                   site_id="main", auth_method="password")],
        smtp=SMTPAccount(host="smtp.example", username="inbox@main.example"),
    )


def _ids(user) -> dict[str, object]:
    return {e._props["id"]: e for e in user.client.elements.values() if "id" in e._props}


def _hosted_settings() -> Settings:
    from mailforge.config import AiHosted, AiSettings

    s = _settings()
    s.ai = AiSettings(backend="hosted", fallback="local", hosted=AiHosted(preset="minimax"))
    return s


async def _render(tmp_path, section, sub="", arg="", settings=None):
    store = open_store(tmp_path / f"{section}.db")
    settings = settings if settings is not None else _settings()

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
    store, root = await _render(tmp_path, "ai", settings=_hosted_settings())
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
    store, root = await _render(tmp_path, "ai", settings=_hosted_settings())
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



async def test_ai_pane_shows_status_four_levels_and_the_chosen_form(tmp_path):
    store, root = await _render(tmp_path, "ai", settings=_hosted_settings())
    async with user_simulation(root) as user:
        await user.open("/")
        els = list(user.client.elements.values())
        band = next(e for e in els if e._props.get("id") == "ai-status")
        text = " ".join(getattr(c, "_text", "") or "" for c in band.default_slot.children)
        assert band._props["data-state"] == "warn" and "Hosted service" in text and "api.minimax.io" in text
        assert "local model answers" in text  # the fallback is named
        radios = [e for e in els if e.tag == "input" and e._props.get("type") == "radio"
                  and e._props.get("name") == "ai-level-level"]
        assert [r._props["value"] for r in radios] == ["none", "local", "hosted", "platform"]
        assert [bool(r._props.get("checked")) for r in radios] == [False, False, True, False]
        hints = [e for e in els if "ui-check__hint" in e.classes]
        assert len(hints) == 4 and all(len(h._text) > 20 for h in hints)  # a sentence each
        ids = {e._props["id"] for e in els if "id" in e._props}
        assert {"ai-hosted-provider-c", "ai-hosted-url-c", "ai-hosted-model-c", "ai-hosted-key-c"} <= ids
        by_id = {e._props["id"]: e for e in els if "id" in e._props}
        bar = by_id["mf-savebar"]
        assert not bar.visible, "nothing differs from what is stored"
        key = by_id["ai-hosted-key-c"]
        for listener in list(key._event_listeners.values()):
            if listener.type == "change":
                events.handle_event(listener.handler, events.GenericEventArguments(
                    sender=key, client=key.client, args={"value": "sk-made-up"}))
        save = by_id["mf-savebar-save"]
        assert bar.visible, "a first typed key is a change"
        assert save._props.get("disabled") is True, "Save for a hosted service is locked until Test passes"
        assert any(getattr(c, "_text", "") == "Test it first, then save" for c in bar.default_slot.children)
    store.close()


async def test_ai_pane_no_ai_locks_the_model_features(tmp_path):
    from mailforge.config import AiSettings

    s = _settings()
    s.ai = AiSettings(backend="none")
    store, root = await _render(tmp_path, "ai", settings=s)
    async with user_simulation(root) as user:
        await user.open("/")
        els = list(user.client.elements.values())
        band = next(e for e in els if e._props.get("id") == "ai-status")
        assert band._props["data-state"] == "info"
        feature_ids = {f"{cid}-c" for _k, cid, _l, _h in ai_pane.FEATURES}
        switches = [e for e in els if e.tag == "input" and e._props.get("role") == "switch"
                    and e._props.get("id") in feature_ids]
        assert len(switches) == len(ai_pane.FEATURES) and all(sw._props.get("disabled") for sw in switches)
        assert not [e for e in els if e.tag == "input" and e._props.get("type") == "password"]  # nothing to key
        assert not any(e._props.get("id") == "ai-test" for e in els)
    store.close()


async def test_models_page_under_no_ai_says_so_instead_of_lm_studio_down(tmp_path):
    from types import SimpleNamespace

    from mailforge.config import AiSettings

    s = _settings()
    s.ai = AiSettings(backend="none")
    store = open_store(tmp_path / "models.db")
    bridge = SimpleNamespace(ai_disabled=True, model_id="m", embed_id="e", use_cloud=False)

    def root():
        settings_page.render_page("ai", "models", "", {}, store, s, bridge)

    async with user_simulation(root) as user:
        await user.open("/")
        await user.should_see("No AI is chosen: nothing is sent to a model.")
        els = list(user.client.elements.values())
        text = " ".join(str(getattr(e, "_text", "") or "") for e in els)
        assert "LM Studio is DOWN" not in text and "Settings → AI model" not in text
        assert any(e._props.get("href") == "/settings/ai" for e in els)
    store.close()


async def test_form_fields_keep_their_starting_value_out_of_the_props(tmp_path):
    """A starting value kept in the props is re-applied by the browser on every later update
    of the page, wiping what a person typed since (found driving the AI pane: a Test result
    reset the address field). Form fields get it once, after they are drawn."""
    store, root = await _render(tmp_path, "ai", settings=_hosted_settings())
    async with user_simulation(root) as user:
        await user.open("/")
        for cid in ("ai-hosted-url-c", "ai-hosted-model-c", "ai-hosted-provider-c"):
            el = next(e for e in user.client.elements.values() if e._props.get("id") == cid)
            assert not el._props.get("value"), cid
        sel = next(e for e in user.client.elements.values() if e._props.get("id") == "ai-hosted-provider-c")
        options = list(sel.default_slot.children)
        assert options and not any(e._props.get("selected") for e in options)
    store.close()
