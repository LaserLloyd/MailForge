"""``mailforge bridge``: a client of the agent API (``/api/v1``).

The bridge used to open the database itself and trust whatever ``author`` the
caller named. It now does what every other agent does: it calls the HTTP API
with an agent key, so the key decides who is acting, which mailboxes and which
capabilities are allowed, and every call lands in that agent's activity log.

Nothing here reads the mail store, the credential store or any password of MailForge;
the only secret it touches is the agent key it is handed (``MAILFORGE_AGENT_KEY``
or ``--key-file``), and that is never printed. There is no send call: the API
has no send route (see :mod:`mailforge.api.registry`).

The old contract is kept: the payload is one JSON object on stdin, the answer one
JSON object on stdout (``{"ok": true, "data": ...}`` or ``{"ok": false, "error":
{"code", "message"}}``), exit code 0 / 2 (refused or invalid) / 1 (broken).
"""

from __future__ import annotations

import base64
import json
import os
import re
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

KEY_ENV = "MAILFORGE_AGENT_KEY"
URL_ENV = "MAILFORGE_URL"
DEFAULT_TIMEOUT_S = 30.0
MAX_ANSWER_BYTES = 32 * 1024 * 1024
MAX_FILE_BYTES = 18 * 1024 * 1024  # the server's limit for one draft's files
ATTACH_TIMEOUT_S = 120.0
#: Actions of the API only: ``bridge_cli.OPS`` is the pinned list of the old bridge.
FILE_OPS = {"draft-attach", "draft-detach"}
_KEY_RE = re.compile(r"^mfk_[A-Za-z0-9_-]{8}_[A-Za-z0-9_-]{43}$")
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}

HOW_TO_GET_A_KEY = (
    "No agent key. The bridge calls the MailForge API as an agent and needs that agent's key: "
    f"set {KEY_ENV}=<key> or pass --key-file <file>. Keys are not made by agents: ask the owner "
    "to connect this agent in MailForge Settings (or with mailforge agents add on the PC)."
)


class ClientError(Exception):
    """A refusal before or instead of an API answer; printed in the API's error shape."""

    def __init__(self, code: str, message: str, exit_code: int = 2) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code

    def as_json(self) -> dict[str, Any]:
        return {"ok": False, "error": {"code": self.code, "message": self.message}}


@dataclass
class Call:
    method: str
    path: str
    query: dict[str, str]
    body: dict[str, Any] | None


# ------------------------------------------------------------------ key and address
def read_key(key_file: str | None = None, env: dict[str, str] | None = None) -> str:
    """The agent key from ``--key-file`` or ``MAILFORGE_AGENT_KEY`` (refuses with the how-to)."""
    env = os.environ if env is None else env
    raw = ""
    if key_file:
        path = Path(key_file).expanduser()
        try:
            st = path.stat()
        except OSError:
            raise ClientError("no_key", f"key file {path} cannot be read. " + HOW_TO_GET_A_KEY) from None
        if not stat.S_ISREG(st.st_mode):
            raise ClientError("no_key", f"key file {path} is not a regular file")
        # Windows has no such mode bits (every file reads as 0666): its ACLs protect the file.
        if os.name != "nt" and st.st_mode & 0o007:
            raise ClientError("key_file_unsafe",
                              f"key file {path} is readable by everyone: chmod 600 it")
        try:
            raw = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            raise ClientError("no_key", f"key file {path} cannot be read") from None
    else:
        raw = env.get(KEY_ENV, "")
    key = raw.strip()
    if not key:
        raise ClientError("no_key", HOW_TO_GET_A_KEY)
    if not _KEY_RE.fullmatch(key):
        raise ClientError("bad_key", "that is not a MailForge agent key (it looks like "
                                     "mfk_<8 characters>_<43 characters>)")
    return key


def base_url(url: str | None = None, env: dict[str, str] | None = None) -> str:
    """Where the API is: ``--url``, ``MAILFORGE_URL``, else loopback on the UI's port.

    The port is ``MAILFORGE_UI_PORT``, else ``[ui] port`` of config.toml, else the
    port MailForge persisted (only readable where the data folder is).
    """
    env = os.environ if env is None else env
    chosen = (url or env.get(URL_ENV, "")).strip()
    if not chosen:
        port = _local_port(env)
        if port is None:
            raise ClientError(
                "no_address",
                "cannot tell which port MailForge listens on: pass --url http://127.0.0.1:<port>, "
                f"set {URL_ENV}, or pin the port with [ui] port in config.toml", 1)
        chosen = f"http://127.0.0.1:{port}"
    parts = urllib.parse.urlsplit(chosen)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ClientError("bad_url", "the MailForge address must look like http://127.0.0.1:<port>")
    if parts.scheme == "http" and parts.hostname.lower() not in _LOOPBACK:
        raise ClientError("bad_url", "plain http is only for this machine; use https for another host "
                                     "(the agent key would travel in clear text)")
    if parts.username or parts.password or parts.query or parts.fragment or parts.path not in ("", "/"):
        raise ClientError("bad_url", "the MailForge address is just scheme://host:port")
    return f"{parts.scheme}://{parts.netloc}"


