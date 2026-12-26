"""The file preview: what counts as previewable, and what each route gives away."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi import FastAPI
from starlette.applications import Starlette
from starlette.responses import Response
from starlette.routing import Route
from starlette.testclient import TestClient

from mailforge.ui import app as ui_app
from mailforge.ui import file_viewer

PORT = 8765
UI_DIR = Path(file_viewer.__file__).resolve().parent
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


@pytest.mark.parametrize("data,name,kind", [
    (b"%PDF-1.7\n", "a.pdf", "pdf"),
    (PNG, "a.png", "image"),
    (b"\xff\xd8\xff\xe0", "a.jpg", "image"),
    (b"GIF89a....", "a.gif", "image"),
    (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "a.webp", "image"),
    (b"plain words\n", "a.txt", "text"),
    ("日本".encode("shift_jis"), "A.CSV", "text"),
    (b"<html><script>x</script>", "a.pdf", ""),
    (b"<html><script>x</script>", "a.png", ""),
    (b"<html></html>", "a.html", ""),
    (b"<svg xmlns='http://www.w3.org/2000/svg'/>", "a.png", ""),
    (b"<svg/>", "a.svg", ""),
    (b"<?xml version='1.0'?>", "a.xml", ""),
    (b"PK\x03\x04", "a.docx", ""),
    (b"ab\x00cd", "a.txt", ""),
    # junk may precede a PDF header, so this is "pdf": pdf.js draws it or calls
    # it broken, and it is never read as HTML
    (b"<html>%PDF-1.7", "a.html", "pdf"),
    (b" " * 1024 + b"%PDF-1.7", "late.bin", ""),
])
def test_sniff(data, name, kind):
    assert file_viewer.sniff(data, name) == kind


def test_sniff_refuses_a_file_that_is_too_large():
    big = b"%PDF-" + b"x" * file_viewer.MAX_PREVIEW_BYTES
    assert file_viewer.sniff(big, "a.pdf") == ""


@pytest.fixture
def signed_in(monkeypatch):
    state = {"ok": True}
    monkeypatch.setattr(file_viewer, "_signed_in", lambda request: state["ok"])
    return state


@pytest.fixture
def client():
    app = FastAPI()
    file_viewer.register_routes(app)
    file_viewer.register_routes(app)  # idempotent
    assert sum(getattr(r, "path", "") == "/file-viewer/frame" for r in app.routes) == 1
    return TestClient(app, base_url=f"http://127.0.0.1:{PORT}")


def test_lib_serves_only_listed_files(client):
    got = client.get("/file-viewer/lib/viewer.js")
    assert got.status_code == 200
    assert got.headers["content-type"].startswith("text/javascript")
    assert got.headers["access-control-allow-origin"] == "*"
    assert got.headers["x-content-type-options"] == "nosniff"
    assert got.headers["cross-origin-resource-policy"] == "cross-origin"
    assert got.headers["cache-control"] == "no-cache"
    assert client.get("/file-viewer/lib/pdfjs/pdf.min.mjs").status_code == 200
    for bad in ("%2e%2e/app.py", "%2e%2e%2f%2e%2e%2fapp.py", "%2Fetc%2Fpasswd", "nope.js", "pdfjs"):
        assert client.get(f"/file-viewer/lib/{bad}").status_code == 404, bad
    for bad in ("../app.py", "/etc/passwd", str(UI_DIR / "app.py"), "nope.js"):
        assert file_viewer._lib(bad).status_code == 404, bad


def test_data_works_once_for_a_signed_in_owner(client, signed_in):
    token = file_viewer.issue_token(lambda: b"the bytes")
    signed_in["ok"] = False
    assert client.get(f"/file-viewer/data/{token}").status_code == 403
    signed_in["ok"] = True
    assert client.get("/file-viewer/data/wrong").status_code == 404
    got = client.get(f"/file-viewer/data/{token}")
    assert got.status_code == 200 and got.content == b"the bytes"
    assert got.headers["content-type"] == "application/octet-stream"
    assert got.headers["content-disposition"] == "attachment"
    assert got.headers["x-content-type-options"] == "nosniff"
    assert got.headers["cache-control"] == "no-store"
    assert got.headers["content-security-policy"] == "sandbox; default-src 'none'"
    assert got.headers["cross-origin-resource-policy"] == "same-origin"
    assert not any(h.startswith("access-control") for h in got.headers)
    assert client.get(f"/file-viewer/data/{token}").status_code == 404


def test_a_token_holds_no_bytes_and_reads_them_when_fetched(client, signed_in):
    reads: list = []
    token = file_viewer.issue_token(lambda: reads.append(1) or b"late")
    assert reads == [] and callable(file_viewer._tokens[token][1])
    assert client.get(f"/file-viewer/data/{token}").content == b"late"
    assert reads == [1] and file_viewer._tokens == {}
    gone = file_viewer.issue_token(lambda: None)
    assert client.get(f"/file-viewer/data/{gone}").status_code == 404


def test_data_tokens_die_after_a_minute_and_are_few(client, signed_in, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(file_viewer, "_clock", lambda: now[0])
    token = file_viewer.issue_token(lambda: b"x")
    now[0] += 60
    assert client.get(f"/file-viewer/data/{token}").status_code == 404
    first = file_viewer.issue_token(lambda: b"first")
    for _ in range(50):
        file_viewer.issue_token(lambda: b"more")
    assert len(file_viewer._tokens) == 50 and first not in file_viewer._tokens


def test_a_request_without_a_session_is_not_signed_in(client):
    token = file_viewer.issue_token(lambda: b"x")
    assert client.get(f"/file-viewer/data/{token}").status_code == 403


@pytest.mark.parametrize("base,headers,origin", [
    (f"http://127.0.0.1:{PORT}", {}, f"http://127.0.0.1:{PORT}"),
    ("http://127.0.0.1:8765", {"x-forwarded-proto": "https", "host": "mail.example.test"},
     "https://mail.example.test"),
])
def test_frame_policy_is_exact(base, headers, origin):
    app = FastAPI()
    file_viewer.register_routes(app)
    client = TestClient(app, base_url=base, client=("127.0.0.1", 5000))
    got = client.get("/file-viewer/frame", headers=headers)
    lib = f"{origin}/file-viewer/lib/"
    assert got.headers["content-security-policy"] == (
        f"sandbox allow-scripts; default-src 'none'; script-src {lib}; "
        f"style-src {lib} 'unsafe-inline'; img-src blob: data:; font-src data: blob:; "
        f"connect-src {lib}; base-uri 'none'; form-action 'none'; frame-ancestors 'self'")
    assert got.headers["x-content-type-options"] == "nosniff"
    assert got.headers["referrer-policy"] == "no-referrer"
    assert '<main id="view"></main>' in got.text
    assert got.text.count("<script") == 1 and got.text.count("<link") == 1


def test_no_frame_in_the_ui_may_keep_our_origin():
    for path in UI_DIR.rglob("*"):
        if path.suffix not in {".py", ".js", ".mjs", ".html"} or "pdfjs" in path.parts:
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if "allow-same-origin" in line:  # one docstring says it is absent
                assert line.strip().startswith("or ``allow-same-origin``"), path


@pytest.mark.parametrize("name", ["viewer.js", "panel.js", "drop.js", "imagesize.js"])
def test_scripts_never_turn_text_into_markup_or_code(name):
    text = (UI_DIR / "static" / "viewer" / name).read_text(encoding="utf-8")
    for banned in ("innerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert not re.search(re.escape(banned), text), banned


def _guarded(monkeypatch, kind, method, path, origin="null"):
    captured = []

    class FakeApp:
        def add_middleware(self, cls):
            captured.append(cls)

    monkeypatch.setattr(ui_app, "nicegui_app", FakeApp())
    ui_app._install_host_guard(PORT)
    reached, sent = [], []

    async def inner(scope, receive, send):
        reached.append(1)

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request"}

    scope = {"type": kind, "path": path,
             "headers": [(b"host", f"127.0.0.1:{PORT}".encode()), (b"origin", origin.encode())]}
    if method:
        scope["method"] = method
    asyncio.run(captured[0](inner)(scope, receive, send))
    return bool(reached)


@pytest.mark.parametrize("kind,method,path,allowed", [
    ("http", "GET", "/file-viewer/lib/viewer.js", True),
    ("http", "GET", "/file-viewer/data/x", False),
    ("http", "GET", "/file-viewer/frame", False),
    ("http", "GET", "/", False),
    ("http", "POST", "/file-viewer/lib/viewer.js", False),
    ("websocket", None, "/file-viewer/lib/viewer.js", False),
])
def test_an_opaque_origin_may_only_read_the_library(monkeypatch, kind, method, path, allowed):
    assert _guarded(monkeypatch, kind, method, path) is allowed


def test_the_pdfjs_checksum_list_matches_its_files_and_leaves_itself_out():
    folder = UI_DIR / "static" / "viewer" / "pdfjs"
    listed = dict(line.split(maxsplit=1)[::-1] for line in
                  (folder / "SHA256SUMS").read_text(encoding="utf-8").splitlines())
    assert "SHA256SUMS" not in listed
    for name, digest in listed.items():
        assert hashlib.sha256((folder / name).read_bytes()).hexdigest() == digest, name


def test_pages_may_only_frame_this_app():
    async def page(request):
        kind = request.query_params.get("kind", "html")
        headers = {"Content-Security-Policy": "default-src 'none'"} if kind == "own" else {}
        media = "application/json" if kind == "json" else "text/html; charset=utf-8"
        return Response("x", media_type=media, headers=headers)

    app = Starlette(routes=[Route("/", page)])
    app.add_middleware(ui_app._FrameSrc)
    got = TestClient(app).get
    assert got("/").headers.get_list("content-security-policy") == ["frame-src 'self'"]
    assert got("/?kind=own").headers.get_list("content-security-policy") == ["default-src 'none'"]
    assert "content-security-policy" not in got("/?kind=json").headers


def _picture(header: bytes, length: int = 64) -> list[int]:
    return list(header + bytes(length - len(header)))


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_picture_sizes_are_read_from_the_header(tmp_path):
    def be(n, width=4):
        return n.to_bytes(width, "big")

    def le(n, width=2):
        return n.to_bytes(width, "little")

    png = b"\x89PNG\r\n\x1a\n" + be(13) + b"IHDR" + be(70000) + be(60000)
    jpeg = (b"\xff\xd8\xff\xe0" + be(16, 2) + bytes(14)
            + b"\xff\xc2" + be(17, 2) + b"\x08" + be(9000, 2) + be(8000, 2))
    gif = b"GIF89a" + le(10) + le(10) + bytes(3) + b"\x2c" + le(0) + le(0) + le(9000) + le(7000)
    webp = b"RIFF" + bytes(4) + b"WEBPVP8X" + le(10, 4) + bytes(4) + le(8999, 3) + le(6999, 3)
    cases = [(png, [70000, 60000]), (jpeg, [8000, 9000]), (gif, [9000, 7000]),
             (webp, [9000, 7000]), (b"\x89PNG\r\n\x1a\n", None), (b"\xff\xd8\xff", None),
             (b"nothing", None)]
    shutil.copy(UI_DIR / "static" / "viewer" / "imagesize.js", tmp_path / "imagesize.mjs")
    (tmp_path / "run.mjs").write_text(
        "import { imageSize } from './imagesize.mjs';\n"
        f"const cases = {json.dumps([_picture(c) for c, _ in cases])};\n"
        "console.log(JSON.stringify(cases.map((c) => imageSize(new Uint8Array(c)))));\n", encoding="utf-8")
    out = subprocess.run(["node", str(tmp_path / "run.mjs")], capture_output=True, text=True,
                         timeout=60, check=True)
    assert json.loads(out.stdout) == [want for _, want in cases]


def test_a_page_with_a_broken_size_is_refused_before_the_pixel_budget():
    script = (UI_DIR / "static" / "viewer" / "viewer.js").read_text(encoding="utf-8")
    check = script.index("Number.isFinite(width * height)")
    assert check < script.index("used + width * height > MAX_ALL_PIXELS") < script.index("used += width * height")
