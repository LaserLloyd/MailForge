"""A preview for files, on the assumption that every file is hostile.

The bytes are never rendered by a MailForge page. A frame with its own empty
origin (``sandbox="allow-scripts"`` and a sandbox CSP) draws them: the page
fetches them once with a one-time address and hands them over by message. The
frame can load the viewer's own public files and nothing else.
"""

from __future__ import annotations

import json
import secrets
import time
from pathlib import Path
from typing import Any, Callable

from nicegui import ui
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ..mail.draft_files import size_label

VIEWER_DIR = Path(__file__).resolve().parent / "static" / "viewer"
MAX_PREVIEW_BYTES = 25 * 1024 * 1024
_TOKEN_SECONDS = 60
_MAX_TOKENS = 50
_TEXT_ENDINGS = (".txt", ".csv", ".tsv", ".md", ".log", ".json", ".ics", ".yaml", ".yml", ".ini")
_MEDIA_TYPES = {
    ".js": "text/javascript", ".mjs": "text/javascript", ".css": "text/css",
    ".md": "text/plain; charset=utf-8",
}

#: relative path -> (file, media type), fixed when the module loads. A request
#: path is only ever looked up here, never joined to a folder.
_LIB: dict[str, tuple[Path, str]] = {
    p.relative_to(VIEWER_DIR).as_posix(): (p, _MEDIA_TYPES.get(p.suffix, "application/octet-stream"))
    for p in sorted(VIEWER_DIR.rglob("*")) if p.is_file()
}

#: Never the bytes themselves: an address nobody fetches must not keep a file in memory.
_tokens: dict[str, tuple[float, Callable[[], bytes | None]]] = {}
_clock: Callable[[], float] = time.monotonic

_FRAME = (
    "<!doctype html>\n"
    '<html lang="en"><head><meta charset="utf-8"><title>File preview</title>\n'
    '<link rel="stylesheet" href="/file-viewer/lib/viewer.css">\n'
    "</head><body>\n"
    '<main id="view"></main>\n'
    '<script type="module" src="/file-viewer/lib/viewer.js" crossorigin="anonymous"></script>\n'
    "</body></html>\n"
)


