"""API model providers (OpenAI-compatible chat endpoints).

MailForge runs on a local model server by default. ``[llm] primary = "api"``
switches chat work (triage, drafts, revisions, translation) to a hosted model
instead, with the local server as an optional fallback. Embeddings never go
there: they stay on this machine or your own network.

The key is entered once in Settings and kept in the OS keyring (the same store
as the mailbox passwords); an environment variable can override it for
headless installs. It is never written to config.toml, logged or shown.
"""

from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

KEYRING_KIND = "llm"
KEYRING_ACCOUNT = "api"
PLATFORM_KEYRING_ACCOUNT = "platform"
#: Keyring entry of the local model server's key, for a server that asks for one.
LOCAL_KEYRING_ACCOUNT = "local"


@dataclass(frozen=True)
class Preset:
    label: str
    base_url: str
    model: str = ""
    extra_body: dict[str, Any] = field(default_factory=dict)
    docs: str = ""


#: One-click provider settings. ``model`` empty = the person picks one.
PRESETS: dict[str, Preset] = {
    "minimax": Preset(
        "MiniMax",
        "https://api.minimax.io/v1",
        "MiniMax-M3.1-Flash",
        # M3.1 refuses thinking "disabled"; split the reasoning out of the
        # answer so the reply text is clean.
        {"reasoning_split": True},
        "https://platform.minimax.io/",
    ),
    "deepseek": Preset(
        "DeepSeek",
        "https://api.deepseek.com/v1",
        "deepseek-flash",
        {"thinking": {"type": "disabled"}},
        "https://platform.deepseek.com/",
    ),
    "openai": Preset("OpenAI", "https://api.openai.com/v1", "", {}, "https://platform.openai.com/"),
    "openrouter": Preset("OpenRouter", "https://openrouter.ai/api/v1", "", {}, "https://openrouter.ai/"),
    "custom": Preset("Other (OpenAI-compatible)", "", "", {}),
}


def validate_base_url(url: str) -> str:
    """The URL, normalised, or ``ValueError``.

    The key travels with every request, so a hosted endpoint must be HTTPS.
    Plain HTTP is accepted only for loopback / private-network servers.
    """
    url = str(url or "").strip().rstrip("/")
    if not url:
        raise ValueError("enter the provider's API base URL")
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("the base URL must look like https://api.example.com/v1")
    if parts.username or parts.password:
        raise ValueError("put the key in the API key field, not in the URL")
    if parts.scheme == "http":
        host = parts.hostname
        private = host in {"localhost"} or host.endswith(".local")
        try:
            ip = ipaddress.ip_address(host)
            private = private or ip.is_private or ip.is_loopback
        except ValueError:
            pass
        if not private:
            raise ValueError("a hosted API must use https:// (the key would travel in clear)")
    return url


def validate_lan_url(url: str) -> str:
    """The URL of a server of your own on another machine, or ``ValueError``: https anywhere;
    plain http only where it cannot cross the open internet (loopback, a private or carrier-grade
    address as overlay networks use, or a name without a public ending)."""
    url = str(url or "").strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        raise ValueError("the address must look like https://host/v1, without a password in it")
    host = parts.hostname.lower()
    try:
        near = not ipaddress.ip_address(host).is_global
    except ValueError:
        # a bare number (also 0x...) is an address in disguise, not a name
        near = ("." not in host and not re.fullmatch(r"\d+|0x[0-9a-f]*", host)) or host.endswith((
            ".local", ".lan", ".internal", ".home", ".localdomain", ".home.arpa", ".ts.net"))
    if parts.scheme == "http" and not near:
        raise ValueError(f"{host} is on the internet and the address says http: mail text and the key would "
                         "travel in clear. Use https")
    return url


def validate_remote_url(url: str) -> str:
    """The URL of a hosted or platform endpoint (``[ai]`` levels ``hosted`` and
    ``platform``), or ``ValueError``: https only, except a loopback address
    (a tunnel or a test server on this machine). The key and the mail text
    travel with every request, so a LAN address over plain http is refused too."""
    url = validate_base_url(url)
    parts = urlsplit(url)
    if parts.scheme == "https":
        return url
    host = (parts.hostname or "").lower()
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if not loopback:
        raise ValueError("a hosted or platform endpoint must use https:// (only a loopback address may use http)")
    return url


def resolve_api_key(llm: Any) -> str:
    """The API key: the env var named by ``llm.api_key_env`` first, then the
    keyring. ``""`` when none is set. Never logged."""
    name = str(getattr(llm, "cloud_key_env", "") or "")
    if name:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    try:
        from ..secrets import QUICK_WAIT_S, get_secret

        # A locked store is not waited for: the service asks again every minute.
        secret = get_secret(KEYRING_KIND, KEYRING_ACCOUNT, wait=QUICK_WAIT_S)
    except Exception:  # noqa: BLE001 — no keyring backend: no key
        return ""
    return secret.get_secret_value().strip() if secret is not None else ""


def resolve_platform_key(env_name: str = "") -> str:
    """The agent-platform key: the named environment variable first, then the
    keyring entry ``llm/platform``. ``""`` when none is set. Never logged."""
    value = (os.environ.get(env_name) or "").strip() if env_name else ""
    if value:
        return value
    try:
        from ..secrets import QUICK_WAIT_S, get_secret

        secret = get_secret(KEYRING_KIND, PLATFORM_KEYRING_ACCOUNT, wait=QUICK_WAIT_S)
    except Exception:  # noqa: BLE001 - no keyring backend: no key
        return ""
    return secret.get_secret_value().strip() if secret is not None else ""


def resolve_local_key(*env_names: str) -> str:
    """The local model server's key: the first environment variable that is set, then the
    keyring entry ``llm/local``. ``""`` when none is set, which most local servers are fine
    with, so a password store that does not answer is not waited for. Never logged."""
    for name in env_names:
        value = (os.environ.get(name) or "").strip() if name else ""
        if value:
            return value
    try:
        from ..secrets import QUICK_WAIT_S, get_secret

        secret = get_secret(KEYRING_KIND, LOCAL_KEYRING_ACCOUNT, wait=QUICK_WAIT_S)
    except Exception:  # noqa: BLE001 - no keyring backend: no key
        return ""
    return secret.get_secret_value().strip() if secret is not None else ""


def store_platform_key(value: str) -> None:
    from ..secrets import set_secret

    set_secret(KEYRING_KIND, PLATFORM_KEYRING_ACCOUNT, value.strip())


def store_api_key(value: str) -> None:
    from ..secrets import set_secret

    set_secret(KEYRING_KIND, KEYRING_ACCOUNT, value.strip())


def delete_api_key() -> None:
    from ..secrets import delete_secret

    delete_secret(KEYRING_KIND, KEYRING_ACCOUNT)
