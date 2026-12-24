"""What the AI settings page decides, as plain functions (no UI, no network).

The page reads its form into a :class:`Choice`; this module turns it into an
``[ai]`` table, says whether it may be saved, applies it to the settings and keeps
the older ``[llm]`` / ``[tagging]`` keys in step for the callers that still read them.
Nothing here reads or stores a secret: the key travels as a separate argument.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from ..config import AiSettings
from ..llm.providers import PRESETS, validate_remote_url
from .registry import ANTHROPIC_BASE_URL, KeyFor, _plain_url, build_backend, default_key_for, effective_ai

LEVELS = ("none", "local", "hosted", "platform")
REMOTE_LEVELS = ("hosted", "platform")

#: What the hosted drop-down offers: (value, label). "custom" is any OpenAI-style
#: service; "custom-anthropic" is any service that speaks the Messages format.
HOSTED_CHOICES: dict[str, str] = {
    **{k: v.label for k, v in PRESETS.items() if k != "custom"},
    "anthropic": "Anthropic (Claude)",
    "custom": "Other (OpenAI-style)",
    "custom-anthropic": "Other (Anthropic-style)",
}


def hosted_choice_of(ai: AiSettings) -> str:
    """The drop-down value for the stored hosted settings."""
    preset = ai.hosted.preset.strip().lower()
    if ai.hosted.kind == "anthropic":
        return "anthropic" if preset == "anthropic" else "custom-anthropic"
    return preset if preset in PRESETS else "custom"


def hosted_defaults(choice: str) -> tuple[str, str]:
    """(base URL, model) a preset fills in; empty strings for 'other'."""
    if choice == "anthropic":
        return ANTHROPIC_BASE_URL, ""
    po = PRESETS.get(choice)
    return (po.base_url, po.model) if po and choice != "custom" else ("", "")


@dataclass
class Choice:
    """The page's form, as typed. ``key`` is only what was typed just now."""

    level: str = "none"
    fallback: str = "none"
    local_url: str = ""
    local_model: str = ""
    hosted: str = "minimax"
    hosted_url: str = ""
    hosted_model: str = ""
    platform_url: str = ""
    platform_model: str = ""
    key: str = ""
    timeout_s: float | None = None
    price_in: float | None = None
    price_out: float | None = None


def candidate(settings: Any, c: Choice) -> AiSettings:
    """The ``[ai]`` table that saving ``c`` would write. ``ValueError`` (plain words)
    when the choice cannot work. The settings object is not touched."""
    if c.level not in LEVELS:
        raise ValueError("choose one of the four levels")
    ai = effective_ai(settings).model_copy(deep=True)
    ai.backend = c.level  # type: ignore[assignment]
    if c.level in REMOTE_LEVELS:  # the other levels have no fallback: the stored choice waits for the way back
        ai.fallback = "local" if c.fallback == "local" else "none"
    if c.timeout_s is not None:
        ai.timeout_s = float(c.timeout_s)
    if c.level == "local":
        ai.local.base_url = _plain_url(c.local_url)
        ai.local.model = c.local_model.strip()
    elif c.level == "hosted":
        if c.hosted not in HOSTED_CHOICES:
            raise ValueError("choose a provider")
        kind = "anthropic" if c.hosted in ("anthropic", "custom-anthropic") else "openai"
        preset = "custom" if c.hosted == "custom-anthropic" else c.hosted
        old_preset = ai.hosted.preset.strip().lower()
        ai.hosted.kind = kind  # type: ignore[assignment]
        ai.hosted.preset = preset
        ai.hosted.base_url = c.hosted_url.strip()
        ai.hosted.model = c.hosted_model.strip()
        if preset != old_preset or not ai.hosted.extra_body:
            po = PRESETS.get(preset)
            ai.hosted.extra_body = dict(po.extra_body) if po and kind == "openai" else {}
        if c.price_in is not None and c.price_in < 0 or c.price_out is not None and c.price_out < 0:
            raise ValueError("a price cannot be negative")
        ai.hosted.price_in_per_1m, ai.hosted.price_out_per_1m = c.price_in, c.price_out
        from .registry import hosted_preset

        base, model = hosted_preset(ai)
        if not base:
            raise ValueError("enter the provider's address")
        validate_remote_url(base)
        if not model:
            raise ValueError("enter the model name")
    elif c.level == "platform":
        ai.platform.base_url = c.platform_url.strip()
        ai.platform.model = c.platform_model.strip()
        if not ai.platform.base_url:
            raise ValueError("enter the platform's address")
        validate_remote_url(ai.platform.base_url)
        if not ai.platform.model:
            raise ValueError("enter the model name")
    return ai


