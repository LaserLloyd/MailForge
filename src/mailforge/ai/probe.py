"""Find a model server that is already running on this computer.

Used by the first-run wizard to suggest "Local model". A server only counts when
``GET <base>/v1/models`` answers with an OpenAI-shaped model list (``{"data": [{"id": ...}]}``
with at least one model). Anything else listening on the same port (a wiki server on 8080,
a web page, an error) is ignored, so the suggestion is never wrong about what it found.
Only localhost is ever asked; nothing is sent but the one GET.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass

#: LM Studio / StudioForge, Ollama, llama.cpp's server.
DEFAULT_CANDIDATES: tuple[str, ...] = (
    "http://localhost:1234/v1",
    "http://localhost:11434/v1",
    "http://localhost:8080/v1",
)


@dataclass(frozen=True)
class Found:
    base_url: str
    model: str
    models: tuple[str, ...]


def model_ids(payload: object) -> list[str]:
    """The model ids of an OpenAI-shaped list, or [] when the payload is anything else."""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        return []
    out: list[str] = []
    for item in payload["data"]:
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip():
            out.append(item["id"].strip())
    return out


def _opener() -> urllib.request.OpenerDirector:
    # never through a proxy: this is a loopback question
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def probe_one(base_url: str, timeout: float = 1.5) -> Found | None:
    url = base_url.rstrip("/") + "/models"
    try:
        with _opener().open(urllib.request.Request(url, headers={"Accept": "application/json"}),
                            timeout=timeout) as r:
            body = r.read(1_000_000)
        ids = model_ids(json.loads(body.decode("utf-8", "replace")))
    except (OSError, ValueError, urllib.error.URLError):
        return None
    return Found(base_url.rstrip("/"), ids[0], tuple(ids)) if ids else None


def probe_local(candidates: tuple[str, ...] | list[str] = DEFAULT_CANDIDATES,
                timeout: float = 1.5) -> Found | None:
    """The first candidate that lists models, or None."""
    for base in candidates:
        found = probe_one(base, timeout)
        if found is not None:
            return found
    return None
