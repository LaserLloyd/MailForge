"""Who may talk to the agent API, and how.

Only an agent key in ``Authorization: Bearer mfk_...`` authenticates a call.
Cookies are never read here, so the owner's signed-in browser gives a web page
no power over the API. There are no CORS headers, ever.

Before the key is looked at, the transport is checked (for every path under
``/api/``, known or not):

* a request with an ``Origin`` header, or a ``Sec-Fetch-Site`` other than
  ``none``, comes from a web page: refused (agents are programs, not pages);
* unless ``[api] allow_remote`` is on: ``Host`` must be exactly
  ``127.0.0.1:<port>`` or ``localhost:<port>`` (the UI's extra allowed host
  names, used by a reverse proxy, are refused here), the peer must be the
  machine itself, and any forwarding header (``Forwarded``, ``X-Forwarded-*``,
  ``X-Real-IP``, ``Via``, a VPN serve proxy's identity headers) is refused. A
  local proxy connects from 127.0.0.1, so the peer check alone proves nothing.
"""

from __future__ import annotations

from typing import Any

from ..agents.gate import GateError

LOOPBACK_PEERS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})
#: Identity headers a VPN's serve proxy adds (``<Vendor>-User-Login`` ...).
_VPN_PREFIX = "tailscale-"  # scrub-check: allow (public HTTP header name)


def _is_proxy_header(name: str) -> bool:
    return (name == "forwarded" or name.startswith("x-forwarded-") or name == "x-real-ip"
            or name.startswith(_VPN_PREFIX) or name == "via")


def header_lists(scope: Any) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for k, v in scope.get("headers") or []:
        out.setdefault(k.decode("latin-1").lower(), []).append(v.decode("latin-1"))
    return out


def transport_refusal(headers: dict[str, list[str]], peer: str, port: int | None,
                      allow_remote: bool) -> GateError | None:
    """The reason this request may not reach the API at all, or None."""
    for name in ("host", "authorization"):
        if len(headers.get(name, [])) > 1:
            return GateError(400, "bad_request", f"more than one {name} header")
    if "origin" in headers:
        return GateError(403, "browser_refused",
                         "requests from a web page are refused: the API is for agents, "
                         "which send no Origin header")
    site = [v.strip().lower() for v in headers.get("sec-fetch-site", [])]
    if any(v != "none" for v in site):
        return GateError(403, "browser_refused",
                         "requests from a web page are refused (Sec-Fetch-Site)")
    if allow_remote:
        return None
    proxied = sorted(n for n in headers if _is_proxy_header(n))
    if proxied:
        return GateError(403, "remote_refused",
                         f"forwarded requests are refused ({proxied[0]}); the API answers "
                         "this machine only unless [api] allow_remote is on")
    host = (headers.get("host") or [""])[0].strip().lower()
    if port is None or host not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
        return GateError(403, "remote_refused",
                         "the API answers only http://127.0.0.1:<port> or "
                         "http://localhost:<port> unless [api] allow_remote is on")
    if peer not in LOOPBACK_PEERS:
        return GateError(403, "remote_refused",
                         "the API answers this machine only unless [api] allow_remote is on")
    return None


def bearer_key(headers: dict[str, list[str]]) -> str:
    """The presented agent key, or '' (no Authorization, or not Bearer)."""
    raw = (headers.get("authorization") or [""])[0].strip()
    scheme, _, value = raw.partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return value.strip()
