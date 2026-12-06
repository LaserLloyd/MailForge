"""Settings > AI: which model reads and drafts your mail, and what it is allowed to see."""

from __future__ import annotations

import logging
from typing import Any

from nicegui import ui

from ... import settings_kit as kit
from ._ctx import Ctx

log = logging.getLogger(__name__)

TITLE = "AI"
ICON = "smart_toy"
INTRO = "Choose what reads and drafts your mail, and which mail it may see."


def apply_backend_choice(settings: Any, *, primary: str, preset: str, url: str, model: str, fallback: bool) -> None:
    """Write the page's choice into ``[llm]`` and into ``[ai]`` (which wins at the
    next start when it exists), so a saved change is never undone by a restart."""
    from ....ai.registry import sync_ai_from_llm
    from ....llm.providers import PRESETS as P

    llm = settings.llm
    if preset != str(getattr(llm, "api_preset", "") or ""):
        po = P.get(preset)
        llm.api_extra_body = dict(po.extra_body) if po else {}
    llm.primary = "api" if primary == "api" else "local"
    llm.api_preset = preset
    llm.api_base_url = url
    llm.api_model = model
    llm.fallback_to_local = bool(fallback)
    sync_ai_from_llm(settings)


def render(ctx: Ctx) -> None:
    settings = ctx.settings
    llm = getattr(settings, "llm", None)
    if llm is None:
        kit.empty("AI is not configured", "This build has no AI settings.")
        return

    from ....llm.providers import PRESETS, resolve_api_key

    api = str(getattr(llm, "primary", "local") or "local") == "api"
    key_stored = bool(resolve_api_key(llm))
    if api:
        kit.band("info", "Mail text is sent to your chosen provider. Quarantined mail never is.")
    else:
        kit.band("ok", "Everything runs on your own model server. Mail text stays on your network.")

    _backend_form(ctx, llm, PRESETS, key_stored)
    _features(ctx)
    with kit.section("Models", "What the model server offers, and which models MailForge uses.",
                     id="ai-models"):
        with kit.card():
            with kit.row("Models", "See what is installed and which model answers.", id="ai-models-link") as _:
                ui.link("Open models", "/settings/ai/models").classes("btn-secondary")
    _advanced(ctx)


def _backend_form(ctx: Ctx, llm: Any, presets: dict, key_stored: bool) -> None:
    settings = ctx.settings
    form = kit.Form("ai")
    res_holder: dict[str, Any] = {}
    cur_preset = str(getattr(llm, "api_preset", "") or "custom")
    if cur_preset not in presets:
        cur_preset = "custom"

    with kit.section("Where the AI runs", "A model server on your own network is private and has no "
                     "per-use cost. A hosted provider needs no hardware, but the text of the mail it "
                     "works on is sent to it.", id="ai-backend"):
        form.radios("primary", "Where the AI runs", [
            ("local", "Local server", "Your own model server. Mail text stays on your network."),
            ("api", "API provider", "A hosted model. The text of the mail it works on is sent to the provider."),
        ], str(getattr(llm, "primary", "local") or "local"))
        with kit.card():
            form.select("preset", "Provider", "Fills in the address and model for you.",
                        {k: v.label for k, v in presets.items()}, cur_preset)
            form.text("base", "Provider address", "The API base URL.", value=str(getattr(llm, "api_base_url", "") or ""),
                      placeholder="https://api.example.com/v1")
            form.text("model", "Model", "", value=str(getattr(llm, "api_model", "") or ""))
            form.text("key", "API key", "Kept in the system keyring, never in the settings file.",
                      type_="password", stored_secret=key_stored)
            form.switch("fallback", "Use the local server if the provider fails",
                        "When a limit is reached or the provider is offline.",
                        bool(getattr(llm, "fallback_to_local", True)))
        res = kit.result(id="ai-result")
        res_holder["res"] = res
        with kit.actions():
            kit.button("Test connection", "secondary", on_click=lambda: _test())
            kit.button("Save", "primary", on_click=lambda: _save())

    async def _test() -> None:
        from ....llm.bridge import LMStudioBridge
        from ....llm.providers import PRESETS as P, resolve_api_key as rk, validate_base_url

        res = res_holder["res"]
        v = await form.values()
        try:
            url = validate_base_url(str(v.get("base") or ""))
        except ValueError as e:
            kit.say(res, str(e), False)
            return
        k = str(v.get("key") or "").strip() or rk(llm)
        if not k:
            kit.say(res, "Enter an API key first.", False)
            return
        chosen = P.get(str(v.get("preset") or ""))
        probe = LMStudioBridge(
            host="127.0.0.1:9", model_id="-", embed_id="-", timeout=40.0, cloud_base_url=url,
            cloud_model=str(v.get("model") or "").strip(), cloud_key=k,
            cloud_extra_body=dict(chosen.extra_body) if chosen else {}, primary="api",
            fallback_to_local=False)
        kit.say(res, "Testing...", None)
        answer = await probe.chat([{"role": "user", "content": "Reply with the single word OK."}],
                                  temperature=0.0)
        if answer:
            kit.say(res, f"{probe.cloud_model} answered.", True)
        else:
            kit.say(res, "No answer. Check the address, the model name and the key.", False)

    async def _save() -> None:
        from ....llm.providers import PRESETS as P, resolve_api_key as rk, store_api_key, validate_base_url

        res = res_holder["res"]
        v = await form.values()
        old = {a: getattr(llm, a) for a in ("primary", "api_preset", "api_base_url", "api_model",
                                            "api_extra_body", "fallback_to_local")}
        try:
            primary = "api" if str(v.get("primary")) == "api" else "local"
            chosen_id = str(v.get("preset") or "custom")
            url = str(v.get("base") or "").strip()
            name = str(v.get("model") or "").strip()
            new_key = str(v.get("key") or "").strip()
            if primary == "api" or url:
                url = validate_base_url(url)
            if primary == "api" and not name:
                raise ValueError("enter the model name")
            if primary == "api" and not (new_key or rk(llm)):
                raise ValueError("enter the provider's API key")
            if new_key:
                store_api_key(new_key)
                form.clear("key")

            ai_before = settings.ai.model_copy(deep=True) if getattr(settings, "ai", None) is not None else None

            def apply() -> None:
                apply_backend_choice(settings, primary=primary, preset=chosen_id, url=url, model=name,
                                     fallback=bool(v.get("fallback")))

            def revert() -> None:
                for a, val in old.items():
                    setattr(llm, a, val)
                if ai_before is not None:
                    settings.ai = ai_before

            kit.persist(settings, apply, revert)
            configure = getattr(ctx.bridge, "configure_cloud", None)
            if callable(configure):  # live: the next mail uses the new model, no restart
                configure(base_url=url, model=name, key=rk(llm) if primary == "api" else "",
                          extra_body=llm.api_extra_body, primary=primary,
                          fallback_to_local=llm.fallback_to_local)
        except (ValueError, kit.SaveError) as e:
            kit.say(res, f"Not saved: {kit.reason_of(e)}", False)
            return
        kit.say(res, "Saved.", True, clear_after=4.0)


