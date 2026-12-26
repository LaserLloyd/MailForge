"""LM Studio bridge (build spec §6).

Wraps the local LM Studio runtime. The ``lmstudio`` SDK is an OPTIONAL
dependency (the ``llm`` extra) and may be absent; everything here is
import-guarded so the package imports cleanly without it.

Two transports are used:

* The OpenAI-compat ``/v1`` endpoints via ``httpx`` (a core dependency) for
  chat, structured output (``response_format`` JSON schema), and embeddings.
  This works even when the native SDK lacks deep structured-output support.
* The native ``lmstudio`` SDK where it adds value (JIT model load with TTL +
  GPU offload + flash-attention, downloaded-model enumeration for the picker).

When LM Studio is down or the SDK is missing, methods return safe sentinels
and :meth:`LMStudioBridge.is_up` returns ``False`` — this drives the
``DEFERRED_NO_LLM`` degradation path (spec §5: ingestion continues, drafts are
deferred, never lost).
"""

from __future__ import annotations

import json
import re
import logging
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, AsyncIterator
from urllib.parse import urlsplit

import httpx

from ..privacy import OutgoingBlocked, check_outgoing
from .frames import defang_messages

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..config import Settings

log = logging.getLogger(__name__)

# The 401/403 hint from probe() is logged once per process (is_up() runs often).
_auth_warned = False


def reset_auth_warning() -> None:
    """Re-arm the once-per-process auth warning (tests)."""
    global _auth_warned
    _auth_warned = False

# Import-guard the OPTIONAL lmstudio SDK (the ``llm`` extra). The package must
# import and the bridge must function (degraded) when it is not installed.
try:  # pragma: no cover - exercised by extra presence
    import lmstudio as lms

    _HAVE_LMS = True
except Exception:  # ImportError, or SDK import-time errors
    lms = None  # type: ignore[assignment]
    _HAVE_LMS = False

# Embedding dimension required to match the vec0 FLOAT[768] column (spec §6/§7).
EMBED_DIM = 768

# Shared name for "the StudioForge API key", honoured after the env var named by
# ``llm.api_key_env`` (default ``MAILFORGE_LLM_API_KEY``).
SHARED_API_KEY_ENV = "STUDIOFORGE_API_KEY"


def resolve_llm_api_key(llm: Any) -> str:
    """The bearer key for ``llm.lm_studio_host``, or ``""`` when none is set.

    The environment first (config.toml names the variable, it never holds the key), then the
    system keyring (Settings > Passwords and keys). The value is never logged or echoed anywhere.
    """
    from .providers import resolve_local_key

    return resolve_local_key(str(getattr(llm, "api_key_env", "") or ""), SHARED_API_KEY_ENV)


def _embedding_server(llm: Any) -> tuple[str, str]:
    """``(address, key)`` of the embedding server; empty = the chat server."""
    import os

    name = str(getattr(llm, "embedding_key_env", "") or "").strip()
    return (str(getattr(llm, "embedding_base_url", "") or ""),
            (os.environ.get(name) or "").strip() if name else "")


def _fit_dim(vectors: list[list[float]], model: str) -> list[list[float]]:
    """Fit embeddings to the store's ``EMBED_DIM`` column.

    Wider vectors are truncated to the first ``EMBED_DIM`` components and
    L2-renormalised. That is only meaningful for Matryoshka-trained models
    (Qwen3-Embedding / Qwen3-VL-Embedding, nomic-embed v1.5 and similar),
    which is what this app is configured with. Narrower vectors cannot be
    stored at all, so the whole batch is refused (``[]``) rather than handed
    to the vec0 table to fail one row at a time.
    """
    import math

    out: list[list[float]] = []
    for v in vectors:
        if len(v) < EMBED_DIM:
            log.warning(
                "embedding dim %d < required %d (model %s); refusing batch",
                len(v),
                EMBED_DIM,
                model,
            )
            return []
        if len(v) > EMBED_DIM:
            v = v[:EMBED_DIM]
            norm = math.sqrt(sum(x * x for x in v))
            if norm > 0:
                v = [x / norm for x in v]
        out.append(v)
    return out


