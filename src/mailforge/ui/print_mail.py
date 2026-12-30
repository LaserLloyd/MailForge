"""Print one mail: its head and its text or layout, without the app around it."""

from __future__ import annotations

import json
from html import escape
from typing import Iterable

from nicegui import ui

from ..mail import html_render as H


def document(subject: str, facts: Iterable[tuple[str, str]], *, html: str = "", text: str = "",
             images: bool = False) -> str:
    """The mail's own layout goes through the reader's cleaner and policy: no scripts, no forms,
    remote pictures only when the reader may show them."""
    if html:
        doc = H.display_document(html, allow_images=images)[0]
    else:
        doc = H.display_document("<div></div>")[0].replace(
            "<div></div>", '<div style="white-space:pre-wrap;overflow-wrap:anywhere">' + escape(text) + "</div>")
    head = f"<h2>{escape(subject)}</h2>" + "".join(
        f"<div><b>{escape(k)}</b> {escape(v)}</div>" for k, v in facts if v) + "<hr>"
    return doc.replace("<body>", "<body>" + head, 1)


def open_dialog(doc: str) -> None:
    """The browser's print dialog for ``doc``. The frame may not run scripts."""
    ui.run_javascript(
        "(()=>{document.getElementById('mf-print')?.remove();const f=document.createElement('iframe');"
        "f.id='mf-print';f.setAttribute('sandbox','allow-same-origin allow-modals');"
        "f.style.cssText='position:fixed;right:0;bottom:0;width:0;height:0;border:0';"
        f"f.srcdoc={json.dumps(doc)};"
        "f.onload=()=>{f.contentWindow.focus();f.contentWindow.print();};document.body.appendChild(f);})()")
