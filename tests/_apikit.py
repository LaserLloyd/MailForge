"""The agent HTTP API on a test client: the same app the UI mounts at /api,
served for one test store, reached from loopback with the right Host."""

from __future__ import annotations

from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.testclient import TestClient

from mailforge.api.routes import CTX, build_api_app

PORT = 45931
BASE = f"http://127.0.0.1:{PORT}"


def api_client(store, settings, *, peer: str = "127.0.0.1", base_url: str = BASE) -> TestClient:
    CTX.db_path = store.db_path
    CTX.settings = settings
    CTX.port = PORT
    app = Starlette(routes=[Mount("/api", app=build_api_app())])
    return TestClient(app, base_url=base_url, client=(peer, 50123),
                      raise_server_exceptions=False)


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def assert_error_shape(r, status: int, code: str | None = None) -> dict:
    assert r.status_code == status, (r.status_code, r.text)
    body = r.json()
    assert body["ok"] is False and set(body) == {"ok", "error"}, body
    assert isinstance(body["error"]["code"], str) and body["error"]["code"]
    assert isinstance(body["error"]["message"], str) and body["error"]["message"]
    if code is not None:
        assert body["error"]["code"] == code, body
    assert not any(k.lower().startswith("access-control-") for k in r.headers), r.headers
    return body["error"]
