"""Today's ``[llm]`` / ``[tagging]`` / ``[translation]`` keys -> the ``[ai]`` table.

One mapping, used by ``mailforge migrate`` (which writes the result) and by
:func:`mailforge.ai.registry.effective_ai` (which derives it in memory while a
config has no ``[ai]`` table yet). Pure functions over plain dicts; nothing here
reads or prints a secret (only the NAMES of environment variables are mapped).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Note:
    """One accounted-for key: ``action`` is mapped, kept or dropped."""

    key: str
    action: str
    detail: str = ""

    def line(self) -> str:
        return f"  {self.action:<7} {self.key}" + (f"  {self.detail}" if self.detail else "")


LLM_DEFAULTS: dict[str, Any] = {
    "lm_studio_host": "localhost:1234",
    "chat_model": "qwen/qwen3.6-35b-a3b",
    "api_key_env": "MAILFORGE_LLM_API_KEY",
    "primary": "local",
    "api_preset": "",
    "api_base_url": "",
    "api_model": "",
    "api_extra_body": {},
    "cloud_key_env": "MAILFORGE_CLOUD_API_KEY",
    "fallback_to_local": True,
}
#: [llm] keys that stay where they are: embeddings never go to a hosted model
#: and the other callers still read them until each one moves to ``mailforge.ai``.
LLM_KEPT = ("embedding_model", "embedding_base_url", "embedding_key_env", "ttl_seconds", "context_length")
LLM_KNOWN = set(LLM_DEFAULTS) | set(LLM_KEPT)


def local_base_url(host: str) -> str:
    """``host:port`` or a URL -> the OpenAI-compatible ``/v1`` base URL
    (``https://`` stays TLS: the key travels with every request)."""
    h = str(host or "").strip()
    scheme = "https" if h.lower().startswith("https://") else "http"
    for prefix in ("http://", "https://"):
        if h.lower().startswith(prefix):
            h = h[len(prefix):]
    return f"{scheme}://{h.rstrip('/')}/v1"


def map_legacy(
    llm: dict[str, Any] | None,
    tagging: dict[str, Any] | None,
    translation: dict[str, Any] | None,
    *,
    has_accounts: bool = True,
) -> tuple[dict[str, Any], list[Note]]:
    """Return the ``[ai]`` table (TOML-ready: no None values) and one note per key."""
    notes: list[Note] = []
    llm_present = llm is not None
    raw = dict(llm or {})
    v = {k: raw.get(k, d) for k, d in LLM_DEFAULTS.items()}

    primary = "api" if v["primary"] == "api" else "local"
    api_complete = bool(str(v["api_base_url"]).strip() or str(v["api_preset"]).strip()) and bool(
        str(v["api_model"]).strip() or str(v["api_preset"]).strip()
    )
    if not llm_present and not has_accounts:
        backend = "none"
        notes.append(Note("[llm]", "mapped", "no [llm] table and no mailbox: backend = none (no AI until chosen)"))
    elif primary == "api" and api_complete:
        backend = "hosted"
        notes.append(Note("llm.primary", "mapped", 'api -> backend = "hosted"'))
    else:
        backend = "local"
        if primary == "api":
            notes.append(Note("llm.primary", "mapped", 'api, but the API model is incomplete (as before, chat used the local server) -> backend = "local"'))
        else:
            notes.append(Note("llm.primary", "mapped", 'local -> backend = "local"'))
    fallback = "local" if (backend == "hosted" and v["fallback_to_local"]) else "none"
    notes.append(Note("llm.fallback_to_local", "mapped", f'{bool(v["fallback_to_local"])} -> fallback = "{fallback}"'))

    ai: dict[str, Any] = {"backend": backend, "fallback": fallback}
    ai["local"] = {
        "base_url": local_base_url(v["lm_studio_host"]),
        "model": str(v["chat_model"]),
        "key_env": str(v["api_key_env"]),
    }
    notes.append(Note("llm.lm_studio_host", "mapped", f'-> ai.local.base_url = "{ai["local"]["base_url"]}"'))
    notes.append(Note("llm.chat_model", "mapped", f'-> ai.local.model = "{ai["local"]["model"]}"'))
    notes.append(Note("llm.api_key_env", "mapped", f'name only -> ai.local.key_env = "{ai["local"]["key_env"]}"'))

    has_api = any(
        raw.get(k) for k in ("api_preset", "api_base_url", "api_model", "api_extra_body")
    ) or primary == "api"
    if has_api:
        hosted: dict[str, Any] = {
            "kind": "openai",
            "preset": str(v["api_preset"]),
            "base_url": str(v["api_base_url"]),
            "model": str(v["api_model"]),
            "key_env": str(v["cloud_key_env"]),
        }
        if v["api_extra_body"]:
            hosted["extra_body"] = dict(v["api_extra_body"])
        ai["hosted"] = hosted
        for old, new in (
            ("api_preset", "preset"), ("api_base_url", "base_url"), ("api_model", "model"),
            ("api_extra_body", "extra_body"), ("cloud_key_env", "key_env"),
        ):
            if old in raw or old == "cloud_key_env":
                detail = f"-> ai.hosted.{new}" + (" (name only)" if new == "key_env" else "")
                notes.append(Note(f"llm.{old}", "mapped", detail))
        notes.append(Note("keyring llm/api", "kept", "the hosted key stays in the OS keyring, never in the file"))
    else:
        for old in ("api_preset", "api_base_url", "api_model", "api_extra_body", "cloud_key_env"):
            if old in raw:
                notes.append(Note(f"llm.{old}", "kept", "empty, nothing to map"))

    for key in LLM_KEPT:
        if key in raw:
            notes.append(Note(f"llm.{key}", "kept", "stays in [llm] (embeddings never go to a hosted model)"))
    for key in sorted(set(raw) - LLM_KNOWN):
        notes.append(Note(f"llm.{key}", "kept", "unknown key, left untouched and not copied"))

    tg = dict(tagging or {})
    model_tags = bool(tg.get("model_enabled", False))
    notes.append(Note("tagging.model_enabled", "mapped", f"{model_tags} -> ai.features.tags (model part); [tagging] keeps its own copy"))
    if "model_route" in tg:
        notes.append(Note("tagging.model_route", "kept", "not copied: the route follows the backend; the tagger still reads it from [tagging]"))
    tr = dict(translation or {})
    tr_on = bool(tr.get("enabled", True))
    if "enabled" in tr:
        notes.append(Note("translation.enabled", "mapped", f"{tr_on} -> ai.features.translation"))
    ai["features"] = {
        "tags": model_tags,
        "needs": True,
        "summaries": False,
        "auto_drafts": False,
        "learning": True,
        "translation": tr_on,
    }
    notes.append(Note("ai.features", "mapped", "summaries and auto_drafts start off (they cost money per mail on hosted)"))
    return ai, notes
