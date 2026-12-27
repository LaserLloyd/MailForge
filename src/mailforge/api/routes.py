"""The agent HTTP API: ``/api/v1/*``, generated from :data:`registry.ROUTES`.

Every route runs one op through :func:`mailforge.agents.gate.call`, which
checks the key, the grant (mailbox and capability), the limits, writes the
action log and makes writes undoable. This module only turns HTTP into gate
calls and gate results into JSON:

* success: ``{"ok": true, "data": ..., "action_id": n}``;
* error:   ``{"ok": false, "error": {"code", "message", ...}}`` with status
  401 / 403 (``error.capability`` names what is missing) / 404 / 409 / 413 /
  422 / 429 (``Retry-After``).

Ops run on a small pool of worker threads, each with its own database
connection, and at most one call per agent is in flight: a slow op never blocks
the UI's event loop or another agent, and two API calls never share a
transaction. No route sends mail (see :mod:`mailforge.api.registry`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import uuid
import weakref
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ..agents import store as astore
from ..agents.gate import GateError, _chain, authenticate, call
from ..agents.limits import LIMITER, RateLimited, effective
from . import registry
from .auth import bearer_key, header_lists, transport_refusal

log = logging.getLogger(__name__)

MAX_BODY_BYTES = 1024 * 1024
_RID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_ID = re.compile(r"[1-9][0-9]{0,17}")
_INT = re.compile(r"-?[0-9]{1,15}")  # ASCII digits only, capped
_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


@dataclass
class ApiContext:
    """What the API serves: set by :func:`mount_api` (each ``build_app``)."""

    db_path: Any = None
    settings: Any = None
    port: int | None = None


CTX = ApiContext()
WORKERS = 4
_EXEC = ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="mailforge-api")
_LOCAL = threading.local()  # one database connection per worker thread
_AGENT_LOCKS: "weakref.WeakKeyDictionary[Any, dict[str, asyncio.Lock]]" = \
    weakref.WeakKeyDictionary()


def _store() -> Any:
    from ..db.store import open_store

    path = str(CTX.db_path)
    held = getattr(_LOCAL, "held", None)
    if held is not None and held[0] == path:
        return held[1]
    if held is not None:
        try:
            held[1].close()
        except Exception:  # noqa: BLE001
            pass
    st = open_store(path, init=False)
    _LOCAL.held = (path, st)
    return st


def _agent_lock(agent_id: str) -> asyncio.Lock:
    """The lock that keeps one agent to one call in flight (per event loop)."""
    locks = _AGENT_LOCKS.setdefault(asyncio.get_running_loop(), {})
    lock = locks.get(agent_id)
    if lock is None:
        lock = locks[agent_id] = asyncio.Lock()
    return lock


def _auth(key: str, peer: str) -> str:
    """Check the key (throttling failures); the agent id behind it."""
    return str(authenticate(_store(), key, peer=peer).agent_id)


def _allow_remote() -> bool:
    api = getattr(CTX.settings, "api", None)
    return bool(getattr(api, "allow_remote", False))


# ------------------------------------------------------------------ responses
def error_response(err: GateError, request_id: str = "") -> JSONResponse:
    headers = dict(_HEADERS)
    if err.retry_after:
        headers["Retry-After"] = str(int(err.retry_after))
    if err.status == 401:
        headers["WWW-Authenticate"] = 'Bearer realm="mailforge"'
    if request_id:
        headers["X-Request-Id"] = request_id
    return JSONResponse(err.as_json(), status_code=err.status, headers=headers)


def _ok(body: dict[str, Any], request_id: str) -> JSONResponse:
    return JSONResponse(body, status_code=200, headers={**_HEADERS, "X-Request-Id": request_id})


# ------------------------------------------------------------------ input
def _cast(name: str, typ: str, raw: str) -> Any:
    if typ == "int":
        if _INT.fullmatch(raw) is None:
            raise GateError(422, "invalid_request", f"{name} must be an integer")
        return int(raw)
    if typ == "bool":
        low = raw.strip().lower()
        if low in ("1", "true", "yes"):
            return True
        if low in ("0", "false", "no", ""):
            return False
        raise GateError(422, "invalid_request", f"{name} must be true or false")
    return raw


def _body_limit(agent_id: str, spec: registry.RouteSpec) -> int:
    """The route's own cap for an agent that holds its capability somewhere; else the
    normal one, so that a small request still reaches the gate and its logged 403."""
    grants = astore.grants_for(_store(), agent_id)
    return spec.max_body if any(spec.capability in g for g in grants.values()) else MAX_BODY_BYTES


def _check_rate(agent_id: str, spec: registry.RouteSpec, request_id: str) -> None:
    """Refuse a rate-limited agent before its large body is read. Only asks:
    the gate counts the call."""
    store = _store()
    limits = effective(astore.agent_limits(store, agent_id))
    try:
        LIMITER.take(agent_id, "requests", limits["requests_per_min"], count=False)
        LIMITER.take(agent_id, "writes", limits["writes_per_min"], count=False)
    except RateLimited as e:
        err = GateError(429, "rate_limited", str(e), retry_after=e.retry_after)
        astore.record_action(store, agent_id=agent_id, key_id="", op=str(spec.op), mailbox="",
                             request_id=request_id, capability=spec.capability,
                             outcome="refused", reason=f"429 {err.message}")
        _chain(store, agent_id, str(spec.op), spec.capability, "", None, "refused", err.message)
        raise err from None


async def _payload(request: Request, spec: registry.RouteSpec,
                   limit: int = MAX_BODY_BYTES) -> tuple[dict[str, Any], str, str]:
    """(payload for the op, mailbox hint, site hint)."""
    payload: dict[str, Any] = {}
    if spec.method in ("POST", "PATCH"):
        declared = request.headers.get("content-length")
        if declared is not None and (re.fullmatch(r"[0-9]{1,15}", declared) is None
                                     or int(declared) > limit):
            raise GateError(413, "too_large", f"the body is limited to {limit} bytes")
        raw = bytearray()
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > limit:
                raise GateError(413, "too_large", f"the body is limited to {limit} bytes")
        if raw.strip():
            try:
                body = json.loads(raw)
            except (ValueError, RecursionError):
                raise GateError(422, "invalid_json", "the body must be a JSON object") from None
            if not isinstance(body, dict):
                raise GateError(422, "invalid_json", "the body must be a JSON object")
            payload.update(body)
    from_body = {k: payload.get(k) for k in ("mailbox", "site") if k in payload}
    known = {name: typ for name, typ, _d in spec.query}
    for name in request.query_params:
        if name not in known:
            raise GateError(422, "invalid_request",
                            f"unknown query parameter {name!r}" +
                            (f"; this route takes {', '.join(sorted(known))}" if known else ""))
        values = request.query_params.getlist(name)
        if len(values) != 1:
            raise GateError(422, "invalid_request", f"{name} given more than once")
        payload[name] = _cast(name, known[name], values[0])
    for k, v in from_body.items():
        if payload.get(k) != v:
            raise GateError(422, "invalid_request", f"{k} differs between the query and the body")
    mailbox = payload.pop("mailbox", None)
    site = payload.pop("site", None)
    for what, value in (("mailbox", mailbox), ("site", site)):
        if value is not None and not isinstance(value, str):
            raise GateError(422, "invalid_request", f"{what} must be a string")
    ids = payload.pop("ids", None)
    if ids is not None:
        if not spec.bulk:
            raise GateError(422, "invalid_request", "this route acts on the one id in the path")
        if not isinstance(ids, list):
            raise GateError(422, "invalid_request", "ids must be a list of message ids")
    for name, key in spec.path_params:
        raw = request.path_params.get(name, "")
        if _ID.fullmatch(str(raw)) is None:
            raise GateError(404, "not_found", "not found")
        value = int(raw)
        if spec.bulk and key == spec.bulk:  # note-add: message_ids
            payload[key] = [value] + list(ids or [])
            ids = None
        else:
            payload[key] = value
    if ids is not None:
        payload[spec.bulk or "ids"] = ids
    return payload, (mailbox or "").strip(), (site or "").strip().lower()


# ------------------------------------------------------------------ mailbox
def _message_mailbox(store: Any, mid: int) -> str:
    row = store.conn.execute(
        "SELECT a.name FROM messages m JOIN accounts a ON a.id=m.account_id WHERE m.id=?",
        (int(mid),)).fetchone()
    return str(row["name"]) if row is not None else ""


def _draft_mailbox(store: Any, settings: Any, did: int) -> str:
    row = store.conn.execute("SELECT message_id, sender_addr, site_id FROM drafts WHERE id=? AND autosave_only=0",
                             (int(did),)).fetchone()
    if row is None:
        return ""
    if row["message_id"] is not None:
        return _message_mailbox(store, int(row["message_id"]))
    sender = str(row["sender_addr"] or "").strip().lower()
    for a in getattr(settings, "imap_accounts", None) or []:
        if sender and str(a.username or "").lower() == sender and a.site_id == row["site_id"]:
            return str(a.name)
    return ""


def _site_of(settings: Any, mailbox: str) -> str:
    for a in getattr(settings, "imap_accounts", None) or []:
        if a.name == mailbox:
            return str(a.site_id)
    return ""


def _resolve_mailbox(store: Any, settings: Any, spec: registry.RouteSpec, key: str, peer: str,
                     payload: dict[str, Any], hint: str, site: str) -> str:
    if spec.target == "agent":
        return ""
    item = spec.target in ("message", "draft")
    if hint:
        if site and _site_of(settings, hint) != site:
            if item:
                return ""  # the item must be on the named site: answered as not found
            raise GateError(404, "not_found", "not found")  # the named mailbox is on another site
        return hint
    ident = authenticate(store, key, peer=peer)
    if item:
        # Name the item's mailbox only to an agent that holds a grant on it: a
        # foreign and a missing id must be indistinguishable (the gate logs it).
        if spec.target == "message":
            first = payload.get("message_id") or payload.get("id") \
                or (payload.get("message_ids") or [0])[0]
            try:
                actual = _message_mailbox(store, int(first))
            except (TypeError, ValueError, OverflowError):
                actual = ""
        else:
            actual = _draft_mailbox(store, settings, int(payload["draft_id"]))
        if actual and site and _site_of(settings, actual) != site:
            return ""  # on another site than the one named: the same answer as a missing item
        return actual if actual and actual in astore.grants_for(store, ident.agent_id) else ""
    held = sorted(astore.grants_for(store, ident.agent_id))
    if site:
        held = [m for m in held if _site_of(settings, m) == site]
        from ..agents.ops import OPS

        if held and OPS[str(spec.op)].scope in ("site", "site_wide"):
            return held[0]
    if len(held) == 1:
        return held[0]
    if not held:
        return ""  # the gate answers "not found"
    raise GateError(422, "invalid_request",
                    "name the mailbox (mailbox=...): this agent holds " + ", ".join(held))


# ------------------------------------------------------------------ the call
def _run(spec: registry.RouteSpec, key: str, peer: str, payload: dict[str, Any], hint: str,
         site: str, request_id: str) -> dict[str, Any]:
    store = _store()
    settings = CTX.settings
    if spec.op is None:  # the OpenAPI document: any valid key
        ident = authenticate(store, key, peer=peer)
        limits = effective(astore.agent_limits(store, ident.agent_id))
        try:
            LIMITER.take(ident.agent_id, "requests", limits["requests_per_min"])
        except RateLimited as e:
            raise GateError(429, "rate_limited", str(e), retry_after=e.retry_after) from None
        return {"ok": True, "data": registry.openapi()}
    mailbox = _resolve_mailbox(store, settings, spec, key, peer, payload, hint, site)
    try:
        out = call(store, settings, key, spec.op, mailbox, payload, peer=peer,
                   request_id=request_id)
    except GateError as e:
        if e.status == 404 and spec.target in ("message", "draft") and not hint:
            # A message/draft that does not exist and one in another mailbox read the same.
            raise GateError(404, "not_found", f"{spec.target} not found") from None
        raise
    if spec.op == "whoami":
        data = out["data"]
        data["mailboxes"] = [{"name": mb, "site": _site_of(settings, mb), "capabilities": caps}
                             for mb, caps in sorted(data.get("grants", {}).items())]
    return out


def make_handler(spec: registry.RouteSpec):
    async def handler(request: Request) -> Response:
        rid = request.headers.get("x-request-id", "")
        rid = rid if _RID.match(rid) else uuid.uuid4().hex[:16]
        try:
            key = bearer_key(header_lists(request.scope))
            if not key:
                raise GateError(401, "unauthorized",
                                "an agent key is required: Authorization: Bearer mfk_...")
            peer = request.client.host if request.client else ""
            loop = asyncio.get_running_loop()
            # Authenticate before anything else says anything about this route.
            agent_id = await loop.run_in_executor(_EXEC, _auth, key, peer)
            if spec.max_body:
                limit = await loop.run_in_executor(_EXEC, _body_limit, agent_id, spec)
            else:
                payload, hint, site = await _payload(request, spec)
            async with _agent_lock(agent_id):
                if spec.max_body:  # one large body per agent at a time is held in memory
                    await loop.run_in_executor(_EXEC, _check_rate, agent_id, spec, rid)
                    payload, hint, site = await _payload(request, spec, limit)
                out = await loop.run_in_executor(_EXEC, _run, spec, key, peer, payload, hint,
                                                 site, rid)
        except GateError as e:
            return error_response(e, rid)
        except Exception:  # noqa: BLE001 - never a traceback or a payload to the client
            log.exception("api %s %s failed", spec.method, spec.path)
            return error_response(GateError(500, "internal_error",
                                            "the request failed; see the MailForge log"), rid)
        if spec.op is None:  # the OpenAPI document itself
            return JSONResponse(out["data"], headers={**_HEADERS, "X-Request-Id": rid})
        return _ok(out, rid)

    handler.__name__ = f"api_{(spec.op or 'openapi').replace('-', '_')}"
    return handler


# ------------------------------------------------------------------ the app
def _drop_minted_session(scope: Any, headers: dict[str, list[str]]) -> None:
    """The UI's session layer mints a browser session (and a Set-Cookie) for every
    request without one. An agent call is not a browser visit: when the request
    brought no session cookie, empty the fresh session so no cookie is set."""
    session = scope.get("session")
    if not isinstance(session, dict) or not session:
        return
    cookies = ";".join(headers.get("cookie", []))
    if not any(c.strip().startswith("session=") for c in cookies.split(";")):
        session.clear()


class _Transport:
    """Raw ASGI wrapper: the transport rules of :mod:`.auth` for every request
    under ``/api/`` (known paths or not), and the API's headers."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        kind = scope.get("type")
        if kind == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if kind != "http":
            await self.app(scope, receive, send)
            return
        headers = header_lists(scope)
        _drop_minted_session(scope, headers)
        client = scope.get("client") or ("", 0)
        refusal = transport_refusal(headers, str(client[0] or ""), CTX.port, _allow_remote())
        if refusal is not None:
            await error_response(refusal)(scope, receive, send)
            return

        async def _send(message: Any) -> None:
            if message.get("type") == "http.response.start":
                headers = [(k, v) for k, v in message.get("headers", [])
                           if not k.lower().startswith(b"access-control-")]
                have = {k.lower() for k, _v in headers}
                for k, v in _HEADERS.items():
                    if k.lower().encode() not in have:
                        headers.append((k.lower().encode(), v.encode()))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, _send)