def sniff(data: bytes, name: str) -> str:
    """"pdf", "image", "text" or "" (no preview), decided on the bytes."""
    if len(data) > MAX_PREVIEW_BYTES:
        return ""
    # A PDF may have junk before its header, so an .html file with "%PDF-" early
    # on counts as PDF. That is fine: it goes to pdf.js, which draws PDF pages
    # or says it is broken; nothing ever reads it as HTML.
    if b"%PDF-" in data[:1024]:
        return "pdf"
    if (data.startswith(b"\x89PNG\r\n\x1a\n") or data.startswith(b"\xff\xd8\xff")
            or data.startswith((b"GIF87a", b"GIF89a"))
            or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")):
        return "image"
    if str(name).lower().endswith(_TEXT_ENDINGS) and b"\x00" not in data[:64 * 1024]:
        return "text"
    return ""


def issue_token(load: Callable[[], bytes | None]) -> str:
    """An address for what ``load`` returns that works once and for a minute."""
    now = _clock()
    for old in [t for t, (expires, _) in _tokens.items() if expires <= now]:
        del _tokens[old]
    while len(_tokens) >= _MAX_TOKENS:
        del _tokens[next(iter(_tokens))]
    token = secrets.token_urlsafe(32)
    _tokens[token] = (now + _TOKEN_SECONDS, load)
    return token


def _take(token: str) -> bytes | None:
    found = _tokens.pop(token, None)
    if found is None or found[0] <= _clock():
        return None
    return found[1]()


def _signed_in(request: Request) -> bool:
    from . import app as ui_app

    return ui_app._signed_in(request)


def _own_origin(request: Request) -> str:
    from . import app as ui_app

    scheme = "https" if ui_app._https_request(request) else "http"
    return f"{scheme}://{request.headers.get('host', '')}"


def _not_found() -> Response:
    return JSONResponse({"detail": "not found"}, status_code=404)


def _frame(request: Request) -> Response:
    lib = f"{_own_origin(request)}/file-viewer/lib/"
    # In a sandboxed page 'self' matches nothing, so sources carry the full address.
    csp = (
        "sandbox allow-scripts; default-src 'none'; "
        f"script-src {lib}; style-src {lib} 'unsafe-inline'; "
        "img-src blob: data:; font-src data: blob:; "
        f"connect-src {lib}; base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
    )
    return Response(_FRAME, media_type="text/html; charset=utf-8", headers={
        "Content-Security-Policy": csp,
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-cache",
    })


def _lib(path: str) -> Response:
    entry = _LIB.get(path)
    if entry is None:
        return _not_found()
    file, media_type = entry
    return Response(file.read_bytes(), media_type=media_type, headers={
        "Access-Control-Allow-Origin": "*",  # public library files, no data
        "X-Content-Type-Options": "nosniff",
        "Cross-Origin-Resource-Policy": "cross-origin",
        "Cache-Control": "no-cache",
    })


async def _data(request: Request, token: str) -> Response:
    if not _signed_in(request):
        return JSONResponse({"detail": "forbidden"}, status_code=403)
    data = _take(token)
    if data is None:
        return _not_found()
    return Response(data, media_type="application/octet-stream", headers={
        "Content-Disposition": "attachment",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
        "Content-Security-Policy": "sandbox; default-src 'none'",
        "Cross-Origin-Resource-Policy": "same-origin",
    })


def register_routes(app: Any) -> None:
    """Add the viewer routes to ``app`` (idempotent)."""
    if any(getattr(r, "path", None) == "/file-viewer/frame" for r in app.routes):
        return
    app.get("/file-viewer/frame")(_frame)
    app.get("/file-viewer/lib/{path:path}")(_lib)
    app.get("/file-viewer/data/{token}")(_data)


def run_with_script(name: str, ready: str, call: str) -> None:
    """Run ``call`` once ``window.<ready>`` exists, loading the lib script ``name``
    first. (A script tag added as HTML after page load would never run.) All three
    arguments are fixed text and numbers from this package."""
    tag = json.dumps(f"mf-js-{ready}")
    ui.run_javascript(
        "(()=>{const go=()=>{" + call + "};"
        f"if(window.{ready})return go();"
        f"let s=document.getElementById({tag});"
        "if(!s){s=document.createElement('script');"
        f"s.id={tag};s.src={json.dumps('/file-viewer/lib/' + name)};"
        "document.head.appendChild(s);}"
        "s.addEventListener('load',go);})()"
    )


def open_panel(
    name: str,
    size: int,
    load: Callable[[], bytes | None],
    *,
    note: str = "",
    on_allow: Callable[[], None] | None = None,
    on_remove: Callable[[], None] | None = None,
) -> None:
    """Show one file beside the page (full screen when narrow). One at a time."""
    client = ui.context.client
    old = getattr(client, "_mf_file_panel", None)
    if old is not None and not old.is_deleted:
        old.delete()
    data = load()
    kind = sniff(data, name) if data is not None else ""

    with client.content:
        panel = ui.element("aside").classes("mf-panel").mark("file-panel")
    client._mf_file_panel = panel
    panel._props["aria-label"] = "File preview"

    def _close() -> None:
        if not panel.is_deleted:
            panel.delete()

    def _download() -> None:
        fresh = load()
        if fresh is None:
            ui.notify("This file is no longer there.", type="warning")
            return
        ui.download.content(fresh, filename=name, media_type="application/octet-stream")

    def _then_close(action: Callable[[], None]) -> None:
        _close()
        action()

    frame = None
    with panel:
        with ui.element("div").classes("mf-panel__head"):
            with ui.column().classes("mf-panel__title").style("gap: 0"):
                ui.label(name).classes("mf-panel__name")
                ui.label(size_label(size) + (f" · {note}" if note else "")).classes("mf-file__meta")
            if on_allow is not None:
                ui.button("Allow", on_click=lambda: _then_close(on_allow)).props(
                    "outline no-caps color=primary").mark("panel-allow")
            if on_remove is not None:
                ui.button("Remove", on_click=lambda: _then_close(on_remove)).props(
                    "outline no-caps color=negative").mark("panel-remove")
            ui.button("Download", icon="download", on_click=_download).props("flat no-caps").mark(
                "panel-download")
            ui.button(icon="close", on_click=_close).props(
                'flat round dense data-mf-close aria-label="Close the preview"').mark("panel-close")
        if kind:
            frame = ui.element("iframe").classes("mf-panel__frame")
            frame._props["sandbox"] = "allow-scripts"
            frame._props["referrerpolicy"] = "no-referrer"
            frame._props["src"] = "/file-viewer/frame"
            frame._props["title"] = "File preview (sandboxed)"
        else:
            with ui.column().classes("mf-panel__none items-center"):
                ui.icon("description", size="42px")
                ui.label(name).classes("mf-panel__name")
                ui.label(size_label(size))
                ui.label("No preview for this kind of file. Download it to open it."
                         if data is not None else "This file is no longer there.")
    call = "window.mfViewer.focusClose()"
    if frame is not None:
        url = f"/file-viewer/data/{issue_token(load)}"
        call += f";window.mfViewer.show({json.dumps(frame.id)}, {json.dumps(url)}, {json.dumps(kind)})"
    run_with_script("panel.js", "mfViewer", call)