def _features(ctx: Ctx) -> None:
    settings = ctx.settings
    tr = getattr(settings, "translation", None)
    tg = getattr(settings, "tagging", None)

    def setter(obj: Any, attr: str, cast=lambda v: v):
        def _set(v: Any) -> None:
            old = getattr(obj, attr)
            kit.persist(settings, lambda: setattr(obj, attr, cast(v)), lambda: setattr(obj, attr, old))
        return _set

    with kit.section("What the AI may do", "Each switch applies at once. Quarantined mail is never given "
                     "to any AI.", id="ai-features"):
        with kit.card():
            if tr is not None:
                kit.switch_row("Translate mail that is not in English",
                               "The English text is shown under the original, for you only.",
                               id="ai-translate", value=bool(tr.enabled), on_change=setter(tr, "enabled", bool))
                kit.switch_row("Also translate mail held for review",
                               "Held mail stays withheld from every AI that can act. Turn this off to keep it "
                               "away from all AI.", id="ai-translate-held", value=bool(tr.include_held),
                               on_change=setter(tr, "include_held", bool))
                kit.switch_row("Translate on the local server only",
                               "Never send mail text to a provider for translation.",
                               id="ai-translate-local", value=bool(tr.local_only),
                               on_change=setter(tr, "local_only", bool))
            if tg is not None:
                kit.switch_row("Ask a model about mail the rules are unsure of",
                               "The model sees the sender, the subject, the first 700 characters and the "
                               "attachment names. Never attachments, never held mail. Model tags never file "
                               "mail by themselves.", id="ai-tag-model", value=bool(tg.model_enabled),
                               on_change=setter(tg, "model_enabled", bool))
                kit.select_row("Which model tags mail", "Local is free. The API route is billed by your "
                               "provider.", id="ai-tag-route",
                               options={"local": "Local server (free)", "api": "API model (billed)"},
                               value=str(tg.model_route), on_save=setter(tg, "model_route", str))


def _advanced(ctx: Ctx) -> None:
    settings = ctx.settings
    tr = getattr(settings, "translation", None)

    def setter(obj: Any, attr: str, cast=lambda v: v):
        def _set(v: Any) -> None:
            old = getattr(obj, attr)
            kit.persist(settings, lambda: setattr(obj, attr, cast(v)), lambda: setattr(obj, attr, old))
        return _set

    if tr is not None:
        with kit.more("adv", "Advanced: how much is translated", "How far back and how long."):
            with kit.card():
                kit.number_row("Translate mail from the last (days)", "Older mail can still be translated "
                               "from the message itself.", id="ai-translate-days",
                               value=int(tr.backfill_days), minimum=0, maximum=365,
                               on_save=setter(tr, "backfill_days", int))
                kit.number_row("Longest text translated (characters)", "", id="ai-translate-chars",
                               value=int(tr.max_chars), minimum=500, maximum=20000,
                               on_save=setter(tr, "max_chars", int))