def _inline_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """Return a self-contained copy of ``schema`` with ``$ref`` resolved against
    ``$defs`` and the ``$defs`` block removed.

    Pydantic emits ``$ref``/``$defs`` for enums and nested models, but LM
    Studio's ``json_schema`` response-format validator rejects them (HTTP 400).
    We dereference recursively (cyclic refs collapse to ``{}``).
    """
    defs = schema.get("$defs", {})

    def resolve(node: Any, seen: frozenset[str]) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                ref = node["$ref"]
                key = ref.split("/")[-1]
                if key in seen or key not in defs:
                    return {}
                return resolve(defs[key], seen | {key})
            return {k: resolve(v, seen) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [resolve(v, seen) for v in node]
        return node

    return resolve(schema, frozenset())


LOCAL_KEY_HINT = "Settings > Passwords and keys, or llm.api_key_env (default MAILFORGE_LLM_API_KEY) or STUDIOFORGE_API_KEY"
HEAVY_KEY_HINT = "agents.heavy_lift_key_env (default MAILFORGE_HEAVY_KEY)"


def auth_problem(status: int, key_set: bool) -> str:
    """Plain sentence for a 401/403 from the local server (never the key)."""
    if key_set:
        return (
            f"HTTP {status}: the server refused the API key that is set. Check the "
            "key in the env var named by llm.api_key_env or STUDIOFORGE_API_KEY."
        )
    return (
        f"HTTP {status}: the server requires an API key and this process has none. "
        "Export it in the env var named by llm.api_key_env (default "
        "MAILFORGE_LLM_API_KEY) or STUDIOFORGE_API_KEY; a long-running parent "
        "(a service, an agent gateway) must be restarted to see a new variable."
    )


def _describe_exc(exc: BaseException) -> str:
    """``str(exc)``, or the exception's type when that is empty.

    httpx timeouts stringify to ``""``, which turned "chat POST failed: " into
    a warning that named no cause at all.
    """
    text = str(exc).strip()
    if isinstance(exc, httpx.TimeoutException):
        return f"{type(exc).__name__} (no answer within the client timeout{': ' + text if text else ''})"
    return text or type(exc).__name__


def _failure_hint(exc: Exception, model: str, key_hint: str = LOCAL_KEY_HINT) -> str:
    """A plain-language pointer for the two failures people actually hit.

    Appended to the existing warning only; the caller still gets the same ``""``
    sentinel. 404 on a chat call almost always means the model id is not one
    the server serves (StudioForge ids are ``publisher/repo/stem``); 401/403
    means the server wants an API key.
    """
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status == 404:
        return (
            f" -- HTTP 404: the server does not know model {model!r}. StudioForge "
            "ids are publisher/repo/stem; run `mailforge llm-check` to compare "
            "against what it serves."
        )
    if status in (401, 403):
        return (
            f" -- HTTP {status}: the server requires an API key. Export it in the "
            f"env var named by {key_hint}."
        )
    return ""


_THINK = re.compile(r"<think>.*?</think>\s*", re.S | re.I)
_THINK_END = re.compile(r"</think>\s*", re.I)


def _strip_think(text: str) -> str:
    """Drop ``<think>…</think>`` reasoning a hosted model left in its answer."""
    text = text or ""
    # Nothing after the last closing tag can match; leaving it out keeps an answer
    # full of unclosed ``<think>`` from costing quadratic time.
    end = max((m.end() for m in _THINK_END.finditer(text)), default=0)
    return (_THINK.sub("", text[:end]) + text[end:]).strip()


def _normalize_host(host: str) -> str:
    """Return a bare ``host:port`` (no scheme) for the SDK, tolerating URLs."""
    h = host.strip()
    for prefix in ("http://", "https://"):
        if h.lower().startswith(prefix):
            h = h[len(prefix) :]
    return h.rstrip("/")


def _scheme_of(host: str) -> str:
    """``https`` when ``lm_studio_host`` was written as an ``https://`` URL, else ``http``.

    The bearer key travels in every request, so a server reached over TLS must
    stay TLS: silently downgrading an ``https://`` setting to plain HTTP would
    send the key in clear.
    """
    return "https" if host.strip().lower().startswith("https://") else "http"


#: Stands in for a refused chat server: port 0 never connects, so nothing leaves.
_NO_SERVER = "127.0.0.1:0"


def _local_server(host: str) -> tuple[str, str]:
    """``(host:port, scheme)`` of the local chat server. Plain http follows the
    rule of ``validate_lan_url`` (this machine or your own network); a refused
    address turns the local route off."""
    from .providers import validate_lan_url

    bare, scheme = _normalize_host(host), _scheme_of(host)
    if bare:
        try:
            validate_lan_url(f"{scheme}://{bare}")
        except ValueError as exc:
            log.error("The local model server is not used, the local route is off: %s", exc)
            return _NO_SERVER, "http"
    return bare, scheme


def _ai_overrides(ai: Any) -> dict[str, Any]:
    """Bridge arguments from the ``[ai]`` table (facade for callers that have not
    moved to ``mailforge.ai`` yet). Every level is honoured, and a level the
    bridge cannot speak never falls back to a hosted route:

    * ``none``: no model at all. The bridge refuses chat calls (callers get
      their usual "no model" answer) and the legacy hosted values are cleared.
    * ``local``: the local server only.
    * ``hosted``: an OpenAI-style provider; an Anthropic-style one is not
      spoken by the bridge, so those older paths stay on the local server.
    * ``platform``: the platform's OpenAI-style endpoint (same route as hosted).
    """
    from types import SimpleNamespace

    from ..ai.registry import hosted_preset
    from .providers import resolve_api_key, validate_remote_url

    out: dict[str, Any] = {"timeout": float(ai.timeout_s)}
    loc = ai.local
    if loc.base_url.strip():
        out["host"] = re.sub(r"/v1/?$", "", loc.base_url.strip())
    if loc.model.strip():
        out["model_id"] = loc.model.strip()
    no_cloud = dict(primary="local", cloud_base_url="", cloud_model="", cloud_key="", cloud_extra_body={})
    if ai.backend == "none":
        out.update(no_cloud, ai_disabled=True)
    elif ai.backend == "local":
        out.update(no_cloud)
    elif ai.backend == "hosted":
        if ai.hosted.kind != "openai":
            log.warning("ai: the %s-compatible hosted backend is not used by the older chat paths yet; they stay on the local server", ai.hosted.kind)
            out.update(no_cloud)
        else:
            base, model = hosted_preset(ai)
            try:
                base = validate_remote_url(base)
            except ValueError as exc:
                log.warning("ai: hosted endpoint not used by the older chat paths (%s)", exc)
                out.update(no_cloud)
                return out
            out.update(
                cloud_base_url=base, cloud_model=model, cloud_extra_body=dict(ai.hosted.extra_body),
                cloud_key=resolve_api_key(SimpleNamespace(cloud_key_env=ai.hosted.key_env)),
                primary="api", fallback_to_local=ai.fallback == "local",
            )
    elif ai.backend == "platform":
        from .providers import resolve_platform_key

        p = ai.platform
        try:
            validate_remote_url(p.base_url)
        except ValueError as exc:
            log.warning("ai: platform endpoint not used by the older chat paths (%s)", exc)
            out.update(no_cloud)
            return out
        out.update(
            cloud_base_url=p.base_url, cloud_model=p.model, cloud_extra_body={},
            cloud_key=resolve_platform_key(p.key_env),
            primary="api", fallback_to_local=ai.fallback == "local",
        )
    return out


#: Whether this task's last chat request failed at the server (not: was answered with nothing
#: usable, or was never made). Per task: other mail may be with the same bridge.
_service_failed: ContextVar[bool] = ContextVar("mailforge_service_failed", default=False)


#: Whether this task's last chat request met a busy local server: "come back later"
#: (more urgent work is loading, or the card is taken), not a wrong answer.
_held: ContextVar[bool] = ContextVar("mailforge_held", default=False)

#: How urgent a call is for a server that schedules by it (StudioForge).
PRIORITY_PERSON = 1  # a person pressed a button and is looking at the page
PRIORITY_BACKGROUND = 3  # nobody waits: arriving mail, indexing


def held_back() -> bool:
    """True when the last chat call in this task was put off by a busy local server."""
    return _held.get()


def embedding_url(url: Any) -> str:
    """``llm.embedding_base_url`` ready for use (``""`` when unset), or ``ValueError``:
    this machine or a private network only, whatever the scheme."""
    from .providers import validate_lan_url

    url = str(url or "").strip().rstrip("/")
    if not url:
        return ""
    if url.lower().startswith("https://"):
        try:
            validate_lan_url("http://" + url[len("https://"):])
        except ValueError:
            raise ValueError("embeddings stay on this machine or your own network") from None
    url = validate_lan_url(url)
    if urlsplit(url).query or urlsplit(url).fragment:
        raise ValueError("the address must end in /v1, with nothing after it")
    return url if urlsplit(url).path else url + "/v1"


class LMStudioBridge:
    """Thin async bridge to LM Studio (spec §6).

    Parameters
    ----------
    host:
        ``host:port`` of the LM Studio server (e.g. ``localhost:1234``).
    model_id:
        Chat model identifier (e.g. ``qwen/qwen3-4b-2507``).
    embed_id:
        Embedding model identifier (768-dim, e.g.
        ``text-embedding-nomic-embed-text-v1.5``).
    """

    def __init__(
        self,
        host: str,
        model_id: str,
        embed_id: str,
        *,
        ttl_seconds: int = 1800,
        context_length: int = 8192,
        timeout: float = 120.0,
        heavy_base_url: str = "",
        heavy_model: str = "",
        heavy_key: str = "",
        api_key: str = "",
        cloud_base_url: str = "",
        cloud_model: str = "",
        cloud_key: str = "",
        cloud_extra_body: dict[str, Any] | None = None,
        primary: str = "local",
        fallback_to_local: bool = True,
        ai_disabled: bool = False,
        embed_base_url: str = "",
        embed_key: str = "",
    ) -> None:
        #: ``[ai] backend = "none"``: this bridge answers no chat call at all.
        self.ai_disabled = bool(ai_disabled)
        self.host, self._scheme = _local_server(host)
        self.model_id = model_id
        self.embed_id = self._embed_configured = embed_id
        self.configure_embeddings(embed_base_url, embed_key)
        self.ttl_seconds = ttl_seconds
        self.context_length = context_length
        self.timeout = timeout
        # Optional "OpenClaw link" heavy-lift route (OpenAI-compatible). Empty
        # base_url/model => disabled, app runs purely on the local LM Studio.
        self.heavy_base_url = heavy_base_url.rstrip("/")
        self.heavy_model = heavy_model
        self.heavy_key = heavy_key
        # Bearer key for the LOCAL server (StudioForge enforces keys on a
        # non-loopback bind). Sent on every request to ``self.base_url``; the
        # heavy-lift endpoint has its own ``heavy_key``. Never logged.
        self._api_key = api_key or ""
        # Optional hosted API model (llm/providers.py). Used first for chat when
        # ``primary == "api"``; embeddings never go there.
        self.cloud_base_url = ""
        self.cloud_model = ""
        self._cloud_key = ""
        self.cloud_extra_body: dict[str, Any] = {}
        self.primary = "local"
        self.fallback_to_local = True
        self.configure_cloud(
            base_url=cloud_base_url, model=cloud_model, key=cloud_key,
            extra_body=cloud_extra_body, primary=primary, fallback_to_local=fallback_to_local,
        )
        #: The model that produced the most recent chat answer (audit/display).
        self.last_model = ""
        self._cloud_warned: set[int] = set()

    def configure_embeddings(self, base_url: str, key: str = "") -> None:
        """Where embeddings go: their own server, or with ``""`` the chat server.
        A refused address switches them off; they never move to another server,
        whose vectors would not fit the index."""
        self._embed_refused = False
        try:
            self._embed_base_url = embedding_url(base_url)
        except ValueError as exc:
            log.error("llm.embedding_base_url is not used, embeddings are off: %s", exc)
            self._embed_base_url, self._embed_refused = "", True
        self._embed_key = str(key or "").strip()

    @property
    def embed_url(self) -> str:
        """The ``/v1`` base URL embeddings go to."""
        return self._embed_base_url or self.base_url

    @property
    def embed_refused(self) -> bool:
        """The configured embedding address is not allowed: embeddings are off."""
        return self._embed_refused

    @property
    def has_own_embed_server(self) -> bool:
        return bool(self._embed_base_url)

    def _embed_headers(self) -> dict[str, str]:
        """The key of the server that is asked, never the other one's."""
        if not self._embed_base_url:
            return self._auth_headers()
        return {"Authorization": f"Bearer {self._embed_key}"} if self._embed_key else {}

    def embed_up(self) -> bool:
        """Whether the server that makes the embeddings answers."""
        if self.ai_disabled or self._embed_refused:
            return False
        if not self._embed_base_url:
            return self.local_up()
        try:
            r = httpx.get(f"{self.embed_url}/models", headers=self._embed_headers(), timeout=5.0)
        except Exception as e:
            log.debug("embedding server probe failed: %s", _describe_exc(e))
            return False
        return r.status_code == 200

    async def embed_up_async(self) -> bool:
        """:meth:`embed_up` off the event loop."""
        import asyncio

        return await asyncio.to_thread(self.embed_up)

    def configure_cloud(
        self,
        *,
        base_url: str,
        model: str,
        key: str,
        extra_body: dict[str, Any] | None,
        primary: str,
        fallback_to_local: bool,
    ) -> None:
        """(Re)configure the API model in place — Settings applies changes live."""
        self.cloud_base_url = str(base_url or "").strip().rstrip("/")
        self.cloud_model = str(model or "").strip()
        self._cloud_key = str(key or "").strip()
        self.cloud_extra_body = dict(extra_body or {})
        self.primary = "api" if primary == "api" else "local"
        self.fallback_to_local = bool(fallback_to_local)

    #: The chosen ``[ai]`` level ("" while the config has no ``[ai]``) and, for the levels that
    #: leave this machine, the address mail text would go to (for the header's reachability dot).
    ai_level: str = ""
    ai_url: str = ""

    def _remember_ai(self, ai: Any) -> None:
        from ..ai.registry import hosted_preset

        self.ai_level = str(ai.backend) if ai is not None else ""
        if ai is not None and ai.backend == "hosted":
            self.ai_url = hosted_preset(ai)[0]
        elif ai is not None and ai.backend == "platform":
            self.ai_url = ai.platform.base_url
        else:
            self.ai_url = ""

    def apply_settings(self, settings: Any) -> None:
        """Follow ``[ai]`` live (the Settings page saved a new choice): the next call
        uses the new server, the new model and the new level without a restart."""
        self._api_key = resolve_llm_api_key(settings.llm)
        self.configure_embeddings(*_embedding_server(settings.llm))
        if settings.llm.embedding_model != self._embed_configured:  # (not what was adapted to)
            self.embed_id = self._embed_configured = settings.llm.embedding_model
        ai = getattr(settings, "ai", None)
        if ai is None:
            return
        kw = _ai_overrides(ai)
        self._remember_ai(ai)
        self.ai_disabled = bool(kw.get("ai_disabled", False))
        if "host" in kw:
            self.host, self._scheme = _local_server(kw["host"])
        if kw.get("model_id"):
            self.model_id = kw["model_id"]
        if "timeout" in kw:
            self.timeout = float(kw["timeout"])
        self.configure_cloud(
            base_url=kw.get("cloud_base_url", ""), model=kw.get("cloud_model", ""),
            key=kw.get("cloud_key", ""), extra_body=kw.get("cloud_extra_body"),
            primary=kw.get("primary", "local"),
            fallback_to_local=bool(kw.get("fallback_to_local", self.fallback_to_local)),
        )

    @property
    def use_cloud(self) -> bool:
        """True when chat goes to the API model first (fully configured)."""
        return bool(
            self.primary == "api" and self.cloud_base_url and self.cloud_model and self._cloud_key
        )

    @property
    def has_cloud_key(self) -> bool:
        return bool(self._cloud_key)

    @property
    def active_model(self) -> str:
        """The chat model new work goes to first (for display)."""
        return self.cloud_model if self.use_cloud else self.model_id

    def __repr__(self) -> str:  # never leak the keys through a debug print
        return (
            f"LMStudioBridge(host={self.host!r}, model_id={self.model_id!r}, "
            f"embed_id={self.embed_id!r}, auth={'key' if self._api_key else 'none'}, "
            f"primary={self.primary!r}, cloud_model={self.cloud_model!r})"
        )

    @property
    def has_api_key(self) -> bool:
        """Whether a bearer key is configured for the local server (never the key)."""
        return bool(self._api_key)

    def _auth_headers(self) -> dict[str, str]:
        """``Authorization: Bearer <key>`` for the local server, when configured."""
        return {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}

    @property
    def has_heavy(self) -> bool:
        """True iff an OpenClaw heavy-lift endpoint is configured."""
        return bool(self.heavy_base_url and self.heavy_model)

    @property
    def heavy_leaves_machine(self) -> bool:
        """True when the heavy-lift endpoint is not on this computer."""
        host = _normalize_host(self.heavy_base_url).rsplit(":", 1)[0].strip("[]").lower()
        return self.has_heavy and host not in {"localhost", "127.0.0.1", "::1"}

    # ----- constructors -----
    @classmethod
    def from_settings(cls, settings: "Settings") -> "LMStudioBridge":
        """Build a bridge from :class:`~mailforge.config.LLMSettings`
        plus the optional OpenClaw heavy-lift link."""
        import os

        from .providers import resolve_api_key, validate_lan_url

        llm = settings.llm
        # [agents] (named [openclaw] before 0.10; test doubles may still use the old name)
        oc = getattr(settings, "agents", None) or getattr(settings, "openclaw", None)
        heavy_base = heavy_model = heavy_key = ""
        if oc is not None and getattr(oc, "enabled", False):
            heavy_base = oc.heavy_lift_base_url or ""
            heavy_model = oc.heavy_lift_model or ""
            try:
                heavy_base = validate_lan_url(heavy_base) if heavy_base else ""
            except ValueError as exc:
                log.error("The heavy-lift endpoint is not used: %s", exc)
                heavy_base = heavy_model = ""
            if heavy_base and oc.heavy_lift_key_env:
                heavy_key = os.environ.get(oc.heavy_lift_key_env, "") or ""
        kw: dict[str, Any] = dict(
            host=llm.lm_studio_host,
            model_id=llm.chat_model,
            api_key=resolve_llm_api_key(llm),
            cloud_base_url=getattr(llm, "api_base_url", "") or "",
            cloud_model=getattr(llm, "api_model", "") or "",
            cloud_key=resolve_api_key(llm) if getattr(llm, "primary", "local") == "api" else "",
            cloud_extra_body=getattr(llm, "api_extra_body", None) or {},
            primary=getattr(llm, "primary", "local"),
            fallback_to_local=getattr(llm, "fallback_to_local", True),
        )
        ai = getattr(settings, "ai", None)
        if ai is not None:  # a migrated config: [ai] decides which server answers
            kw.update(_ai_overrides(ai))
        embed_base, embed_key = _embedding_server(llm)
        bridge = cls(
            embed_id=llm.embedding_model,
            embed_base_url=embed_base,
            embed_key=embed_key,
            ttl_seconds=llm.ttl_seconds,
            context_length=llm.context_length,
            heavy_base_url=heavy_base,
            heavy_model=heavy_model,
            heavy_key=heavy_key,
            **kw,
        )
        bridge._remember_ai(ai)
        return bridge

    # ----- transport helpers -----
    @property
    def base_url(self) -> str:
        """OpenAI-compat ``/v1`` base URL for ``httpx`` calls (``http`` unless
        ``lm_studio_host`` was given as an ``https://`` URL)."""
        return f"{self._scheme}://{self.host}/v1"

    # ----- health -----
    async def is_up_async(self) -> bool:
        """:meth:`is_up` off the event loop (it is a blocking 5 s HTTP probe)."""
        import asyncio

        return await asyncio.to_thread(self.is_up)

    async def local_up_async(self) -> bool:
        """:meth:`local_up` off the event loop."""
        import asyncio

        return await asyncio.to_thread(self.local_up)

    def probe(self) -> int | None:
        """HTTP status of ``GET /v1/models`` (with the key), or ``None`` when
        the server cannot be reached at all. Diagnostics only."""
        if self.ai_disabled:  # [ai] backend = "none": nothing is asked of any server
            return None
        try:
            r = httpx.get(
                f"{self.base_url}/models", headers=self._auth_headers(), timeout=5.0
            )
        except Exception as e:
            log.debug("LM Studio /v1/models probe failed: %s", _describe_exc(e))
            return None
        if r.status_code in (401, 403):
            global _auth_warned
            if not _auth_warned:
                _auth_warned = True
                log.warning(
                    "LLM server answered HTTP %s to /v1/models: %s (logged once per process)",
                    r.status_code,
                    auth_problem(r.status_code, self.has_api_key),
                )
        return r.status_code

    def is_up(self) -> bool:
        """True when chat work can be attempted: the API model is configured
        as primary, or the local server answers. See :meth:`local_up`."""
        if self.ai_disabled:
            return False
        if self.use_cloud:
            return True
        return self.local_up()

    def local_up(self) -> bool:
        """Return True iff the LM Studio server answers (spec §6).

        Pings the OpenAI-compat ``/v1/models`` endpoint (the API actually used
        for chat and embeddings; the native SDK validator is stricter and much
        slower for healthy remote servers). Any failure → ``False``
        (DEFERRED_NO_LLM).
        """
        return self.probe() == 200

    # ----- native SDK session (JIT load w/ TTL, spec §6) -----
    @asynccontextmanager
    async def session(self) -> AsyncIterator[tuple[Any, Any]]:
        """Yield ``(llm, emb)`` SDK model handles with JIT-load config.

        Config mirrors spec §6: ``ttl`` (idle auto-evict), ``gpu_offload=max``,
        ``context_length``, ``flash_attention=True``. Raises ``RuntimeError``
        if the SDK is unavailable — callers that must degrade gracefully should
        gate on :meth:`is_up` first or use the HTTP helpers below.
        """
        if not _HAVE_LMS:
            raise RuntimeError(
                "lmstudio SDK not installed; install the 'llm' extra "
                "or use the httpx-based chat/embed helpers"
            )
        async with lms.AsyncClient(self.host) as client:
            llm = await client.llm.model(
                self.model_id,
                config={
                    "ttl": self.ttl_seconds,
                    "gpu_offload": "max",
                    "context_length": self.context_length,
                    "flash_attention": True,
                },
            )
            emb = await client.embedding.model(self.embed_id)
            yield llm, emb

    async def list_models(self) -> list[dict[str, Any]]:
        """List local models for the model-picker page (spec §6/§9).

        Uses the SDK's ``list_downloaded_models`` when available, else the
        OpenAI-compat ``/v1/models`` endpoint. Returns ``[]`` when down.
        """
        if self.ai_disabled:
            return []
        # Prefer the fast API used by the runtime. Native SDK inventory can
        # take minutes to fail against an otherwise healthy remote host.
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as c:
                r = await c.get(f"{self.base_url}/models", headers=self._auth_headers())
                r.raise_for_status()
                return list(r.json().get("data", []))
        except Exception as e:
            log.info("/v1 model inventory unavailable, trying native SDK: %s", e)
        if _HAVE_LMS:
            try:
                async with lms.AsyncClient(self.host) as c:
                    models = await c.system.list_downloaded_models()
                    out: list[dict[str, Any]] = []
                    for m in models:
                        if isinstance(m, dict):
                            out.append(m)
                        else:
                            out.append(
                                {
                                    "model_key": getattr(m, "model_key", None)
                                    or getattr(m, "path", None)
                                    or str(m),
                                    "type": getattr(m, "type", None),
                                }
                            )
                    return out
            except Exception as e:
                log.info("list_models unavailable (LM Studio down?): %s", e)
        return []

    # ----- high-level chat (spec §6) -----
    async def chat(
        self,
        messages: list[dict[str, str]],
        response_format: dict[str, Any] | None = None,
        *,
        temperature: float = 0.2,
        local_only: bool = False,
        priority: int = PRIORITY_BACKGROUND,
    ) -> str:
        """Plain chat completion via OpenAI-compat ``/v1/chat/completions``.

        With an API model as primary (and ``local_only`` false) the API is
        asked first; an empty/failed answer falls back to the local server
        when ``fallback_to_local`` is on.

        ``response_format`` is passed through verbatim when given (e.g.
        ``{"type": "json_object"}`` for json_mode). Returns the assistant
        message content, or ``""`` when LM Studio is unreachable (sentinel for
        the DEFERRED_NO_LLM path).
        """
        if self.ai_disabled:
            return ""
        from ..ai import health

        hosted_failed = True  # with a fallback it is an outage only when neither server answered
        if self.use_cloud and not local_only:
            out = await self._post_chat(
                self.cloud_base_url,
                self.cloud_model,
                messages,
                response_format=response_format,
                temperature=temperature,
                api_key=self._cloud_key,
                key_hint="Settings → AI model (API key)",
                local=False,
            )
            if out:
                self.last_model = self.cloud_model
                health.note_ok()
                return out
            hosted_failed = _service_failed.get()
            if not self.fallback_to_local:
                health.note_failure("hosted", service=_service_failed.get())
                return ""
        out = await self._post_chat(
            self.base_url,
            self.model_id,
            messages,
            response_format=response_format,
            temperature=temperature,
            api_key=self._api_key,
            priority=priority,
        )
        if out:
            self.last_model = self.model_id
            health.note_ok()
        else:
            health.note_failure("local", service=_service_failed.get() and hosted_failed)
            # A hosted model that answered, only not usably, is no "come back later".
            _held.set(_held.get() and hosted_failed)
        return out

    async def _post_chat(
        self,
        base_url: str,
        model: str,
        messages: list[dict[str, str]],
        *,
        response_format: dict[str, Any] | None = None,
        temperature: float = 0.2,
        api_key: str = "",
        key_hint: str = LOCAL_KEY_HINT,
        local: bool = True,
        priority: int = PRIORITY_BACKGROUND,
    ) -> str:
        """POST one OpenAI-compat chat completion to ``base_url``.

        Shared by the local LM Studio path and the optional OpenClaw heavy-lift
        path (which differs only in URL, model, and a Bearer key). Returns the
        assistant content, or ``""`` on any failure (sentinel → caller defers
        or falls back).

        ``lm_studio_host`` in config.toml can point at a different
        OpenAI-compatible backend entirely, not literally LM Studio (see
        docs/MAINTAINERS.md), so every call here declares itself and its
        tier: ``X-SF-Client: mailforge`` and ``priority`` (1 a person waits at
        the page, 3 background). Harmless extra fields for a plain LM Studio backend; load-bearing
        for one that supports request-tier scheduling.
        """
        if self.ai_disabled:  # [ai] backend = "none": no model call of any kind
            return ""
        _service_failed.set(False)  # an empty answer is still an answer
        _held.set(False)
        payload: dict[str, Any] = {
            "model": model,
            "messages": defang_messages(messages),
            "temperature": temperature,
        }
        headers: dict[str, str] = {}
        if local:
            payload["priority"] = int(priority)
            headers["X-SF-Client"] = "mailforge"
        else:
            # Hosted APIs reject unknown fields; send only the provider's own
            # extras (e.g. MiniMax ``reasoning_split``), never overriding ours.
            for k, v in self.cloud_extra_body.items():
                payload.setdefault(str(k), v)
        if response_format is not None:
            payload["response_format"] = response_format
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        try:
            check_outgoing(payload)  # a private person's address never goes to a model
            async with httpx.AsyncClient(timeout=self.timeout) as c:
                r = await c.post(
                    f"{base_url}/chat/completions", json=payload, headers=headers
                )
                r.raise_for_status()
                data = r.json()
            msg = data["choices"][0]["message"]
            # Reasoning models may leave ``content`` empty and place the answer
            # (including structured JSON) in ``reasoning_content``; fall back to
            # it so downstream JSON extraction still works.
            text = msg.get("content") or msg.get("reasoning_content") or ""
            return _strip_think(text) if not local else text
        except Exception as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            _held.set(local and status in (429, 503, 507))
            # Another 4xx (too long, not accepted) is about this request, not about the server.
            _service_failed.set(isinstance(e, httpx.HTTPError) and not isinstance(e, OutgoingBlocked) and (
                status is None or status >= 500 or status in (401, 402, 403, 404, 408, 429)))
            if not local and status in (401, 402, 403, 429):
                if status not in self._cloud_warned:
                    self._cloud_warned.add(status)
                    log.warning(
                        "API model %s answered HTTP %s (%s)%s",
                        model, status,
                        {401: "key refused", 403: "key refused", 402: "plan/credit limit reached",
                         429: "rate limited"}[status],
                        "; using the local model meanwhile" if self.fallback_to_local else "",
                    )
                return ""
            log.warning(
                "chat POST to %s failed: %s%s",
                base_url,
                _describe_exc(e),
                _failure_hint(e, model, key_hint),
            )
            return ""

    async def _chat_heavy(
        self,
        messages: list[dict[str, str]],
        response_format: dict[str, Any] | None = None,
        *,
        temperature: float = 0.2,
    ) -> str:
        """Chat via the OpenClaw heavy-lift endpoint (caller checks has_heavy)."""
        return await self._post_chat(
            self.heavy_base_url,
            self.heavy_model,
            messages,
            response_format=response_format,
            temperature=temperature,
            api_key=self.heavy_key,
            key_hint=HEAVY_KEY_HINT,
        )

    async def chat_structured(
        self,
        messages: list[dict[str, str]],
        json_schema: dict[str, Any],
        *,
        schema_name: str = "structured_output",
        temperature: float = 0.1,
        heavy: bool = False,
        local_only: bool = False,
        priority: int = PRIORITY_BACKGROUND,
    ) -> dict[str, Any]:
        """Strict-JSON chat via ``response_format`` JSON schema (spec §6).

        Tries the OpenAI-compat ``json_schema`` response format first. Weak
        local models that don't honour schemas fall back to ``json_object``
        (json_mode) with the schema injected into the prompt — pattern copied
        from ``microsoft/local-email-agent``. Returns ``{}`` when down or
        unparseable (safe sentinel → caller defers).

        ``heavy=True`` (used by the draft node) prefers the OpenClaw heavy-lift
        endpoint when one is configured; if it is absent, unreachable, or
        returns nothing usable, this transparently falls back to the local LM
        Studio model — so the heavy link is purely additive.
        """
        from .structured import coerce_dict

        if self.ai_disabled:
            return {}
        # LM Studio's structured-output validator does not accept ``$ref`` /
        # ``$defs`` (Pydantic emits these for enums/nested models). Inline them
        # into a self-contained schema before sending, else we get HTTP 400.
        inlined = _inline_refs(json_schema)

        rf: dict[str, Any] = {
            "type": "json_schema",
            "json_schema": {"name": schema_name, "strict": True, "schema": inlined},
        }
        schema_hint = {
            "role": "system",
            "content": (
                "Respond with a SINGLE JSON object that conforms exactly to "
                "this JSON Schema. Output JSON only, no prose, no code fences:\n"
                + json.dumps(inlined)
            ),
        }

        # Optional heavy-lift attempt (OpenClaw, when online). Best-effort: any
        # empty/error result falls through to the local model below.
        if heavy and self.has_heavy:
            raw_h = await self._chat_heavy(messages, response_format=rf, temperature=temperature)
            parsed_h = coerce_dict(raw_h)
            if not parsed_h:
                raw_h = await self._chat_heavy(
                    [schema_hint, *messages],
                    response_format={"type": "json_object"},
                    temperature=temperature,
                )
                parsed_h = coerce_dict(raw_h)
            if parsed_h:
                return parsed_h
            log.info("heavy-lift endpoint gave nothing usable; falling back to local model")

        # Attempt 1: native json_schema response_format (local LM Studio).
        raw = await self.chat(
            messages, response_format=rf, temperature=temperature, local_only=local_only,
            priority=priority,
        )
        parsed = coerce_dict(raw)
        if parsed:
            return parsed
        if held_back():
            return {}  # busy: asking again at once would only knock twice

        # Attempt 2: json_mode fallback for weak models. Inject the schema so
        # the model knows the shape, then constrain output to a JSON object.
        log.info("json_schema response empty/unparseable; falling back to json_mode")
        raw2 = await self.chat(
            [schema_hint, *messages],
            response_format={"type": "json_object"},
            temperature=temperature,
            local_only=local_only,
            priority=priority,
        )
        return coerce_dict(raw2)

    async def _embed_models(self) -> list[Any]:
        """What the embeddings' own server lists (``[]`` when it does not answer)."""
        async with httpx.AsyncClient(timeout=5.0) as c:
            r = await c.get(f"{self.embed_url}/models", headers=self._embed_headers())
            r.raise_for_status()
            return list(r.json().get("data", []))

    async def model_id_notes(self) -> list[str]:
        """Plain-language problems with the configured chat/embedding ids.

        Empty when the ids are served, or when the server's inventory cannot be
        read (down, or it refused the key: nothing is known, so nothing is
        claimed). Pure diagnostics; changes no state and no routing.
        """
        from .model_ids import describe_mismatch

        def _ids(models: list[Any]) -> list[str]:
            return [str(m.get("id") or m.get("model_key") or m.get("path") or "")
                    for m in models if isinstance(m, dict)]

        try:
            ids = _ids(await self.list_models())
        except Exception:
            ids = []
        embed_ids = ids
        if self._embed_base_url and not self.ai_disabled:
            try:
                embed_ids = _ids(await self._embed_models())
            except Exception:
                embed_ids = []
        notes = [
            describe_mismatch(self.model_id, ids, "chat"),
            describe_mismatch(self.embed_id, embed_ids, "embedding"),
        ]
        return [n for n in notes if n]

    # ----- standalone robustness: adapt to whatever LM Studio is serving -----
    async def resolve_served_models(self) -> dict[str, Any]:
        """Best-effort: if the configured chat/embedding model is not served by
        this LM Studio instance, fall back to a served one so the app works on
        *any* machine with LM Studio running (spec goal: free-standing client).

        Mutates ``self.model_id`` / ``self.embed_id`` in place and returns a
        report ``{"chat": ..., "embed": ..., "changed": bool, "served": [...]}``.
        Never raises; a down server leaves the configured ids untouched.
        """
        report: dict[str, Any] = {
            "chat": self.model_id,
            "embed": self.embed_id,
            "changed": False,
            "served": [],
        }
        try:
            models = await self.list_models()
        except Exception:
            return report
        ids = [
            (m.get("id") or m.get("model_key") or m.get("path") or "")
            for m in models
            if isinstance(m, dict)
        ]
        ids = [i for i in ids if i]
        report["served"] = ids
        if not ids:
            return report  # server down / empty — keep configured ids

        def _served(name: str) -> bool:
            return any(name == i or name in i for i in ids)

        def _family(name: str) -> str:
            # First identifier token, e.g. "qwen/qwen3.6-35b" -> "qwen".
            base = name.split("/")[0] if "/" in name else name
            return base.split("-")[0].lower()

        # Chat model: prefer the configured one; else a served model of the same
        # family (e.g. another qwen) before any non-embedding model.
        if not _served(self.model_id):
            fam = _family(self.model_id)
            non_embed = [i for i in ids if "embed" not in i.lower()]
            cand = next(
                (i for i in non_embed if _family(i) == fam), None
            ) or next(iter(non_embed), None)
            if cand:
                log.warning(
                    "configured chat_model %r not served; using %r", self.model_id, cand
                )
                self.model_id = cand
                report["chat"] = cand
                report["changed"] = True
        # Embedding model: prefer configured; else first id mentioning 'embed'.
        # (with a server of its own, this list says nothing about it)
        if not self._embed_base_url and not _served(self.embed_id):
            cand = next((i for i in ids if "embed" in i.lower()), None)
            if cand:
                log.warning(
                    "configured embedding_model %r not served; using %r",
                    self.embed_id,
                    cand,
                )
                self.embed_id = cand
                report["embed"] = cand
                report["changed"] = True
        return report

    # ----- embeddings (spec §6: 768-dim) -----
    async def embed(self, texts: list[str]) -> list[list[float]]:
        """Embed ``texts`` via OpenAI-compat ``/v1/embeddings`` (768-dim).

        Goes to ``llm.embedding_base_url`` when that is set, else to the chat
        server. Returns one vector per input, in order. Returns ``[]`` when the
        server is unreachable so RAG ingest/retrieve degrade gracefully (spec §4).
        """
        if not texts or self.ai_disabled or self._embed_refused:  # no AI: mail text goes nowhere, search stays keyword
            return []
        # LM Studio rejects very large multi-input requests even when every
        # individual chunk is within the model context window. Keep batches
        # bounded, preserve order, and fail atomically so a partial document is
        # never committed as READY.
        batch_size = 32
        try:
            check_outgoing(texts)
            async with httpx.AsyncClient(timeout=self.timeout) as c:
                async def _request_batch(batch: list[str]) -> list[list[float]]:
                    try:
                        # No ``priority`` here: StudioForge ignores it on
                        # /v1/embeddings. How urgent an embedding model is, is
                        # saved per model on that server.
                        payload = {"model": self.embed_id, "input": batch}
                        r = await c.post(
                            f"{self.embed_url}/embeddings",
                            json=payload,
                            headers={"X-SF-Client": "mailforge", **self._embed_headers()},
                        )
                        if r.status_code >= 400:
                            raise RuntimeError(
                                f"embeddings HTTP {r.status_code}: {r.text[:300]}"
                            )
                        data = r.json()
                        items = sorted(data["data"], key=lambda d: d.get("index", 0))
                        current = [list(item["embedding"]) for item in items]
                        if len(current) != len(batch):
                            raise RuntimeError("embedding endpoint returned a partial batch")
                        return current
                    except Exception:
                        # LM Studio can reject a particular multi-input request
                        # while accepting both smaller halves. Split down to a
                        # singleton before declaring the whole document failed.
                        if len(batch) <= 1:
                            raise
                        midpoint = len(batch) // 2
                        log.info(
                            "embedding batch of %d failed; retrying as %d + %d",
                            len(batch), midpoint, len(batch) - midpoint,
                        )
                        return (
                            await _request_batch(batch[:midpoint])
                            + await _request_batch(batch[midpoint:])
                        )

                vectors: list[list[float]] = []
                for offset in range(0, len(texts), batch_size):
                    batch = texts[offset : offset + batch_size]
                    # Indices are local to each request; append batches in the
                    # original request order.
                    vectors.extend(await _request_batch(batch))
            return _fit_dim(vectors, self.embed_id)
        except Exception as e:
            log.warning("embed() at %s failed: %s", self.embed_url, _describe_exc(e))
            return []
