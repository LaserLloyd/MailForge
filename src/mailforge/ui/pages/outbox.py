"""Sent — everything on its way out, and everything that went out.

Three populations, one list, newest first:

  * **Staged** — an agent called ``prepare_send`` and is holding a one-time
    token, waiting for a human to say yes. Nothing has been transmitted.
  * **Transmitted** — a row in ``sent_messages``, written before the SMTP
    socket opened and stamped with the result afterwards.
  * **Sent from another program** — a row in ``sent_copies``, read from the mailbox's
    Sent folder on the server (``mail/sent_sync.py``).

Every row carries exactly one status chip and there is no ambiguous state:

  ============================  =======  =====================================
  chip                          colour   meaning
  ============================  =======  =====================================
  Not sent, awaiting approval   amber    staged, token live, nothing sent
  Expired, never sent           grey     staged, token lapsed; it cannot send
  Sending, result not recorded  red      transmission opened, never completed
  Unknown: token used…          red      token consumed, no transmission row
  Sent <local time>             green    left the SMTP relay
  Failed: <reason>              red      SMTP refused it
  ============================  =======  =====================================

The two red states are the point of this page: a message whose fate is unknown
must look like a problem, never like a success.

This page NEVER sends. Staged rows link to the existing approval screen; no
new send-triggering control exists here.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

from nicegui import run, ui

from ...db.sent_copies_store import match_words
from ...mail.draft_files import size_label
from ...mail.html_render import preview
from .. import conversation, file_viewer, theme
from .. import triage_view as TV
from ..markdown import safe_markdown
from .mail import _short_time, _value

log = logging.getLogger(__name__)

PAGE_SIZE = 100
_MAX_SCAN = 2000

#: (key, label) — the view selector, in order.
VIEWS: list[tuple[str, str]] = [
    ("all", "All"),
    ("pending", "Needs attention"),
    ("problems", "Problems"),
]


def _local(ts: Any) -> str:
    """ISO-8601 UTC (how everything is stored) rendered in local time."""
    text = str(ts or "").strip()
    if not text:
        return ""
    try:
        return datetime.fromisoformat(text).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return text[:19].replace("T", " ")


def status_of(row: Any, kind: str) -> tuple[str, str, str]:
    """``(state, chip label, badge kind)`` for one outbox row.

    ``state`` is the machine-readable name used by tests and filters:
    STAGED | EXPIRED | UNKNOWN | IN_FLIGHT | SENT | FAILED.
    """
    if kind == "copy":
        return ("SENT", f"Sent {_local(_value(row, 'created_at'))}", "success")
    if kind == "staged":
        status = str(_value(row, "status", "") or "").upper()
        if status == "EXPIRED":
            return ("EXPIRED", "Expired, never sent", "")
        if status == "UNKNOWN":
            return (
                "UNKNOWN",
                "Unknown: token used, no transmission recorded",
                "error",
            )
        return ("STAGED", "Not sent, awaiting approval", "warning")

    outcome = str(_value(row, "outcome", "") or "").upper()
    if outcome == "SENT":
        return ("SENT", f"Sent {_local(_value(row, 'completed_at'))}".strip(), "success")
    if outcome == "FAILED":
        return ("FAILED", "Not sent", "error")
    return ("IN_FLIGHT", "Sending, result not recorded", "error")


def collect_rows(store: Any, view: str = "all", scan: int = _MAX_SCAN, *, account: str = "",
                 q: str = "") -> list[tuple[str, Any]]:
    """The three populations as one newest-first list of ``(kind, row)``. ``account`` is a
    mailbox name; ``q`` finds its words in the addresses, subject, text and file names."""
    keep = {
        "all": {"STAGED", "EXPIRED", "UNKNOWN", "IN_FLIGHT", "SENT", "FAILED"},
        "pending": {"STAGED", "IN_FLIGHT", "UNKNOWN"},
        "sent": {"SENT"},
        "problems": {"FAILED", "UNKNOWN", "IN_FLIGHT", "EXPIRED"},
    }[view]
    address = str(next((a["username"] for a in store.list_accounts(kind="imap")
                        if a["name"] == account), "") or "").lower()

    def _here(row: Any) -> bool:
        return not account or str(_value(row, "from_addr", "") or "").lower() == address

    entries: list[tuple[str, Any]] = []
    if view != "sent":
        wanted = q.lower().split()
        for r in store.list_staged_sends(limit=scan):
            text = " ".join(str(_value(r, k, "") or "") for k in ("recipient", "subject", "body")).lower()
            if _here(r) and all(w in text for w in wanted):
                entries.append(("staged", r))
    words, values = match_words(q, ("to_addrs", "cc_addrs", "bcc_addrs", "subject", "body", "files_json"))
    entries += [("sent", r) for r in store.conn.execute(
        f"SELECT * FROM sent_messages WHERE {words} ORDER BY created_at DESC, id DESC LIMIT ?",
        [*values, scan]).fetchall() if _here(r)]
    if view in {"all", "sent"}:
        entries += [("copy", r) for r in store.list_sent_copies(account=account, q=q, limit=scan)]
    entries.sort(key=lambda e: str(_value(e[1], "created_at", "") or ""), reverse=True)
    return [e for e in entries if status_of(e[1], e[0])[0] in keep]


def _row_url(kind: str, row_id: int) -> str:
    return f"/sent/{kind}/{int(row_id)}"


def _list_url(**params: str) -> str:
    query = {k: v for k, v in params.items() if v}
    return "/sent" + ("?" + urlencode(query) if query else "")


def _recipients(kind: str, row: Any) -> str:
    return str(
        (_value(row, "recipient", "") if kind == "staged" else _value(row, "to_addrs", ""))
        or ""
    )


def _error(row: Any) -> str:
    """The mail server's own words, for the owner."""
    return str(_value(row, "owner_error", "") or _value(row, "error_text", "") or "")


