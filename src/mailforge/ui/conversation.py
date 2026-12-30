"""The other mails of an exchange, under the one that is open.

Received mail, mail sent from MailForge and mail sent from another program, oldest first
(``Store.conversation``). A line opens to that mail's text in place; "Open" leads to the mail itself.
"""

from __future__ import annotations

from typing import Any, Callable

from nicegui import ui

from ..mail.html_render import preview
from ..security.inbound_screening import ai_may_read

#: More than this and the older ones wait behind one line.
SHOWN = 6


def split_quote(text: str) -> tuple[str, str]:
    """What was written, and the quoted mail below it."""
    lines = str(text or "").replace("\r", "").rstrip().split("\n")
    end = len(lines)
    while end and (lines[end - 1].lstrip().startswith(">") or not lines[end - 1].strip()):
        end -= 1
    if not any(line.lstrip().startswith(">") for line in lines[end:]):
        return "\n".join(lines), ""
    if end and lines[end - 1].rstrip().endswith(":"):  # "On ... wrote:"
        end -= 1
    own = "\n".join(lines[:end]).rstrip()
    return (own, "\n".join(lines[end:]).strip()) if own else ("\n".join(lines), "")


def _words(entry: dict[str, Any]) -> dict[str, Any]:
    row, kind = entry["row"], entry["kind"]
    if kind == "message":
        held = bool(row["quarantined"]) or not ai_may_read(row["screening_status"])
        return {
            "icon": "call_received", "who": str(row["from_name"] or row["from_addr"] or "Unknown sender"),
            "text": "" if held else str(row["sanitized_text"] or ""),
            "note": "Held: open it to see why." if held else "In Trash." if row["trashed"] else "",
            "url": f"/mail/{entry['id']}",
        }
    note = ""
    if kind == "sent" and row["outcome"] == "UNKNOWN":
        note = "Not confirmed: see Sent."
    elif kind == "sent" and row["outcome"] == "FAILED":
        note = "It was not sent."
    forward = kind == "sent" and row["kind"] == "forward"
    return {
        "icon": "forward" if forward else "send",
        "who": ("You forwarded it to " if forward else "You to ") + str(row["to_addrs"] or "nobody"),
        "text": str(row["body"] or ""), "note": note, "url": f"/sent/{kind}/{entry['id']}",
    }


def render(store: Any, *, message: int | None = None, sent: int | None = None, copy: int | None = None,
           go: Callable[[str], None] | None = None) -> None:
    """Nothing is drawn for a mail that stands alone. ``go`` opens an address (the reader
    saves an open reply first)."""
    from .pages.mail import _short_time

    entries = store.conversation(message=message, sent=sent, copy=copy)
    if len(entries) < 2:
        return
    here = ("message", message) if message is not None else ("sent", sent) if sent is not None else ("copy", copy)
    go = go or ui.navigate.to

    def _line(entry: dict[str, Any]) -> None:
        w = _words(entry)
        is_open = (entry["kind"], entry["id"]) == here
        own, quoted = split_quote(w["text"])
        with ui.expansion().classes("w-full mf-talk" + (" mf-talk--here" if is_open else "")).props(
                "dense data-testid=conversation-line").mark("conversation-line") as item:
            with item.add_slot("header"):
                with ui.row().classes("w-full items-center no-wrap").style("gap: 10px; min-width: 0"):
                    ui.icon(w["icon"], size="18px").style("color: var(--text-tertiary)")
                    with ui.column().classes("col").style("gap: 1px; min-width: 0; overflow: hidden"):
                        ui.label(w["who"]).classes("bb-clip-1").style("font-weight: 650; font-size: 13.5px")
                        ui.label("This mail" if is_open else w["note"] or preview(own) or "(no text)").classes(
                            "bb-clip-1").style("font-size: 12.5px; color: var(--text-secondary)")
                    ui.label(_short_time(entry["at"])).classes("mf-legend").style("white-space: nowrap")
            with ui.column().classes("w-full").style("gap: 8px; padding: 4px 4px 10px 28px"):
                if w["note"]:
                    ui.label(w["note"]).classes("mf-note")
                if own:
                    ui.label(own).style("white-space: pre-wrap; overflow-wrap: anywhere; font-size: 14px")
                if quoted:
                    with ui.expansion("Quoted text").props("dense").classes("w-full"):
                        ui.label(quoted).style("white-space: pre-wrap; overflow-wrap: anywhere; "
                                               "font-size: 13px; color: var(--text-secondary)")
                if not is_open:
                    ui.button("Open", icon="open_in_new", on_click=lambda: go(w["url"])).props(
                        "outline dense no-caps color=primary data-testid=conversation-open").classes("self-start")

    with ui.card().classes("w-full bb-card").style("padding: 12px; gap: 4px").props("data-testid=conversation"):
        ui.label(f"Conversation ({len(entries)})").style("font-weight: 700")
        older, latest = entries[:-SHOWN], entries[-SHOWN:]
        if older:
            box = ui.column().classes("w-full").style("gap: 0")
            with box:
                for entry in older:
                    _line(entry)
            box.set_visibility(False)

            def _show() -> None:
                box.set_visibility(True)
                more.set_visibility(False)

            more = ui.button(f"Show {len(older)} older", icon="unfold_more", on_click=_show).props(
                "flat dense no-caps color=primary")
            more.move(target_index=1)
        with ui.column().classes("w-full").style("gap: 0"):
            for entry in latest:
                _line(entry)