def _local_port(env: dict[str, str]) -> int | None:
    raw = env.get("MAILFORGE_UI_PORT", "").strip()
    if raw.isdigit() and 0 < int(raw) < 65536:
        return int(raw)
    from .config import configured_ui_port

    pinned = configured_ui_port()
    if pinned:
        return pinned
    try:
        from .paths import private_file

        return int(private_file("ui_port").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


# ------------------------------------------------------------------ op -> request
def _routes_for(op: str, payload: dict[str, Any]) -> Any:
    from .api import registry

    specs = [r for r in registry.ROUTES if r.op == op]
    if not specs:
        raise ClientError("unsupported", f"the API has no route for {op!r}")
    if op == "note-add":  # about messages (path) or about none (/notes)
        want = "message" if payload.get("message_ids") else "mailbox"
        specs = [r for r in specs if r.target == want] or specs
    return specs[0]


def _text(name: str, value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, str):
        return value
    raise ClientError("invalid_request", f"{name} cannot be sent in a query")


def request_for(op: str, site: str, payload: dict[str, Any]) -> Call:
    """The HTTP call that one bridge op is (pure: no network, no key)."""
    spec = _routes_for(op, payload)
    p = dict(payload)
    p.pop("author", None)  # who is acting is the key's business, not the caller's
    sending = p.pop("from", None) if op == "compose" else None
    if isinstance(sending, str) and sending.strip() and "mailbox" not in p:
        p["mailbox"] = sending.strip()  # the mailbox the draft is written in
    query: dict[str, str] = {}
    in_payload = p.pop("site", None)  # the --site flag wins; a different one is refused
    if in_payload not in (None, "") and str(in_payload).strip().lower() != str(site).strip().lower():
        raise ClientError("invalid_request", "the payload names a different site than --site")
    if spec.target != "agent":
        for name in ("mailbox", "site"):
            value = p.pop(name, None) if name == "mailbox" else site
            if value:
                query[name] = _text(name, value)
    else:
        p.pop("mailbox", None)
    # path parameters; bulk ops spread their ids over the path (the first) and the body (the rest)
    path = spec.path
    extra_ids: list[Any] = []
    if spec.bulk:
        ids = p.pop(spec.bulk, None)
        if ids is not None and not isinstance(ids, list):
            raise ClientError("invalid_request", f"{spec.bulk} must be a list of ids")
        extra_ids = list(ids or [])
    for name, key in spec.path_params:
        if key in p:
            raw = p.pop(key)
        elif spec.bulk and extra_ids:
            raw, extra_ids = extra_ids[0], extra_ids[1:]
        else:
            raise ClientError("invalid_request", f"{key} is required")
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            raise ClientError("invalid_request", f"{key} must be a positive integer")
        path = path.replace("{" + name + "}", str(raw))
    if spec.method == "GET":
        for k, v in p.items():
            if v is None:
                continue
            query[k] = _text(k, v)
        return Call("GET", path, query, None)
    body = {k: v for k, v in p.items() if v is not None}
    if extra_ids:
        body["ids"] = extra_ids
    if spec.method == "DELETE":
        for k, v in body.items():
            query[k] = _text(k, v)
        body = {}
    return Call(spec.method, path, query, body if spec.method != "DELETE" else None)


# ------------------------------------------------------------------ transport
Sender = Callable[[str, str, dict[str, str], bytes | None, float], "tuple[int, dict[str, str], bytes]"]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # the key must not follow a redirect
        return None


def _urllib_send(method: str, url: str, headers: dict[str, str], body: bytes | None,
                 timeout: float) -> tuple[int, dict[str, str], bytes]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        resp = opener.open(req, timeout=timeout)
        status, hdrs = resp.status, dict(resp.headers.items())
        raw = resp.read(MAX_ANSWER_BYTES + 1)
    except urllib.error.HTTPError as e:
        status, hdrs = e.code, dict(e.headers.items()) if e.headers else {}
        raw = e.read(MAX_ANSWER_BYTES + 1)
    return status, hdrs, raw


def perform(call: Call, *, base: str, key: str, timeout: float = DEFAULT_TIMEOUT_S,
            send: Sender | None = None) -> tuple[int, Any]:
    """Send the call; (HTTP status, decoded JSON answer). Network trouble raises ClientError(…, 1)."""
    url = base + call.path
    if call.query:
        url += "?" + urllib.parse.urlencode(call.query)
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json",
               "User-Agent": "mailforge-bridge"}
    data = None
    if call.body is not None:
        data = json.dumps(call.body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        status, _hdrs, raw = (send or _urllib_send)(call.method, url, headers, data, timeout)
    except (OSError, urllib.error.URLError) as e:
        reason = getattr(e, "reason", e)
        raise ClientError("unreachable", f"MailForge is not answering at {base} ({reason})", 1) from None
    if len(raw) > MAX_ANSWER_BYTES:
        raise ClientError("too_large", "the answer is larger than the bridge accepts", 1)
    try:
        answer = json.loads(raw.decode("utf-8")) if raw.strip() else {}
    except (UnicodeDecodeError, ValueError):
        raise ClientError("bad_answer", f"MailForge answered HTTP {status} with something that is "
                                        "not JSON", 1) from None
    return status, answer


def run(action: str, site: str, payload: dict[str, Any], *, key: str, base: str,
        timeout: float = DEFAULT_TIMEOUT_S, send: Sender | None = None) -> tuple[int, dict[str, Any]]:
    """One op through the API: (exit code, JSON to print)."""
    call = request_for(action, site, payload)
    status, answer = perform(call, base=base, key=key, timeout=timeout, send=send)
    if status == 200 and isinstance(answer, dict) and answer.get("ok") is True:
        out: dict[str, Any] = {"ok": True, "data": answer.get("data")}
        if "action_id" in answer:
            out["action_id"] = answer["action_id"]
        return 0, out
    if isinstance(answer, dict) and answer.get("ok") is False and isinstance(answer.get("error"), dict):
        err = dict(answer["error"])
        err.setdefault("status", status)
        return (2 if status < 500 else 1), {"ok": False, "error": err}
    return 1, {"ok": False, "error": {"code": "bad_answer",
                                      "message": f"unexpected answer, HTTP {status}"}}


def _file_payload(file: str, name: str | None) -> dict[str, str]:
    """``--file`` for draft-attach: only a regular file, checked before it is read."""
    path = Path(file).expanduser()
    try:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode):
            raise ClientError("invalid_request", f"{path} is not a regular file")
        if st.st_size > MAX_FILE_BYTES:
            raise ClientError("invalid_request", f"{path} is larger than 18 MB")
        with path.open("rb") as fh:
            data = fh.read(MAX_FILE_BYTES + 1)
    except OSError:
        raise ClientError("invalid_request", f"{path} cannot be read") from None
    if len(data) > MAX_FILE_BYTES:
        raise ClientError("invalid_request", f"{path} is larger than 18 MB")
    return {"content_base64": base64.b64encode(data).decode("ascii"), "name": name or path.name}