def _copies(kind: str, row: Any) -> list[tuple[str, str]]:
    """Cc and Bcc of a sent mail, those it had. Bcc is shown to the owner only."""
    if kind == "staged":
        return []
    return [(label, str(value)) for label, value in (
        ("Cc", _value(row, "cc_addrs", "")), ("Bcc", _value(row, "bcc_addrs", ""))) if value]


def _from_addr(kind: str, row: Any) -> str:
    return str(_value(row, "from_addr", "") or "")


def _body(kind: str, row: Any) -> str:
    return str(_value(row, "body", "") or "")


def _files(raw: Any) -> list[dict[str, Any]]:
    """The files that went with a mail: ``name``, ``size`` and, from here, ``sha256``."""
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(items, list):
        return []
    files: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("filename") or "").strip()
        if not name:
            continue
        try:
            size = int(item.get("size") or item.get("size_bytes") or 0)
        except (TypeError, ValueError):
            size = 0
        files.append({"name": name, "size": size, "sha256": str(item.get("sha256") or "")})
    return files


def _origin_label(kind: str, row: Any) -> str:
    if kind == "copy":
        return "sent from another program"
    if kind == "staged":
        return f"staged by {str(_value(row, 'author', '') or 'an agent')}"
    return {
        "ui_draft": "a reply you approved",
        "ui_compose": "written in Compose",
        "agent_bridge": "relayed for an agent",
    }.get(str(_value(row, "origin", "") or ""), "sent")


def _append_note(row: Any) -> tuple[str, str] | None:
    """(text, colour var) describing the IMAP Sent-folder copy, or None."""
    status = str(_value(row, "imap_append", "") or "").upper()
    folder = str(_value(row, "imap_folder", "") or "")
    note = str(_value(row, "imap_note", "") or "")
    if status == "OK":
        return (f"Copy saved to the “{folder or 'Sent'}” folder.", "var(--text-tertiary)")
    if status == "FAILED":
        return (
            f"Mail was sent, but the Sent-folder copy failed{f': {note}' if note else ''}.",
            "var(--warning-text)",
        )
    if status == "SKIPPED":
        return (
            f"No Sent-folder copy{f' ({note})' if note else ''}.",
            "var(--text-tertiary)",
        )
    return None


