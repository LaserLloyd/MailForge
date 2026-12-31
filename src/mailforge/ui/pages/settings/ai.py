"""Settings > AI: which model reads and drafts your mail, and where your mail text goes.

One setting with four levels (No AI, Local model, Hosted service, Platform). Choosing a
level shows that level's form; Save writes ``[ai]`` through :mod:`mailforge.ai.choice`.
A level that sends mail text to another machine can only be saved after a passed Test and
a confirmed disclosure for exactly those settings.
"""

from __future__ import annotations

import logging
from typing import Any

from nicegui import ui

from ....ai import choice as ch
from ....ai.registry import effective_ai
from ... import settings_kit as kit
from ._ctx import Ctx

log = logging.getLogger(__name__)

TITLE = "AI"
ICON = "auto_awesome"
HINT = "Where it runs and what it may do"
INTRO = "Choose what reads and drafts your mail, and where your mail text goes."

LEVEL_OPTIONS: list[tuple[str, str, str]] = [
    ("none", "No AI", "Rules sort your mail and nothing is ever sent to a model. Everything keeps working."),
    ("local", "Local model", "A model server on your own computer or network. Mail text stays with you."),
    ("hosted", "Hosted service",
     "A provider you pay or subscribe to (MiniMax, DeepSeek, OpenAI, Anthropic and others). "
     "The text of the mail it works on is sent to the provider."),
    ("platform", "Platform",
     "An agent platform's model endpoint. The mail text enters the platform's sessions and may stay in its memory."),
]


# ----------------------------------------------------------------------- status
def status_line(ai: Any) -> tuple[str, str]:
    """(band state, sentence): the current level and where mail text goes."""
    if ai.backend == "none":
        return "info", "No AI. Rules sort your mail and no mail text is sent to any model."
    if ai.backend == "local":
        host = _host(ai.local.base_url)
        return "ok", f"Local model{_model(ai.local.model)} on {host}. Mail text stays on your network."
    if ai.backend == "hosted":
        from ....ai.registry import hosted_preset

        base, model = hosted_preset(ai)
        extra = " If it fails, your local model answers." if ai.fallback == "local" else ""
        return "warn", (f"Hosted service{_model(model)} at {_host(base)}. "
                        f"Mail text is sent there, never held or quarantined mail.{extra}")
    base = ai.platform.base_url
    return "warn", (f"Platform{_model(ai.platform.model)} at {_host(base)}. Mail text is sent there and may be kept "
                    "in its sessions and memory. Held and quarantined mail is never sent.")


def _host(url: str) -> str:
    from urllib.parse import urlsplit

    return urlsplit(url).netloc or url or "an address that is not set"


def _model(model: str) -> str:
    return f" ({model})" if model.strip() else ""


def test_summary(res: Any) -> tuple[bool, str]:
    """(passed, one plain sentence) for a :class:`TestResult`."""
    if res.plan_limit:
        return False, "Plan limit reached. The provider says the plan or balance is used up."
    if res.passed:
        return True, f"Test passed: {res.model or 'the model'} answered with valid JSON in {res.latency_ms} ms."
    if not res.reachable:
        return False, res.detail or "Could not reach the server. Check the address."
    if not res.auth:
        return False, res.detail or "The server refused the key."
    if not res.model_ok:
        return False, res.detail or "The server does not know this model."
    return False, res.detail or "The model answered, but not with valid JSON for the task."


# ----------------------------------------------------------------------- page
def render(ctx: Ctx) -> None:
    settings = ctx.settings
    if getattr(settings, "llm", None) is None:
        kit.empty("AI is not configured", "This build has no AI settings.")
        return
    state: dict[str, Any] = {"sel": effective_ai(settings).backend, "gate": ch.Gate(), "note": ""}
    body = ui.element("div").style("display: contents")

    def build() -> None:
        body.clear()
        with body:
            _build(ctx, state, build)

    build()