def key_source(typed: str) -> KeyFor:
    """A key lookup that prefers what was just typed over what is stored."""
    typed = typed.strip()

    def key_for(level: str, ai: AiSettings) -> str:
        return typed if (typed and level != "local") else default_key_for(level, ai)

    return key_for


def wrong_key(settings: Any, ai: AiSettings, typed: str = "") -> str:
    """Why the key at hand must not go to the chosen server ("" = it may): it was saved for
    another one. A key goes to its own service only."""
    import os
    from urllib.parse import urlsplit

    from ..llm.bridge import SHARED_API_KEY_ENV
    from ..secrets import credential_state
    from .registry import hosted_preset

    def host(a: AiSettings) -> str:
        url = {"hosted": lambda: hosted_preset(a)[0], "platform": lambda: a.platform.base_url,
               "local": lambda: a.local.base_url}[ai.backend]()
        return (urlsplit(url.strip()).hostname or "").lower()

    if ai.backend == "none":
        return ""
    before, now = host(effective_ai(settings)), host(ai)
    if not before or before == now:
        return ""
    if ai.backend == "local":
        names = (ai.local.key_env, SHARED_API_KEY_ENV)
        if any((os.environ.get(n) or "").strip() for n in names if n) or credential_state("llm", "local") == "missing":
            return ""
        return f"the saved key belongs to {before}: with the password store unlocked, remove it under Settings, Passwords and keys first, then change the address"
    env = ai.hosted.key_env if ai.backend == "hosted" else ai.platform.key_env
    if env and (os.environ.get(env) or "").strip():
        return (f"the key in the environment variable {env} belongs to {before} and would be used for {now}: "
                "remove the variable where the service's environment is set, restart, then enter the new key here")
    return "" if typed.strip() else f"enter the key for {now}: the saved one belongs to {before}"


def backend_for(ai: AiSettings, typed_key: str = "") -> Any:
    """The backend the candidate would use (for Test and the disclosure text)."""
    return build_backend(ai.backend, ai, key_source(typed_key))


def fingerprint(ai: AiSettings, typed_key: str = "") -> str:
    """What a passed Test and a confirmed disclosure are about. Any change to the
    level, the server, the model or the key makes it differ, so the Test must be run again."""
    part = {
        "level": ai.backend,
        "local": [ai.local.base_url, ai.local.model],
        "hosted": [ai.hosted.kind, ai.hosted.preset, ai.hosted.base_url, ai.hosted.model],
        "platform": [ai.platform.base_url, ai.platform.model],
        "key": hashlib.sha256(typed_key.strip().encode()).hexdigest()[:16] if typed_key.strip() else "stored",
    }
    return hashlib.sha256(json.dumps(part, sort_keys=True).encode()).hexdigest()


@dataclass
class Gate:
    """What the person has done on this page: the one Test that passed and the one
    disclosure that was confirmed, each remembered by fingerprint."""

    tested: str = ""
    confirmed: str = ""


def may_save(ai: AiSettings, fp: str, gate: Gate) -> str:
    """Why this choice may not be saved yet ("" = it may). Levels that send mail text
    to another machine need a passed Test and a confirmed disclosure for exactly this choice."""
    if ai.backend not in REMOTE_LEVELS:
        return ""
    if gate.tested != fp:
        return "Run Test first: it has to pass for these exact settings."
    if gate.confirmed != fp:
        return "Confirm what is sent before saving."
    return ""