# --------------------------------------------------------------------------- #
# List page
# --------------------------------------------------------------------------- #
def render(store: Any, settings: object, *, view: str = "all", page: int = 0,
           account: str = "", q: str = "") -> None:
    view = view if view in dict(VIEWS) else "all"
    page = max(0, int(page))
    q = str(q or "").strip()

    def _url(**changes: str) -> str:
        now = {"view": view if view != "all" else "", "account": account, "q": q,
               "page": str(page) if page else ""}
        if "page" not in changes:
            now["page"] = ""
        return _list_url(**{**now, **changes})

    account = TV.box_bar(store, settings, current="sent", account=account, q=q,
                         search="Search sent mail", go=lambda **ch: ui.navigate.to(_url(**ch)))
    counts = store.outbox_counts()
    # Only when something waits, failed or was cut off: else there is one list.
    with ui.element("div").classes("mf-bar") as narrower:
        TV.tab_row("Which sent mail", VIEWS, view, lambda key: _url(view="" if key == "all" else key))
        with ui.element("div").classes("mf-counts").props("data-testid=outbox-counts"):
            for label, n, tone in (
                ("awaiting approval", int(counts["staged"]), "warning"),
                ("unresolved", int(counts["unknown"]) + int(counts["in_flight"]), "error"),
                ("failed", int(counts["failed"]), "error"),
            ):
                if n:
                    ui.label(f"{n} {label}").style(f"color: {theme.tone_text(tone)}; font-weight: 600")
    narrower.set_visibility(view != "all" or any(
        int(counts[k]) for k in ("staged", "expired", "unknown", "in_flight", "failed")))

    try:
        entries = collect_rows(store, view, account=account, q=q)
    except Exception as e:  # noqa: BLE001 - never show an empty list for a failed read
        log.warning("could not list sent mail: %s", type(e).__name__)
        TV.load_failed("Your sent mail", e, lambda: ui.navigate.to(_url(page=str(page))))
        return
    window = entries[page * PAGE_SIZE: (page + 1) * PAGE_SIZE]

    def _on_key(e: Any) -> None:
        if not e.action.keydown or e.modifiers.ctrl or e.modifiers.meta or e.modifiers.alt:
            return
        key = str(e.key)
        if key in ("j", "k") and window:
            kind, row = window[0 if key == "j" else -1]
            ui.navigate.to(_row_url(kind, int(row["id"])))
        elif key == "c":
            ui.navigate.to("/compose")

    ui.keyboard(on_key=_on_key)

    if q:
        TV.search_line(len(entries), "in Sent", clear=_url(q=""), everywhere=q, account=account)
    if not window:
        if q:
            theme.empty("search_off", "No sent mail matches",
                        "Try fewer words, or part of an address.")
        elif view in {"pending", "problems"}:
            theme.empty("task_alt", "Nothing here needs you",
                        "Mail that waits for your approval, failed or was cut off is listed here.")
        else:
            theme.empty("send", "Nothing here yet",
                        "Mail you send appears here, also mail sent from other programs "
                        "(read from this mailbox's Sent folder every few minutes).")
        return

    with ui.column().classes("w-full").style("gap: 8px"):
        with ui.element("div").classes("bb-card mf-list"):
            for kind, row in window:
                _render_row(kind, row, show_from=not account)
        if len(entries) > PAGE_SIZE:
            with ui.row().classes("w-full items-center justify-between").style("padding: 4px 2px"):
                newer = ui.button("Newer", icon="chevron_left",
                                  on_click=lambda: ui.navigate.to(_url(page=str(page - 1)))
                                  ).props("flat dense no-caps")
                newer.set_enabled(page > 0)
                ui.label(f"Page {page + 1} · {len(window)} of {len(entries)}").classes("mf-legend")
                older = ui.button("Older", icon="chevron_right",
                                  on_click=lambda: ui.navigate.to(_url(page=str(page + 1)))
                                  ).props("flat dense no-caps")
                older.set_enabled((page + 1) * PAGE_SIZE < len(entries))
        theme.note("Sent here lists what went out from MailForge and what is in the Sent folder on the mail "
                   "server, from the last twelve months on.")


def _render_row(kind: str, row: Any, *, show_from: bool = True) -> None:
    state, label, badge_kind = status_of(row, kind)
    url = _row_url(kind, int(_value(row, "id")))
    subject = theme.clean_subject(_value(row, "subject", ""))
    to = _recipients(kind, row)
    small = "font-size: 12.5px; color: var(--text-tertiary)"
    item = ui.element("div").classes("bb-row w-full").props("tabindex=0 data-testid=sent-row").mark("sent-row")
    item._props["aria-label"] = f"Open the mail to {to or 'nobody'}: {subject}"
    item.on("click", lambda: ui.navigate.to(url))
    item.on("keydown.enter", lambda: ui.navigate.to(url))
    with item, ui.column().classes("w-full").style("gap: 3px; min-width: 0"):
        with ui.row().classes("w-full items-center no-wrap").style("gap: 10px"):
            ui.label(f"To: {to}" if to else "No recipient").classes("col bb-clip-1").style(
                "font-weight: 650; color: var(--text-primary)")
            files = _files(_value(row, "files_json"))
            if files:
                ui.icon("attach_file", size="16px").style("color: var(--text-tertiary)").tooltip(
                    ", ".join(f["name"] for f in files))
            ui.label(_short_time(_value(row, "created_at"))).style(small + "; white-space: nowrap")
        theme.subject_label(subject)
        line = preview(conversation.split_quote(_body(kind, row))[0]).replace("**", "")
        if line:
            ui.label(line).classes("bb-clip-1").style("font-size: 12.5px; color: var(--text-secondary)")
        with ui.row().classes("items-center").style("gap: 4px 8px"):
            if state != "SENT":
                theme.badge(label, badge_kind)
            if state == "FAILED" and _error(row):
                ui.label(_error(row)).style("font-size: 12.5px; color: var(--danger-text); overflow-wrap: anywhere")
            for caption, value in _copies(kind, row):
                ui.label(f"{caption}: {value}").classes("bb-clip-1").style(small)
            if show_from:
                ui.label(f"From {_from_addr(kind, row) or 'an unknown address'}").style(small)
            if kind != "sent" or _value(row, "origin") == "agent_bridge":
                ui.label(_origin_label(kind, row).capitalize()).style(small)
            if kind == "sent" and state == "SENT" and str(
                    _value(row, "imap_append", "") or "").upper() in {"FAILED", "SKIPPED"}:
                theme.badge("no Sent-folder copy", "warning")