def build_api_app() -> Any:
    """The ``/api`` application (mounted on the UI's app by :func:`mount_api`)."""
    from fastapi import FastAPI
    from starlette.exceptions import HTTPException as StarletteHTTPException

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    sub = registry.PREFIX[len("/api"):]
    for spec in registry.ROUTES:
        app.add_api_route(spec.path[len("/api"):], make_handler(spec), methods=[spec.method],
                          include_in_schema=False)
    assert all(r.path.startswith(sub) for r in app.routes if hasattr(r, "methods"))

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_request: Request, exc: StarletteHTTPException) -> Response:
        # No key, no route enumeration: an unknown route answers like a known one.
        key = bearer_key(header_lists(_request.scope))
        if not key:
            return error_response(GateError(401, "unauthorized",
                                            "an agent key is required: Authorization: Bearer mfk_..."))
        peer = _request.client.host if _request.client else ""
        try:
            await asyncio.get_running_loop().run_in_executor(_EXEC, _auth, key, peer)
        except GateError as e:
            return error_response(e)
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "bad_request")
        msg = {404: "no such route", 405: "method not allowed on this route"}.get(
            exc.status_code, str(exc.detail))
        return error_response(GateError(exc.status_code, code, msg))

    @app.exception_handler(Exception)
    async def _any_error(_request: Request, _exc: Exception) -> Response:
        log.error("api request failed: %s", type(_exc).__name__)
        return error_response(GateError(500, "internal_error", "the request failed"))

    return _Transport(app)


_MOUNTED: list[Any] = []


def mount_api(ui_app: Any, store: Any, settings: Any, port: int) -> None:
    """Serve the API at ``/api`` on the UI's app (same process, same port)."""
    CTX.db_path = getattr(store, "db_path", None) or settings.resolved_db_path()
    CTX.settings = settings
    CTX.port = int(port)
    _redact_server_logs()
    if _MOUNTED:
        return
    asgi = build_api_app()
    ui_app.mount("/api", asgi, name="mailforge-api")
    _MOUNTED.append(asgi)


def _redact_server_logs() -> None:
    """The web server's own loggers do not pass through the root logger, so
    the redaction filter (agent keys, bearer tokens) goes on them directly."""
    from ..security.logging_filter import RedactionFilter

    for name in ("uvicorn.access", "uvicorn.error", "uvicorn"):
        lg = logging.getLogger(name)
        if not any(isinstance(f, RedactionFilter) for f in lg.filters):
            lg.addFilter(RedactionFilter())