def _build(ctx: Ctx, state: dict[str, Any], rebuild: Any) -> None:
    settings = ctx.settings
    ai = effective_ai(settings)
    kit.band(*status_line(ai), id="ai-status")

    with kit.section("Where the AI runs", "Pick one. You can change it at any time; nothing is sent anywhere "
                     "until you save a choice that sends mail text.", id="ai-backend"):
        picker(ctx, state, rebuild)

    _features(ctx, ai)
    with kit.card():
        with kit.row("Models", "What the model server offers, and which model answers.", id="ai-models"):
            kit.link_button("Open models", "/settings/ai/models")
    _advanced(ctx, ai)


class _LevelPart(kit.Part):
    """The chosen level and its form, as part of the pane's bar: it waits while the level or a
    field differs from what is stored (a first typed key counts)."""

    def __init__(self, form: kit.Form, *, level: str, stored: str, save: Any, discard: Any,
                 blocked: Any) -> None:
        self.form, self.level, self.stored = form, level, stored
        self._save, self._discard, self._blocked = save, discard, blocked

    def count(self) -> int:
        return (self.level != self.stored) + len(self.form.changed())

    def blocked(self) -> str:
        return self._blocked()

    async def save(self) -> str | None:
        return await self._save()

    def discard(self) -> None:
        self._discard()


def picker(ctx: Ctx, state: dict[str, Any], rebuild: Any) -> None:
    """The four level radios and the form of the chosen level (shared with the first-run wizard).

    ``state`` holds ``sel`` (the chosen level), ``gate`` and, optionally, ``prefill`` (url, model
    to offer for the local level) and ``after_save`` (called instead of ``rebuild`` once saved).
    Saving is the job of ``ctx.bar``, the pane's save bar."""
    holder: dict[str, Any] = {}

    def choose(level: str) -> None:
        state["sel"] = level
        state["gate"] = ch.Gate()
        slot = holder["slot"]
        slot.clear()
        with slot:
            _level_form(ctx, state, rebuild, discard)
        ctx.bar.draw()

    def discard() -> None:
        level = effective_ai(ctx.settings).backend
        ui.run_javascript(f"var e=document.querySelector('input[name=\"ai-level-level\"][value=\"{level}\"]');"
                          "if(e)e.checked=true;")
        form.now["level"] = level
        choose(level)

    form = kit.Form("ai-level")
    form.radios("level", "Level", LEVEL_OPTIONS, state["sel"], on_change=choose)
    holder["slot"] = slot = ui.element("div").classes("mf-stack").style("margin-top: var(--space-1)")
    with slot:
        _level_form(ctx, state, rebuild, discard)
    ctx.bar.draw()