# --------------------------------------------------------------------------- #
# One mail
# --------------------------------------------------------------------------- #
def _fact(caption: str, value: str, *, mono: bool = False) -> None:
    with ui.row().classes("w-full no-wrap bb-kv").style("gap: 8px"):
        ui.label(caption).style("font-size: 12.5px; color: var(--text-tertiary); min-width: 168px")
        ui.label(value).classes("bb-mono" if mono else "").style(
            "font-size: 12.5px; overflow-wrap: anywhere")


def _files_card(store: Any, settings: object, kind: str, row: Any) -> None:
    """What was attached. A file opens from the draft while it is still kept there, else from
    the copy of the mail in the Sent folder on the server."""
    files = _files(_value(row, "files_json"))
    if not files:
        return
    copy = row if kind == "copy" else store.sent_copy_of(_value(row, "smtp_message_id"))
    draft_id = _value(row, "draft_id") if kind == "sent" else None

    def _load(index: int) -> bytes:
        from ...mail.sent_sync import load_file

        if draft_id is not None:
            for kept in store.list_draft_attachments(int(draft_id)):
                if kept.sha256 == files[index]["sha256"]:
                    return store.draft_attachment_content(int(draft_id), kept.id)[1]
        if copy is None:
            raise RuntimeError("There is no copy of this mail in the Sent folder on the server.")
        return load_file(settings, copy, index)

    async def _open(index: int, download: bool, spinner: Any) -> None:
        spinner.set_visibility(True)
        try:
            data = await run.io_bound(_load, index)
        except Exception as e:  # noqa: BLE001
            from ...mail.problems import explain

            log.warning("a sent file could not be read: %s", type(e).__name__)
            ui.notify(str(e) if isinstance(e, RuntimeError) else explain(str(e)).what, type="negative")
            return
        finally:
            spinner.set_visibility(False)
        name = files[index]["name"]
        if download:
            ui.download.content(data, filename=name, media_type="application/octet-stream")
        else:
            file_viewer.open_panel(name, len(data), lambda: data)

    with ui.card().classes("w-full bb-card").style("padding: 12px; gap: 6px").props("data-testid=sent-files"):
        with ui.row().classes("items-center").style("gap: 7px"):
            ui.icon("attach_file", size="18px").style("color: var(--text-secondary)")
            ui.label(f"Files ({len(files)})").style("font-weight: 700")
        for i, f in enumerate(files):
            with ui.row().classes("w-full items-center no-wrap").style("gap: 8px"):
                name = ui.label(f"{f['name']} ({size_label(f['size'])})").classes("col bb-clip-1 mf-file__name").props(
                    "role=button tabindex=0").mark("sent-file")
                spinner = ui.spinner(size="18px")
                spinner.set_visibility(False)
                name.on("click", lambda _e, n=i, s=spinner: _open(n, False, s))
                name.on("keydown.enter", lambda _e, n=i, s=spinner: _open(n, False, s))
                get = ui.button(icon="download", on_click=lambda n=i, s=spinner: _open(n, True, s)).props(
                    "flat round dense").tooltip("Download")
                get._props["aria-label"] = f"Download {f['name']}"


