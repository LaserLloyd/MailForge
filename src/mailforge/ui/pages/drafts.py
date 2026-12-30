"""Drafts: every mail being written, on one page.

The owner's own new mails, replies being written under a mail, and replies prepared by
MailForge or an agent. Reading and deleting only: this page never sends.
A reply nobody typed in is not listed (``Store.list_open_drafts``).
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

from nicegui import ui

from ...triage.today import FORWARD_MARK
from .. import presend, theme
from .. import triage_view as TV
from ..confirm import ask_first

log = logging.getLogger(__name__)

#: (key, label) — the tabs, in order.
VIEWS: list[tuple[str, str]] = [
    ("all", "All"),
    ("yours", "Yours"),
    ("prepared", "Prepared for you"),
]
_EMPTY = {
    "all": "Mails you are writing and replies prepared for you appear here.",
    "yours": "A new mail or a reply you started appears here until you send or delete it.",
    "prepared": "Replies written by MailForge or an agent wait here for you to read them.",
}
_KINDS = {"reply": "Reply", "forward": "Forward"}
_SOURCE = {
    "trashed": "is in Trash",
    "held": "is held",
}
#: How the last Send of a draft ended, when it did not go out for certain.
_TRIED = {
    "FAILED": "The last send failed. Open it to try again.",
    "UNKNOWN": "A send was cut off and may have gone out. Look in Sent first.",
}


def _url(view: str, account: str = "", q: str = "") -> str:
    query = {k: v for k, v in {"view": view if view != "all" else "", "account": account, "q": q}.items() if v}
    return "/drafts" + ("?" + urlencode(query) if query else "")


def first_line(body: str) -> str:
    """The first line written in the draft: never the quoted or forwarded mail, the
    "… wrote:" line above a quote, or the signature mark."""
    lines = str(body or "").replace("\r", "").split("\n")
    greeting = ""
    for i, raw in enumerate(lines):
        line = raw.strip()
        if line == FORWARD_MARK or line == "--":
            break
        following = next((t.strip() for t in lines[i + 1:] if t.strip()), "")
        if not line or line.startswith(">") or (line.endswith("wrote:") and following.startswith(">")):
            continue
        if not greeting and len(line) < 40 and line.endswith((",", "、", "，")):
            greeting = line  # "Hello Sam," says little when more follows
            continue
        return line[:200]
    return greeting


def _when(ts: Any) -> str:
    try:
        return datetime.fromisoformat(str(ts)).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return str(ts or "")[:16].replace("T", " ")


def _plural(n: int) -> str:
    return f"{n} draft{'s' if n != 1 else ''}"


def render(store: Any, settings: object, *, view: str = "all", account: str = "", q: str = "") -> None:
    view = view if view in dict(VIEWS) else "all"
    q = str(q or "").strip()

    def _go(**changes: str) -> None:
        ui.navigate.to(_url(view, **{"account": account, "q": q, **changes}))

    account = TV.box_bar(store, settings, current="drafts", account=account, q=q,
                         search="Search drafts", go=_go)
    mailboxes = len(getattr(settings, "imap_accounts", []) or [])
    selected: set[int] = set()
    shown: list[dict[str, Any]] = []

    tabs = ui.element("div").classes("mf-bar")
    theme.note("Drafts stay on this computer. Nothing here can send.")

    def _delete(ids: list[int]) -> None:
        done = 0
        for did in ids:
            try:
                done += bool(store.delete_open_draft(did))
            except Exception:  # noqa: BLE001
                log.exception("could not delete draft %s", did)
        ui.notify(
            f"Deleted {done} of {_plural(len(ids))}."
            + ("" if done == len(ids) else " The others were already gone or could not be deleted."),
            type="positive" if done == len(ids) else "warning",
        )
        _list.refresh()

    def _ask_delete(ids: list[int]) -> None:
        if not ids:
            return
        one = len(ids) == 1
        ask_first(
            "Delete this draft?" if one else f"Delete {_plural(len(ids))}?",
            ("It is" if one else "They are") + " gone for good. This cannot be undone.",
            "Delete draft" if one else f"Delete {_plural(len(ids))}",
            lambda: _delete(ids),
        )

    @ui.refreshable
    def _list() -> None:
        selected.clear()
        shown.clear()
        tabs.clear()
        try:
            counts = store.open_draft_counts(account, q)
            shown.extend(store.list_open_drafts(view, account, q))
            prepared = {d["id"] for d in store.list_open_drafts("prepared", account, q)}
        except Exception as e:  # noqa: BLE001 - never show an empty list for a failed read
            log.warning("could not list drafts: %s", type(e).__name__)
            TV.load_failed("Your drafts", e, _list.refresh)
            return
        with tabs:
            TV.tab_row("Which drafts", VIEWS, view, lambda key: _url(key, account, q), counts)
        if q:
            TV.search_line(len(shown), "in Drafts", clear=_url(view, account), everywhere=q, account=account)
        if not shown and q:
            theme.empty("search_off", "No draft matches", "Try fewer words, or part of an address.")
            return
        if not shown:
            box = theme.empty("edit_note", "No drafts here", _EMPTY[view])
            with box:
                ui.button("New mail", icon="edit", on_click=lambda: ui.navigate.to("/compose")).props(
                    "unelevated no-caps color=primary")
            return

        boxes: list[tuple[int, Any]] = []

        def _sync() -> None:
            delete_btn.set_visibility(bool(selected))
            delete_btn.set_text(f"Delete {_plural(len(selected))}")

        def _pick(did: int, on: bool) -> None:
            selected.add(did) if on else selected.discard(did)
            _sync()

        def _all(on: bool) -> None:
            for _did, box in boxes:
                box.value = on

        with ui.row().classes("w-full items-center").style("gap: 12px; min-height: 44px"):
            ui.checkbox("Select all", on_change=lambda e: _all(bool(e.value))).props(
                "dense data-testid=drafts-select-all").mark("drafts-select-all")
            delete_btn = ui.button(
                "Delete", icon="delete", on_click=lambda: _ask_delete(sorted(selected))
            ).props("outline no-caps color=negative data-testid=drafts-delete-selected")
            delete_btn.set_visibility(False)
        with ui.element("div").classes("bb-card mf-list w-full"):
            for draft in shown:
                boxes.append((draft["id"], _row(draft, draft["id"] in prepared, _pick)))

    def _row(draft: dict[str, Any], prepared: bool, pick: Any) -> Any:
        did, url = draft["id"], draft["url"]
        to = draft["recipient"].strip().rstrip(",; ")
        row = ui.element("div").classes("bb-row w-full").props(
            "tabindex=0 data-testid=draft-row").mark("draft-row")
        row._props["aria-label"] = (
            f"Open the draft to {to or 'no recipient yet'}: {theme.clean_subject(draft['subject'])}")
        row.on("click", lambda: ui.navigate.to(url))
        row.on("keydown.enter", lambda: ui.navigate.to(url),
               js_handler="(e) => { if (e.target === e.currentTarget) emit(); }")
        with row, ui.row().classes("w-full items-start no-wrap").style("gap: 10px"):
            box = ui.checkbox(on_change=lambda e: pick(did, bool(e.value))).props(
                "dense data-testid=draft-check").mark("draft-check")
            box._props["aria-label"] = "Select this draft"
            box.on("click", js_handler="(e) => e.stopPropagation()")
            with ui.column().classes("col").style("gap: 3px; min-width: 0"):
                small = "font-size: 12.5px; color: var(--text-tertiary)"
                ui.label(f"To: {to}" if to else "No recipient yet").classes("bb-clip-1").style(small)
                theme.subject_label(draft["subject"], style="font-weight: 700")
                line = first_line(draft["body"])
                if line:
                    ui.label(line).classes("bb-clip-1").style(
                        "font-size: 12.5px; color: var(--text-secondary)")
                with ui.row().classes("items-center").style("gap: 4px 8px"):
                    if draft["kind"] in _KINDS:
                        theme.badge(_KINDS[draft["kind"]], "accent")
                    agent = presend.agent_label(draft["author"])
                    if agent:
                        ui.label(f"Written by {agent}").style(small + "; font-weight: 700")
                    elif prepared:
                        ui.label("Prepared by MailForge").style(small + "; font-weight: 700")
                    if draft["files"]:
                        ui.label(f"{draft['files']} file{'s' if draft['files'] != 1 else ''}").style(small)
                    if mailboxes > 1 and draft["mailbox"]:
                        ui.label(draft["mailbox"]).style(small)
                    ui.label(_when(draft["changed_at"])).style(small)
                if draft["tried"] in _TRIED:
                    ui.label(_TRIED[draft["tried"]]).style(
                        "font-size: 12.5px; font-weight: 600; color: var(--danger-text)").props(
                        "data-testid=draft-tried")
                if draft["source_state"]:
                    whose = "The mail it passes on" if draft["kind"] == "forward" else "The mail it answers"
                    ui.label(f"{whose} {_SOURCE[draft['source_state']]}.").style(
                        "font-size: 12.5px; color: var(--warning-text)")
            delete = ui.button(icon="delete").props(
                'flat round dense color=negative aria-label="Delete draft" data-testid=draft-delete'
            ).mark("draft-delete")
            delete.on("click", lambda _e: _ask_delete([did]),
                      js_handler="(e) => { e.stopPropagation(); emit(); }")
        return box

    with ui.column().classes("w-full").style("gap: 8px"):
        _list()

    def _on_key(e: Any) -> None:
        if not e.action.keydown or e.modifiers.ctrl or e.modifiers.meta or e.modifiers.alt:
            return
        key = str(e.key)
        if key in ("j", "k") and shown:
            ui.navigate.to(shown[0 if key == "j" else -1]["url"])
        elif key == "c":
            ui.navigate.to("/compose")

    ui.keyboard(on_key=_on_key)