# ----------------------------------------------------------------------- one level's form
def _level_form(ctx: Ctx, state: dict[str, Any], rebuild: Any, discard: Any) -> None:
    settings = ctx.settings
    ai = effective_ai(settings)
    level = state["sel"]
    gate: ch.Gate = state["gate"]
    form = kit.Form(f"ai-{level}", on_change=ctx.bar.draw)
    remote = level in ch.REMOTE_LEVELS
    holder: dict[str, Any] = {}

    with kit.card():
        if level == "none":
            with kit.row("No model is used", "Rules do the sorting. Switch on a model later when you want one.",
                         id="ai-none-note"):
                pass
        elif level == "local":
            pre_url, pre_model = state.get("prefill") or (ai.local.base_url, ai.local.model)
            form.text("url", "Server address", "Any OpenAI-compatible server, for example LM Studio or llama.cpp.",
                      value=pre_url, placeholder="http://localhost:1234/v1")
            form.text("model", "Model", "The model's name as the server lists it.", value=pre_model)
        elif level == "hosted":
            cur = ch.hosted_choice_of(ai)

            def fill(value: str) -> None:
                url, model = ch.hosted_defaults(value)
                form.set("url", url)
                form.set("model", model)

            form.select("provider", "Provider", "Fills in the address and a model for you.",
                        ch.HOSTED_CHOICES, cur, on_change=fill)
            form.text("url", "Provider address", "Leave it as filled in unless your provider says otherwise.",
                      value=ai.hosted.base_url or ch.hosted_defaults(cur)[0],
                      placeholder="https://api.example.com/v1")
            form.text("model", "Model", "The model's name as your provider lists it.",
                      value=ai.hosted.model or ch.hosted_defaults(cur)[1])
            form.text("key", "Key", "Kept in the system keyring, never in the settings file.",
                      type_="password", stored_secret=_key_stored(ai, "hosted"))
        else:
            form.text("url", "Platform address", "The platform's OpenAI-compatible address.",
                      value=ai.platform.base_url, placeholder="https://platform.example.com/v1")
            form.text("model", "Model", "The model or agent name the platform offers.", value=ai.platform.model)
            form.text("key", "Key", "Kept in the system keyring, never in the settings file.",
                      type_="password", stored_secret=_key_stored(ai, "platform"))
    res = kit.result(id="ai-result")
    holder["res"] = res
    if state.get("note"):
        kit.say(res, state["note"], True, clear_after=5.0)
        state["note"] = ""
    if level != "none":
        with kit.actions():
            kit.button("Test", "secondary", on_click=lambda: _test(), id="ai-test")
    if remote:
        kit.tag("Save unlocks after Test passes. You then see exactly what is sent before anything is saved.",
                "p", "dev-group-hint", id="ai-gate-note")

    def read(v: dict[str, Any]) -> tuple[ch.Choice, str]:
        c = ch.Choice(level=level, fallback=ai.fallback, timeout_s=ai.timeout_s,
                      price_in=ai.hosted.price_in_per_1m, price_out=ai.hosted.price_out_per_1m)
        if level == "local":
            c.local_url, c.local_model = str(v.get("url") or ""), str(v.get("model") or "")
        elif level == "hosted":
            c.hosted = str(v.get("provider") or "custom")
            c.hosted_url, c.hosted_model = str(v.get("url") or ""), str(v.get("model") or "")
            c.key = str(v.get("key") or "")
        elif level == "platform":
            c.platform_url, c.platform_model = str(v.get("url") or ""), str(v.get("model") or "")
            c.key = str(v.get("key") or "")
        return c, c.key

    async def _prepare() -> tuple[Any, Any, str, str] | None:
        """The candidate [ai], its backend and fingerprint from what is typed now; None after saying why not."""
        v = await form.values()
        c, typed = read(v)
        try:
            cand = ch.candidate(settings, c)
            if level == "hosted" and not (typed.strip() or _key_stored(cand, "hosted")):
                raise ValueError("enter the provider's key")
            why = ch.wrong_key(settings, cand, typed)
            if why:
                raise ValueError(why)
            backend = ch.backend_for(cand, typed) if level != "none" else None
        except ValueError as exc:
            why = f"Not saved: {kit.reason_of(exc)}" if holder.get("saving") else kit.reason_of(exc)
            holder["why"] = why
            if not holder.get("saving"):
                kit.say(res, why, False)
            return None
        return cand, backend, typed, ch.fingerprint(cand, typed)

    async def _test() -> None:
        holder["saving"] = False
        prep = await _prepare()
        if prep is None:
            return
        cand, backend, typed, fp = prep
        kit.say(res, "Testing with one made-up mail. Nothing of yours is sent.", None)
        result = await backend.test()
        ok, text = test_summary(result)
        gate.tested = fp if ok else ""
        gate.confirmed = ""
        kit.say(res, text, ok)
        ctx.bar.draw()

    async def _save() -> str | None:
        holder["saving"] = True
        prep = await _prepare()
        if prep is None:
            return holder.get("why")
        cand, backend, typed, fp = prep
        if remote:
            if gate.tested != fp:
                return "Not saved: " + ch.may_save(cand, fp, gate)

            def confirmed() -> None:
                why = _commit(cand, typed, fp, backend)
                if why:
                    ctx.bar.fail(why)

            _disclosure_dialog(backend, confirmed)  # nothing is saved until it is confirmed
            return None
        return _commit(cand, typed, fp, backend)

    def _commit(cand: Any, typed: str, fp: str, backend: Any) -> str | None:
        if remote:
            gate.confirmed = fp
            why = ch.may_save(cand, fp, gate)
            if why:
                return f"Not saved: {why}"
        snap = ch.snapshot(settings)
        try:
            if typed.strip():
                _store_key(level, typed)
            kit.persist(settings, lambda: ch.apply(settings, cand), lambda: ch.restore(settings, snap))
        except Exception as exc:  # noqa: BLE001 - shown, state rolled back
            return f"Not saved: {kit.reason_of(exc)}"
        _bridge_follows(ctx)
        state["note"] = "Saved."
        form.reset()
        form.on_change = None
        ctx.bar.parts.pop("ai", None)
        ctx.bar.draw()
        (state.get("after_save") or rebuild)()
        return None

    ctx.bar.add("ai", _LevelPart(
        form, level=level, stored=ai.backend, save=_save, discard=discard,
        blocked=lambda: "Test it first, then save" if remote and gate.tested == "" else ""))