def main(action: str, site: str, *, key_file: str | None = None, url: str | None = None,
         timeout: float = DEFAULT_TIMEOUT_S, send: Sender | None = None,
         file: str | None = None, name: str | None = None) -> int:
    """Entry point of ``mailforge bridge``: stdin JSON in, one JSON line out."""
    from .bridge_cli import OPS, BridgeInputError, _read_input

    try:
        action = action.strip().lower()
        if action not in OPS and action not in FILE_OPS:
            raise BridgeInputError(f"unsupported action; choose one of {sorted({*OPS, *FILE_OPS})}")
        if (file or name) and action != "draft-attach":
            raise BridgeInputError("--file and --name go with draft-attach only")
        key = read_key(key_file)  # refuse early, before stdin or the network
        base = base_url(url)
        attached = _file_payload(file, name) if file else None
        payload = _read_input()
        if attached:
            payload.update(attached)
        elif name:
            payload["name"] = name
        if action == "draft-attach":
            timeout = max(timeout, ATTACH_TIMEOUT_S)
        code, out = run(action, site, payload, key=key, base=base, timeout=timeout, send=send)
        print(json.dumps(out, ensure_ascii=False, default=str))
        return code
    except ClientError as e:
        print(json.dumps(e.as_json()))
        return e.exit_code
    except (BridgeInputError, ValueError) as e:
        print(json.dumps({"ok": False, "error": {"code": "invalid_request", "message": str(e)}}))
        return 2
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": {"code": "internal_error",
                                                 "message": type(e).__name__}}))
        return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(2)
