"""Settings -> backend (+ optional fallback), and the task runner that applies
the degradation order: backend, then fallback, then the no-AI path."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Callable

from ..config import AiSettings
from ..llm.providers import PRESETS, resolve_api_key, resolve_platform_key, validate_remote_url
from .anthropic_compat import AnthropicCompatBackend
from .base import Backend, TaskResult
from .legacy import map_legacy
from .none import NoneBackend
from .openai_compat import OpenAICompatBackend
from .tasks import get_task

log = logging.getLogger(__name__)

#: Hosted presets: the OpenAI-style ones come from ``llm.providers``; the
#: Anthropic-compatible one speaks the Messages API.
ANTHROPIC_BASE_URL = "https://api.anthropic.com"

#: A spent plan window is not asked again for this long.
PLAN_LIMIT_PAUSE_S = 3600.0

#: Plan-window pauses are process-wide: every chain (and so every caller) that
#: reaches the same endpoint and model stops asking while the window is spent.
_PLAN_PAUSES: dict[tuple[str, str, str], float] = {}


def _identity(backend: Any) -> tuple[str, str, str]:
    return (str(getattr(backend, "level", "")), str(getattr(backend, "base_url", "")), str(getattr(backend, "model", "")))


def reset_plan_pauses() -> None:
    """Forget every plan pause (tests; an owner pressing 'try again')."""
    _PLAN_PAUSES.clear()


FEATURE_OF_TASK = {"tag": "tags", "needs": "needs", "summary": "summaries", "learn": "learning"}


def effective_ai(settings: Any) -> AiSettings:
    """The ``[ai]`` settings: as written, or derived from ``[llm]`` while the
    config has no ``[ai]`` table (an unmigrated file behaves as it always did)."""
    ai = getattr(settings, "ai", None)
    if ai is not None:
        return ai
    llm = settings.llm.model_dump(mode="json")
    tagging = {"model_enabled": settings.tagging.model_enabled}
    translation = {"enabled": settings.translation.enabled}
    data, _notes = map_legacy(llm, tagging, translation, has_accounts=True)
    return AiSettings.model_validate(data)


def hosted_may_read(settings: Any, status: Any) -> bool:
    """Whether arriving mail with this screening status may go to a hosted or platform model
    without the owner asking for it: mail screened as content, and the rest that is not held
    only when he switched ``hosted_unscreened`` on."""
    from ..security.inbound_screening import ai_may_read, normalize_status

    if not ai_may_read(status):
        return False
    return normalize_status(status) == "CONTENT" or bool(effective_ai(settings).features.hosted_unscreened)


def sync_ai_from_llm(settings: Any) -> None:
    """After the older settings page changed ``[llm]``, write the same choice into
    ``[ai]`` so the two agree at the next start (``[ai]`` wins when it exists).
    Only the backend, the fallback and the hosted route move; the local server,
    the features and the hosted price/kind-specific extras stay as they were."""
    ai = getattr(settings, "ai", None)
    if ai is None:
        return
    llm = settings.llm.model_dump(mode="json")
    mapped, _notes = map_legacy(llm, {}, {}, has_accounts=True)
    ai.backend = mapped["backend"]
    ai.fallback = mapped["fallback"]
    if "hosted" in mapped:
        h = mapped["hosted"]
        ai.hosted.kind = "openai"
        for key in ("preset", "base_url", "model", "extra_body"):
            setattr(ai.hosted, key, h.get(key, getattr(ai.hosted, key)))


def _plain_url(url: str) -> str:
    """A local server's URL: https anywhere, or plain http only on this machine
    or a private network (the same rule as ``validate_lan_url``: a tailnet or
    LAN address is fine, the open internet is not)."""
    from urllib.parse import urlsplit

    from ..llm.providers import validate_lan_url

    url = str(url or "").strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        raise ValueError("the local server URL must look like http://host:1234/v1")
    return validate_lan_url(url)


KeyFor = Callable[[str, AiSettings], str]


def default_key_for(level: str, ai: AiSettings) -> str:
    """The key for a level: environment first, then the keyring (hosted only)."""
    if level == "hosted":
        return resolve_api_key(SimpleNamespace(cloud_key_env=ai.hosted.key_env))
    if level == "platform":
        return resolve_platform_key(ai.platform.key_env)
    from ..llm.bridge import resolve_llm_api_key

    return resolve_llm_api_key(SimpleNamespace(api_key_env=ai.local.key_env))


def hosted_preset(ai: AiSettings) -> tuple[str, str]:
    """(base_url, model) for the hosted level: explicit values win over the preset."""
    h = ai.hosted
    base, model = h.base_url.strip(), h.model.strip()
    name = h.preset.strip().lower()
    if name == "anthropic":
        base = base or ANTHROPIC_BASE_URL
    elif name in PRESETS:
        base = base or PRESETS[name].base_url
        model = model or PRESETS[name].model
    return base, model


def build_backend(level: str, ai: AiSettings, key_for: KeyFor = default_key_for) -> Backend:
    """One backend for ``level``. Raises ``ValueError`` for an unusable setting."""
    if level == "none":
        return NoneBackend()
    if level == "local":
        loc = ai.local
        if not loc.base_url.strip():
            raise ValueError("the local server's base URL is empty")
        return OpenAICompatBackend(
            level="local", remote=False, base_url=_plain_url(loc.base_url),
            model=loc.model, key=key_for("local", ai), timeout=ai.timeout_s,
        )
    if level == "hosted":
        base, model = hosted_preset(ai)
        base = validate_remote_url(base)  # a hosted endpoint must be https
        cls = AnthropicCompatBackend if ai.hosted.kind == "anthropic" else OpenAICompatBackend
        extra = dict(ai.hosted.extra_body)
        if not extra and ai.hosted.preset.strip().lower() in PRESETS:
            extra = dict(PRESETS[ai.hosted.preset.strip().lower()].extra_body)
        return cls(
            level="hosted", remote=True, base_url=base, model=model, key=key_for("hosted", ai),
            extra_body=extra, price_in_per_1m=ai.hosted.price_in_per_1m, price_out_per_1m=ai.hosted.price_out_per_1m,
            timeout=ai.timeout_s,
        )
    if level == "platform":
        p = ai.platform
        return OpenAICompatBackend(
            level="platform", remote=True, base_url=validate_remote_url(p.base_url), model=p.model, key=key_for("platform", ai),
            timeout=ai.timeout_s,
        )
    raise ValueError(f"unknown AI level {level!r}")


@dataclass
class BackendChain:
    """The chosen backend, an optional fallback and the no-AI path behind both."""

    primary: Backend
    fallback: Backend | None = None
    features: Any = None
    problem: str = ""
    clock: Callable[[], float] = time.monotonic

    def _usable(self, backend: Backend) -> bool:
        return _PLAN_PAUSES.get(_identity(backend), 0.0) <= self.clock()

    def feature_enabled(self, task_name: str) -> bool:
        key = FEATURE_OF_TASK.get(task_name)
        return True if key is None or self.features is None else bool(getattr(self.features, key, True))

    async def run_task(self, name: str, payload: dict[str, Any]) -> TaskResult:
        """Run a task. ``data`` None means: use the rule-based path."""
        if not self.feature_enabled(name):
            return TaskResult(None, "disabled")
        from . import health

        task = get_task(name)
        last = TaskResult(None, "none")
        for backend in (self.primary, self.fallback):
            if backend is None or backend.level == "none":
                continue
            if not self._usable(backend):
                last = TaskResult(None, "plan_limit", getattr(backend, "name", ""), detail="Plan limit reached")
                continue
            result = await backend.run(task, payload)
            if result.ok:
                health.note_ok()
                return result
            if result.reason in ("unavailable", "auth", "plan_limit", "busy", "refused"):
                health.note_failure(result.reason)
            last = result
            if result.reason == "plan_limit":
                _PLAN_PAUSES[_identity(backend)] = self.clock() + PLAN_LIMIT_PAUSE_S
            if result.reason == "busy" and result.status == 429 and backend.remote:
                continue  # rate limited by the provider: the local fallback may still answer
            if result.reason in ("busy", "refused", "nothing_to_send"):
                return result  # the caller waits (busy) or stops (refused); nothing else would help
        if self.problem and last.reason == "none":
            last = TaskResult(None, "unavailable", detail=self.problem)
        return last


def resolve(settings: Any, key_for: KeyFor = default_key_for, clock: Callable[[], float] = time.monotonic) -> BackendChain:
    """The backend chain for these settings. A setting that cannot be used
    (for example a hosted endpoint over plain http) gives the no-AI chain with
    ``problem`` set, never an exception."""
    ai = effective_ai(settings)
    problem = ""
    try:
        primary = build_backend(ai.backend, ai, key_for)
    except ValueError as exc:
        primary, problem = NoneBackend(), str(exc)
        log.warning("ai: %s; using rules only", exc)
    fallback = None
    if ai.fallback == "local" and ai.backend in ("hosted", "platform"):
        try:
            fallback = build_backend("local", ai, key_for)
        except ValueError as exc:
            log.warning("ai fallback: %s", exc)
    return BackendChain(primary, fallback, ai.features, problem, clock)