def _key_stored(ai: Any, level: str) -> bool:
    try:
        if level == "hosted":
            from ....llm.providers import resolve_api_key
            from types import SimpleNamespace

            return bool(resolve_api_key(SimpleNamespace(cloud_key_env=ai.hosted.key_env)))
        from ....llm.providers import resolve_platform_key

        return bool(resolve_platform_key(ai.platform.key_env))
    except Exception:  # noqa: BLE001 - no keyring: no stored key
        return False


def _store_key(level: str, value: str) -> None:
    from ....llm.providers import store_api_key, store_platform_key

    (store_api_key if level == "hosted" else store_platform_key)(value)


def _bridge_follows(ctx: Ctx) -> None:
    apply = getattr(ctx.bridge, "apply_settings", None)
    if callable(apply):  # live: the next mail uses the new choice, no restart
        apply(ctx.settings)


# ----------------------------------------------------------------------- disclosure
def _disclosure_dialog(backend: Any, on_confirm: Any) -> None:
    """Before mail text leaves this machine: where it goes and exactly what is sent."""
    d = ch.disclosure_lines(backend)
    where = d["host"] or "the provider"
    with ui.dialog() as dialog, ui.card().classes("bb-card").style("width: min(520px, 94vw); padding: 18px"):
        ui.label(f"Send mail text to {where}?").classes("text-h6").props("id=ai-disclosure-title")
        ui.label("If you save, the AI sends this much of each mail it works on:").classes("text-body2")
        with ui.element("ul").props("id=ai-disclosure-fields"):
            for f in d["fields"]:
                kit.tag(f, "li", "text-body2", data_field="1")
        ui.label(d["never"]).classes("text-body2").props("id=ai-disclosure-never")
        for note in d["notes"]:
            ui.label(note).classes("text-body2")
        if d["per100"] is not None:
            ui.label(f"About {d['per100']:.4f} USD per 100 mails, from the prices you entered.").classes("text-body2")
        else:
            ui.label("Cost: ask your provider; you pay it, not MailForge. Prices can be entered under Advanced.") \
                .classes("text-body2")
        with ui.row().classes("justify-end w-full").style("gap: 8px; margin-top: 12px"):
            ui.button("Cancel", on_click=dialog.close).props("flat no-caps id=ai-disclosure-cancel")

            def go() -> None:
                dialog.close()
                on_confirm()

            ui.button(f"Send mail text to {where}", on_click=go).props("no-caps color=primary id=ai-disclosure-ok")
    dialog.open()


# ----------------------------------------------------------------------- features
FEATURES: list[tuple[str, str, str, str]] = [
    # (key, id, label, hint)
    ("tags", "ai-tag-model", "Ask a model about mail the rules are unsure of",
     "The model sees the sender, the subject, the first 700 characters and the attachment names. "
     "Never attachments, never held mail. Model tags never file mail by themselves."),
    ("needs", "ai-needs", "Work out what each mail needs from you",
     "Rules decide first. The model only helps with mail they are unsure about."),
    ("summaries", "ai-summaries", "One-line summaries",
     "A short line for each mail. On a hosted service every summary costs a little."),
    ("auto_drafts", "ai-auto-drafts", "Prepare reply drafts ahead of time",
     "Only for mail that needs a reply. A draft is never sent without you. Off: a draft is written when you "
     "ask for one."),
    ("hosted_unscreened", "ai-hosted-unscreened", "Let a hosted service read all ordinary mail",
     "Off: it only gets mail the screening recognised as about your site. On: also the rest that is not held. "
     "Has no effect with a local model."),
    ("learning", "ai-learning", "Learn from the replies you edit",
     "Notes about your wording are stored on this computer."),
    ("translation", "ai-translate", "Translate mail that is not in English",
     "The English text is shown under the original, for you only."),
]