# ------------------------------------------------------------------ disclosure text
def disclosure_lines(backend: Any) -> dict[str, Any]:
    """Everything the confirmation dialog says, from the backend's own disclosure."""
    d = backend.disclosure()
    per100 = None
    if d.remote:
        from ..triage.model_tagger import BATCH, CHARS_PER_TOKEN, EXCERPT_CHARS, OUTPUT_TOKENS_PER_MAIL, PROMPT_OVERHEAD_TOKENS

        tin = int((EXCERPT_CHARS + 240) / CHARS_PER_TOKEN) + PROMPT_OVERHEAD_TOKENS // BATCH
        per100 = backend.estimate(100 * tin, 100 * OUTPUT_TOKENS_PER_MAIL)
    return {
        "level": d.level, "host": d.host, "remote": d.remote, "fields": list(d.fields),
        "never": "Quarantined and held mail is never sent." if d.quarantined_never_sent else "",
        "notes": [n for n in d.notes if "Quarantined" not in n],
        "per100": per100,
    }


# ------------------------------------------------------------------ applying
def sync_llm_from_ai(settings: Any) -> None:
    """Keep the older ``[llm]`` keys in step with ``[ai]`` for callers that still read
    them (the reverse of ``registry.sync_ai_from_llm``). ``[ai]`` is what decides."""
    ai, llm = settings.ai, settings.llm
    url = ai.local.base_url.strip().rstrip("/")
    if url.endswith("/v1"):
        url = url[:-3]
    llm.lm_studio_host = url if url.lower().startswith("https://") else url.removeprefix("http://")
    if ai.local.model.strip():
        llm.chat_model = ai.local.model.strip()
    llm.fallback_to_local = ai.fallback == "local"
    h = ai.hosted
    if ai.backend == "hosted" and h.kind == "openai":
        llm.primary = "api"
        llm.api_preset = h.preset
        llm.api_base_url = h.base_url
        llm.api_model = h.model
        llm.api_extra_body = dict(h.extra_body)
    else:  # none, local, platform and the Anthropic style: the older paths use the local server
        llm.primary = "local"


def apply(settings: Any, ai: AiSettings) -> None:
    """Make ``ai`` the live choice: ``[ai]``, the older keys and the tagging switch (never the tagging route)."""
    settings.ai = ai
    sync_llm_from_ai(settings)
    tg = getattr(settings, "tagging", None)
    if tg is not None:
        tg.model_enabled = bool(ai.features.tags)
    tr = getattr(settings, "translation", None)
    if tr is not None:
        tr.enabled = bool(ai.features.translation)


def snapshot(settings: Any) -> dict[str, Any]:
    """Everything :func:`apply` may change, to put back when a save fails."""
    out: dict[str, Any] = {"ai": settings.ai.model_copy(deep=True) if settings.ai is not None else None,
                           "llm": settings.llm.model_copy(deep=True)}
    for name in ("tagging", "translation"):
        obj = getattr(settings, name, None)
        out[name] = obj.model_copy(deep=True) if obj is not None else None
    return out


def restore(settings: Any, snap: dict[str, Any]) -> None:
    settings.ai = snap["ai"]
    for name in ("llm", "tagging", "translation"):
        if snap.get(name) is not None:
            setattr(settings, name, snap[name])


def set_no_ai_if_unset(settings: Any) -> bool:
    """Write ``[ai] backend = none`` when the config has no ``[ai]`` table. Without one the
    older ``[llm]`` keys decide, and their defaults point at a local server, so a first mailbox
    would start sending mail text to a model nobody chose. True when it wrote. A level the
    person already chose is never touched. Raises on a save failure (state put back)."""
    if getattr(settings, "ai", None) is not None:
        return False
    snap = snapshot(settings)
    try:
        apply(settings, candidate(settings, Choice(level="none")))
        settings.assert_invariants()
        settings.save()
    except Exception:
        restore(settings, snap)
        raise
    return True