def render_detail(store: Any, settings: object, kind: str, row_id: int) -> None:
    """One mail: what went out, with its files and conversation; how it went, if not well."""
    getter = {"staged": store.get_staged_send, "sent": store.get_sent_message,
              "copy": store.get_sent_copy}.get(kind)
    row = getter(int(row_id)) if getter is not None else None
    if row is None:
        box = theme.empty("search_off", "This mail is not here any more",
                          "It was deleted, or removed from the Sent folder on the mail server.")
        with box:
            ui.button("Back to Sent", on_click=lambda: ui.navigate.to("/sent")).props("flat no-caps")
        return

    state, label, badge_kind = status_of(row, kind)
    with ui.row().classes("w-full items-center").style("gap: 10px"):
        # history: back to the page and the search it was opened from
        ui.button("Back", icon="arrow_back").props("flat no-caps").on(
            "click", js_handler="() => document.referrer.includes('/sent') ? history.back() : location.assign('/sent')")
        ui.space()
        theme.badge(label, badge_kind)

    with ui.column().classes("w-full").style("gap: 2px"):
        theme.subject_label(_value(row, "subject", ""), full=True,
                            style="font-size: 19px; font-weight: 700; line-height: 1.3")
        for prefix, value in (("To:", _recipients(kind, row) or "(none)"),
                              *((f"{c}:", v) for c, v in _copies(kind, row)),
                              ("From:", _from_addr(kind, row) or "(unknown)")):
            theme.copyable_addresses(value, prefix=prefix, style="overflow-wrap: anywhere").classes("mf-who")

    danger = "font-size: 13px; color: var(--danger-text); overflow-wrap: anywhere"
    draft_id = _value(row, "draft_id") if kind != "copy" else None
    draft = store.get_draft(int(draft_id)) if draft_id is not None else None
    reopen = ""
    if state == "STAGED":
        ui.label("Nothing has been transmitted. To send it, open the draft and use Send there: you see "
                 "the whole mail and confirm it first.").style("font-size: 13px; color: var(--warning-text)")
        reopen = "Open the draft to review and approve"
    elif state == "EXPIRED":
        ui.label("The one-time authorisation lapsed without being used. This message cannot be sent from it; "
                 "the agent must stage it again.").style("font-size: 13px; color: var(--text-secondary)")
    elif state == "UNKNOWN":
        ui.label("The one-time token was consumed but no transmission was recorded. Treat the outcome as "
                 "unknown and check the provider's Sent folder before resending.").style(danger)
    elif state == "IN_FLIGHT":
        ui.label("This transmission was started but nobody knows how it ended: MailForge stopped, or the "
                 "connection dropped, between handing the message to SMTP and getting an answer. Check the "
                 "mailbox's Sent folder at the provider before resending.").style(danger)
        reopen = "Open the draft"
    elif state == "FAILED":
        ui.label(f"It was not sent. {_error(row) or 'The mail server gave no reason'}.").style(danger)
        reopen = "Open the draft to try again"
    elif kind == "sent" and _error(row):
        ui.label(_error(row)).style(danger)
    if reopen and draft is not None and str(draft["state"]) in {"DRAFT", "PENDING", "BLOCKED"}:
        ui.button(reopen, icon="open_in_new", on_click=lambda: ui.navigate.to(f"/detail/{int(draft_id)}")).props(
            "outline no-caps color=primary data-testid=sent-open-draft")

    body = _body(kind, row)
    def _plain() -> None:
        ui.label(body or "(empty)").style("white-space: pre-wrap; overflow-wrap: anywhere")

    if kind == "copy":
        TV.message_body(store, row, render_text=_plain, links=[], risky=False,
                        on_links_revealed=lambda _n: None)
    else:
        with ui.column().classes("w-full bb-reader-card mf-text").props("data-testid=sent-text"):
            if kind == "staged" or not body.strip():
                _plain()  # judged before it goes out, so exactly as it is written
            else:
                safe_markdown(body, allow_links=False)
    _files_card(store, settings, kind, row)
    if kind != "staged":
        conversation.render(store, **{"copy" if kind == "copy" else "sent": int(row_id)})

    with ui.expansion("Details", icon="info").classes("w-full mf-inset"):
        with ui.column().classes("w-full q-pa-sm").style("gap: 4px"):
            _fact("How", _origin_label(kind, row).capitalize())
            if kind == "staged":
                _fact("Authorisation expires", _local(_value(row, "expires_at")) or "—")
            elif kind == "copy":
                _fact("Read from", f"{_value(row, 'folder')} on the mail server ({_value(row, 'mailbox')})")
                _fact("Message-ID", str(_value(row, "message_id") or "—"), mono=True)
            else:
                _fact("Recorded", _local(_value(row, "created_at")))
                _fact("Completed", _local(_value(row, "completed_at")) or "—")
                _fact("Message-ID", str(_value(row, "smtp_message_id") or "—"), mono=True)
                note = _append_note(row)
                if note is not None:
                    ui.label(note[0]).style(f"font-size: 12.5px; color: {note[1]}")