def _features(ctx: Ctx, ai: Any) -> None:
    settings = ctx.settings
    locked = ai.backend == "none"

    def setter(key: str):
        def _set(v: bool) -> None:
            snap = ch.snapshot(settings)

            def apply() -> None:
                cur = effective_ai(settings).model_copy(deep=True)
                setattr(cur.features, key, bool(v))
                ch.apply(settings, cur)

            kit.persist(settings, apply, lambda: ch.restore(settings, snap))
        return _set

    with kit.section("What the AI may do", "Each switch applies at once. Quarantined mail is never given to any AI.",
                     id="ai-features"):
        with kit.card():
            for key, cid, label, hint in FEATURES:
                badges = (("idle", "Needs an AI level"),) if locked else ()
                kit.switch_row(label, hint, id=cid, value=bool(getattr(ai.features, key)) and not locked,
                               on_change=setter(key), disabled=locked, badges=badges)


# ----------------------------------------------------------------------- advanced
def _advanced(ctx: Ctx, ai: Any) -> None:
    settings = ctx.settings
    tr = getattr(settings, "translation", None)

    def setter(obj: Any, attr: str, cast=lambda v: v):
        def _set(v: Any) -> None:
            old = getattr(obj, attr)
            kit.persist(settings, lambda: setattr(obj, attr, cast(v)), lambda: setattr(obj, attr, old))
        return _set

    def ai_setter(attr: str, cast):
        def _set(v: Any) -> None:
            snap = ch.snapshot(settings)

            def apply() -> None:
                cur = effective_ai(settings).model_copy(deep=True)
                setattr(cur, attr, cast(v))
                ch.apply(settings, cur)

            kit.persist(settings, apply, lambda: ch.restore(settings, snap))
            _bridge_follows(ctx)
        return _set

    with kit.more("adv", "Advanced", "If the model fails, time limit, how much text it keeps in mind, translation",
                  id="ai-advanced"):
        with kit.card():
            kit.select_row("If the chosen model fails", "Hosted and platform levels can fall back to your local model. "
                           "Mail text then goes to the local server instead.", id="ai-fallback",
                           options={"none": "Use rules only", "local": "Ask my local model"}, value=ai.fallback,
                           on_save=ai_setter("fallback", str))
            kit.number_row("Wait for an answer (seconds)", "After this long a request counts as unavailable "
                           "and the rules take over.", id="ai-timeout", value=int(ai.timeout_s), minimum=5, maximum=600,
                           on_save=ai_setter("timeout_s", float))
            llm = settings.llm
            kit.number_row("How much the AI keeps in mind (tokens)", "The local model's context length. More "
                           "needs more memory.",
                           id="ai-context", value=int(llm.context_length), minimum=1024, maximum=1_000_000,
                           on_save=setter(llm, "context_length", int))
            if tr is not None:
                kit.switch_row("Also translate mail held for review",
                               "Off: held mail reaches no model at all. On: your own local model may translate it "
                               "for you, never a hosted one.", id="ai-translate-held", value=bool(tr.held_mail),
                               on_change=setter(tr, "held_mail", bool))
                kit.switch_row("Translate on the local server only",
                               "Never send mail text to a provider for translation.",
                               id="ai-translate-local", value=bool(tr.local_only),
                               on_change=setter(tr, "local_only", bool))
                kit.number_row("Translate mail from the last (days)", "Older mail can still be translated "
                               "from the message itself.", id="ai-translate-days",
                               value=int(tr.backfill_days), minimum=0, maximum=365,
                               on_save=setter(tr, "backfill_days", int))
                kit.number_row("Longest text translated (characters)", "The rest of a longer mail stays as it is.", id="ai-translate-chars",
                               value=int(tr.max_chars), minimum=500, maximum=20000,
                               on_save=setter(tr, "max_chars", int))
