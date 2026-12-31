"""Conventional received-mail inbox with split-pane and full-window reading."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

from nicegui import ui

from ...security.inbound_screening import ai_may_read
from ...triage.tags import tag_key
from .. import links as links_ui
from .. import markdown as markdown_ui
from .. import conversation, file_viewer, freshness, presend, print_mail, theme
from ..confirm import ask_first
from ...db.triage_store import DRAFT_READY_STATES, MoveInProgress
from . import assistant
from . import contacts as contacts_page
from . import detail as detail_page
from ...signatures import append_signature, signature_for

log = logging.getLogger(__name__)

#: The editor opens under the mail, often below the visible part: without this, pressing
#: Reply looks as if nothing happened.
_GO_TO_EDITOR = (
    "(function(){var e=document.querySelector('[data-testid=reader-editor]');if(!e)return;"
    "e.scrollIntoView({block:'start'});var t=e.querySelector('textarea:not([readonly])');"
    "if(t){t.focus();t.setSelectionRange(0,0);}})();"
)

_VIEW_LABELS: dict[str, str] = {
    "starred": "Starred",
    "now": "Today",
    "new": "New",
    "later": "Later",
    "done": "Done",
    "found": "Found in Trash",
    "all": "All messages",
    "today": "Received today",
    "unread": "Unread",
    "urgent": "Urgent",
    "needs-reply": "Needs reply",
    "needs-action": "Needs action",
    "drafted": "AI drafted",
    "quarantined": "Quarantined",
    "review": "Questionable",
    "agents": "Changed by agents",
    "spam": "Filtered spam",
    "archived": "Saved",
    "trash": "Trash",
}

#: Views that already cover a live tag one-for-one — listing both would put two
#: entries that do the same thing in the picker.
_VIEW_COVERED_TAGS = frozenset({"quarantined", "spam"})

#: The Filtered-spam view (never ``?tag=spam``).
SPAM_VIEW_URL = "/mail?" + urlencode({"filter": "spam"})
#: The Saved box: archived mail, kept out of the inbox and never auto-deleted.
SAVED_VIEW_URL = "/mail?" + urlencode({"filter": "archived"})
SAVED_NOTICE = "Saved: it is out of your inbox and kept under Saved."


_TAG_LABELS = {
    "quarantined": "Quarantined",
    "spam": "Spam",
    "screening:POTENTIAL_SPAM": "Potential spam",
    "screening:POTENTIAL_ISSUE": "Potential issue",
    "screening:CONTENT": "Content confirmed",
}


#: Display labels for categories set by deterministic sender rules
#: (``category:GITHUB`` -> "GitHub"); refreshed from settings on each render.
_RULE_CATEGORY_LABELS: dict[str, str] = {"category:GITHUB": "GitHub"}


def register_rule_categories(settings: object) -> None:
    """Pick up the configured category rules' labels for the tag picker."""
    rules = getattr(settings, "category_rules", None)
    if rules is None:
        return
    labels: dict[str, str] = {}
    for rule in rules:
        category = str(getattr(rule, "category", "") or "").upper()
        label = str(getattr(rule, "label", "") or "").strip()
        if category and label:
            labels[f"category:{category}"] = label
    _RULE_CATEGORY_LABELS.clear()
    _RULE_CATEGORY_LABELS.update(labels)


def rule_category_label(tag: str) -> str:
    """Label when ``tag`` is a sender-rule category, else ''."""
    return _RULE_CATEGORY_LABELS.get(str(tag or ""), "")


def _tag_label(tag: str) -> str:
    if tag in _TAG_LABELS:
        return _TAG_LABELS[tag]
    if tag in _RULE_CATEGORY_LABELS:
        return _RULE_CATEGORY_LABELS[tag]
    _kind, _separator, value = str(tag).partition(":")
    return value.replace("_", " ").strip().title() or str(tag)


def filter_options(tag_counts: dict[str, int] | None = None) -> dict[str, str]:
    """Mailbox views plus every live tag which has at least one message."""
    options = {f"view:{key}": label for key, label in _VIEW_LABELS.items()}
    live_tags = [
        (tag, int(count))
        for tag, count in (tag_counts or {}).items()
        if int(count) > 0 and tag not in _VIEW_COVERED_TAGS
    ]
    for tag, count in sorted(live_tags, key=lambda item: _tag_label(item[0]).lower()):
        options[f"tag:{tag}"] = f"{_tag_label(tag)} ({count})"
    return options


def resolve_view(
    filter: str, tag: str, tag_counts: dict[str, int] | None
) -> tuple[str, str, str]:
    """Normalise ``?filter=`` / ``?tag=`` into something the picker can show.

    Returns ``(filter, tag, select_value)`` where ``select_value`` is always a
    key of :func:`filter_options` for the same ``tag_counts`` — NiceGUI's
    ``ui.select`` raises ``ValueError`` (a 500 page) for any value outside its
    options. Tags a view already covers (``spam``, ``quarantined``) become that
    view; unknown, stale or zero-count tags and unknown views fall back.
    """
    counts = tag_counts or {}
    filter = "archived" if filter == "saved" else filter
    filter = filter if filter in _VIEW_LABELS else "all"
    tag = str(tag or "")
    if tag in _VIEW_COVERED_TAGS:
        filter, tag = tag, ""
    elif tag not in counts or int(counts.get(tag) or 0) <= 0:
        tag = ""
    value = f"tag:{tag}" if tag else f"view:{filter}"
    if value not in filter_options(counts):
        filter, tag, value = "all", "", "view:all"
    return filter, tag, value


def _short_time(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local = dt.astimezone()
        today = datetime.now().astimezone().date()
        # Compare local DATES, not "within 24 h": 21:00 yesterday must not
        # read as a bare "21:00" next to this morning's mail.
        if local.date() == today:
            return local.strftime("%H:%M")
        if (today - local.date()).days < 7:
            return local.strftime("%a %H:%M")
        if local.year == today.year:
            return f"{local.day} {local.strftime('%b')}"
        return local.strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        return str(iso)[:16].replace("T", " ")


def _snippet(text: str | None, n: int = 120) -> str:
    s = " ".join(str(text or "").split())
    return s[:n] + ("…" if len(s) > n else "")


def _value(row: Any, name: str, default: Any = None) -> Any:
    try:
        return row[name]
    except (KeyError, IndexError, TypeError):
        return getattr(row, name, default)


def _shift_held(event: Any) -> bool:
    """True when the shift key was down for a browser event.

    NiceGUI delivers a single filtered DOM argument as a dict, but hands back a
    list when more than one argument survives the filter — accept either rather
    than depending on that detail.
    """
    args = getattr(event, "args", None)
    if isinstance(args, list):
        args = args[0] if args else None
    if isinstance(args, dict):
        return bool(args.get("shiftKey"))
    return False


class RangeSelection:
    """Which messages are ticked, including shift-click range extension.

    Pure state, deliberately free of any widget: the page owns the checkboxes
    and pushes back only the ids :meth:`toggle` reports as changed. The anchor
    follows plain clicks only, so a run of shift-clicks all extend from the same
    origin (the behaviour every mail client has trained people to expect).
    """

    def __init__(self, visible_ids: list[int]) -> None:
        self.visible_ids = [int(i) for i in visible_ids]
        self.selected: set[int] = set()
        self.anchor: int | None = None
        self._pending: tuple[int, bool] | None = None

    def note_intent(self, message_id: int, shift: bool) -> None:
        """Record the modifier state seen on a checkbox mousedown."""
        self._pending = (int(message_id), bool(shift))

    def toggle(self, message_id: int, checked: bool) -> list[int]:
        """Apply one checkbox change; return the *other* ids that changed."""
        message_id = int(message_id)
        intent, self._pending = self._pending, None
        # Honour an intent only for the row it was recorded on: a keyboard
        # toggle emits no mousedown and must not inherit an earlier row's shift.
        extend = bool(
            intent
            and intent[0] == message_id
            and intent[1]
            and self.anchor is not None
            and self.anchor in self.visible_ids
            and message_id in self.visible_ids
        )
        if not extend:
            self._set(message_id, checked)
            self.anchor = message_id
            return []
        start, end = sorted(
            (self.visible_ids.index(self.anchor), self.visible_ids.index(message_id))  # type: ignore[arg-type]
        )
        span = self.visible_ids[start : end + 1]
        for mid in span:
            self._set(mid, checked)
        return [mid for mid in span if mid != message_id]

    def set_all(self, checked: bool) -> None:
        self.anchor = None
        self._pending = None
        self.selected = set(self.visible_ids) if checked else set()

    def _set(self, message_id: int, checked: bool) -> None:
        if checked:
            self.selected.add(message_id)
        else:
            self.selected.discard(message_id)

    @property
    def ids(self) -> list[int]:
        """Selected ids still on screen, in ascending order."""
        self.selected.intersection_update(self.visible_ids)
        return sorted(self.selected)

    @property
    def all_selected(self) -> bool:
        return bool(self.visible_ids) and len(self.ids) == len(self.visible_ids)


def _notify_then_navigate(notice: str, url: str, *, kind: str = "positive") -> None:
    """Show a result message, then reload the list a moment later.

    ``ui.navigate`` tears the page down, taking any toast with it — so a notify
    immediately followed by a navigate is a message nobody ever reads. Deleting
    now explains a retention policy the user has to know about, so the reload
    waits for the toast to land.
    """
    ui.notify(notice, type=kind, timeout=7000)
    ui.timer(2.6, lambda: ui.navigate.to(url), once=True)


def _purged_soon(store: object, message_ids: list[int]) -> int:
    """How many of these are erased for good minutes after a delete (spam and flagged mail)."""
    try:
        return int(store.immediate_purge_count(message_ids))  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - a note must never break the delete
        log.exception("could not count mail without a holding period")
        return 0


def _soon_note(soon: int) -> str:
    return (
        f" {soon} of them flagged or spam: erased for good after about 15 minutes, not held."
        if soon else ""
    )


def _delete_notice(settings: object, changed: int, soon: int = 0) -> str:
    """What a delete actually did, in the user's terms.

    Deleting is a two-stage policy (see :mod:`mail.retention`): the message goes
    to the local holding box now and is destroyed — here and at the provider —
    once its retention period is up. Saying only "moved to Trash" would understate
    it; saying "deleted" would overstate it.
    """
    from ...mail.retention import delete_mode, retention_days

    days = retention_days(settings)
    tail = {
        "trash": "moved to your provider's Trash folder",
        "expunge": "removed from the mail server too",
        "off": "left untouched on the mail server (provider deletion is off)",
    }[delete_mode(settings)]
    if soon >= changed > 0:
        return (
            f"Deleted {changed} message(s). Flagged and spam mail is not held: after about 15 "
            f"minutes it is erased here and {tail}. Restore it from Trash before then."
        )
    return (
        f"Deleted {changed} message(s). They are held for {days} days — restore them from "
        f"Trash before then — after which they are erased here and {tail}."
        + _soon_note(soon)
    )


def _account_options(settings: object) -> list[str]:
    return [a.name for a in (getattr(settings, "imap_accounts", []) or [])]


def account_select_options(
    configured: list[str], account: str, db_accounts: list[str] | None = None
) -> tuple[dict[str, str], str]:
    """Options and a safe value for the account picker.

    A mailbox removed with ``account-remove`` keeps its database row (and its
    history), and the dashboard still links to it — so a known-but-removed name
    stays browsable, labelled as removed. Anything else falls back to "All".
    """
    options = {"": "All accounts", **{name: name for name in configured}}
    account = str(account or "")
    if account and account not in options:
        if account in (db_accounts or []):
            options[account] = f"{account} (removed)"
        else:
            account = ""
    return options, account


def with_new_counts(store: object, options: dict[str, str]) -> dict[str, str]:
    """The mailbox switcher's labels with the number of New mail in each ("Work (3 new)"):
    the glance the old Dashboard gave, in the Inbox header. A failing count leaves the
    plain label."""
    out: dict[str, str] = {}
    for key, label in options.items():
        try:
            n = int((store.state_counts(key or None) or {}).get("new", 0) or 0)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - a count must never break the switcher
            n = 0
        out[key] = f"{label} ({n} new)" if n else label
    return out


def reply_compose_url(
    to_addr: str,
    subject: str,
    *,
    template_id: int | None = None,
    account: str = "",
    reply_to: int | None = None,
    cc: str = "",
) -> str:
    """Compose link for a reply. ``account`` = the mailbox the mail arrived on
    (so the reply goes out from it, not from the first configured mailbox);
    ``reply_to`` = local message id (threading headers + quoted text)."""
    values: dict[str, Any] = {"to": to_addr or "", "subject": subject or ""}
    if cc:
        values["cc"] = cc
    if template_id is not None:
        values["template_id"] = int(template_id)
    if account:
        values["account"] = account
    if reply_to is not None:
        values["reply_to"] = int(reply_to)
    return "/compose?" + urlencode(values)


def _message_url(message_id: int, **filters: str) -> str:
    params = {k: v for k, v in filters.items() if v}
    params["message_id"] = int(message_id)
    return "/mail?" + urlencode(params)


def _render_row(
    row: Any,
    selected_id: int | None,
    filters: dict[str, str],
    site_labels: dict[str, str] | None = None,
    on_selection_changed: Callable[[int, bool], None] | None = None,
    on_click_intent: Callable[[int, bool], None] | None = None,
    elements: dict[int, Any] | None = None,
) -> Any | None:
    message_id = int(_value(row, "id"))
    unseen = not bool(_value(row, "seen", 0))
    quarantined = bool(_value(row, "quarantined", 0))
    screening_status = str(_value(row, "screening_status", "UNSCREENED") or "UNSCREENED")
    classes = "bb-row w-full"
    if selected_id == message_id:
        classes += " bb-row--selected"
    with (
        ui.element("div")
        .classes(classes)
        .on("click", lambda: ui.navigate.to(_message_url(message_id, **filters)))
    ) as row_el:
        if elements is not None:
            elements[message_id] = row_el
        with ui.row().classes("w-full items-start no-wrap").style("gap: 9px"):
            checkbox = None
            if on_selection_changed is not None:
                checkbox = (
                    ui.checkbox(
                        value=False,
                        on_change=lambda e, mid=message_id: on_selection_changed(
                            mid, bool(e.value)
                        ),
                    )
                    .props("dense")
                    .style("margin: -5px -3px 0 -5px; flex-shrink: 0")
                )
                checkbox.on("click", js_handler="event => event.stopPropagation()")
                if on_click_intent is not None:
                    # mousedown strictly precedes both the click and the value
                    # change, so the modifier state always reaches the server
                    # before the selection handler that consumes it.
                    checkbox.on(
                        "mousedown",
                        lambda e, mid=message_id: on_click_intent(
                            mid, _shift_held(e)
                        ),
                        ["shiftKey"],
                    )
                checkbox.tooltip("Select message — shift-click to select a range")
            ui.icon("circle", size="8px").style(
                "color: var(--text-link); margin-top: 7px"
                if unseen
                else "color: transparent; margin-top: 7px"
            )
            with ui.column().classes("col").style("gap: 2px; min-width: 0"):
                with ui.row().classes("w-full items-center no-wrap").style("gap: 6px"):
                    theme.copyable_address(
                        _value(row, "from_addr"),
                        str(
                            _value(row, "from_name")
                            or _value(row, "from_addr")
                            or "(unknown sender)"
                        ),
                        classes="bb-clip-1",
                        style="font-weight: 800" if unseen else "font-weight: 600",
                    )
                    ui.space()
                    ui.label(_short_time(_value(row, "received_at"))).style(
                        "font-size: 10.5px; color: var(--text-tertiary); flex-shrink: 0"
                    )
                theme.subject_label(
                    _value(row, "subject"),
                    style=("font-weight: 650; " if unseen else "")
                    + "font-size: 13px; color: var(--text-secondary)",
                )
                if not quarantined:
                    ui.label(_snippet(_value(row, "sanitized_text"), 96)).classes(
                        "bb-clip-1"
                    ).style("font-size: 11.5px; color: var(--text-tertiary)")
                with ui.row().classes("items-center").style("gap: 4px"):
                    if quarantined:
                        theme.quarantine_badge()
                    theme.screening_badge(screening_status)
                    site = str(_value(row, "site_id", ""))
                    if site:
                        labels = site_labels or {}
                        theme.badge(labels.get(site, site), "accent")
                    category = str(_value(row, "category", "") or "")
                    if category:
                        theme.badge(category)
                    if _value(row, "has_attachments", 0):
                        ui.icon("attach_file", size="14px").style("color: var(--text-tertiary)")
                    if _value(row, "draft_id"):
                        theme.badge(
                            str(_value(row, "draft_state", "DRAFT") or "DRAFT"),
                            "success" if _value(row, "draft_state") == "SENT" else "warning",
                        )
    return checkbox


def _size_label(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return "?"


def _attachments_card(
    store: object, message_id: int, has_flag: bool, *, preview: bool = False
) -> None:
    """Attachment list with explicit human-triggered downloads.

    Files were saved at ingest (size-capped, sanitized names); bytes never
    reach any LLM. The download button is only rendered inside an
    authenticated page; ``ui.download.file`` then serves the bytes from a
    one-shot, unguessable (UUID) static route behind the Host-header guard.

    ``preview`` (never for held or quarantined mail) lets a name open the
    sandboxed preview panel; the file is read only when it is clicked.
    """
    try:
        rows = list(store.list_attachments(int(message_id)))  # type: ignore[attr-defined]
    except Exception as e:  # noqa: BLE001
        log.debug("list_attachments failed: %s", e)
        rows = []
    if not rows and not has_flag:
        return
    with ui.card().classes("w-full bb-card").style("padding: 12px; gap: 6px"):
        with ui.row().classes("items-center").style("gap: 7px"):
            ui.icon("attach_file", size="18px").style("color: var(--text-secondary)")
            ui.label(f"Attachments ({len(rows)})").style("font-weight: 700")
        if not rows:
            ui.label(
                "This message reported attachments, but it was received before "
                "attachment storage existed — files were not downloaded."
            ).style("font-size: 12px; color: var(--text-tertiary)")
            return
        for att in rows:
            path = _value(att, "stored_path")
            skipped = _value(att, "skipped_reason")
            with ui.row().classes("w-full items-center no-wrap").style("gap: 8px"):
                ui.icon(
                    "image"
                    if str(_value(att, "content_type", "") or "").startswith("image/")
                    else "description",
                    size="17px",
                ).style("color: var(--text-link)")
                label = ui.label(str(_value(att, "filename", "attachment"))).classes(
                    "bb-clip-1"
                ).style("font-weight: 600; font-size: 13px")
                if preview and path and not skipped:
                    label.mark("file-open").classes("mf-file__name")
                    label._props["role"] = "button"
                    label._props["tabindex"] = "0"

                    def _open(
                        _e: Any = None, p: str = str(path),
                        n: str = str(_value(att, "filename")),
                        size: int = int(_value(att, "size_bytes", 0) or 0),
                    ) -> None:
                        file_viewer.open_panel(n, size, lambda: _stored_bytes(p))

                    label.on("click", _open)
                    label.on("keydown.enter", _open)
                ui.label(
                    f"{_size_label(int(_value(att, 'size_bytes', 0) or 0))}"
                    + (f" · {_value(att, 'content_type')}" if _value(att, "content_type") else "")
                ).style("font-size: 11.5px; color: var(--text-tertiary); flex-shrink: 0")
                ui.space()
                if skipped or not path:
                    theme.badge(str(skipped or "not stored"), "warning")
                else:

                    def _download(
                        p: str = str(path), n: str = str(_value(att, "filename"))
                    ) -> None:
                        import os

                        if not os.path.isfile(p):
                            ui.notify("File is missing on disk.", type="negative")
                            return
                        ui.download.file(p, filename=n)

                    ui.button(icon="download", on_click=_download).props(
                        "flat round dense"
                    ).tooltip("Download")
        ui.label(
            "Attachments are stored locally and are never read by any AI. "
            "Open them only if you trust the sender."
        ).style("font-size: 11px; color: var(--text-tertiary)")


def _stored_bytes(path: str) -> bytes | None:
    """A stored attachment (size-capped at ingest) for the preview and its Download."""
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError:
        return None


def _open_marks_seen(store: Any, message_id: int) -> None:
    """Opening a message marks it read (New moves to Later), except right after Undo restored it."""
    from ..agent_history import just_restored

    if not just_restored(message_id):
        store.mark_message_seen(message_id)  # type: ignore[attr-defined]


def _who_line(msg: Any, sender: str) -> None:
    """Who wrote it, with the real address always in view, when, and to whom."""
    addr = _value(msg, "from_addr")
    with ui.row().classes("items-center mf-who"):
        theme.copyable_address(addr, sender, style="font-weight: 650; color: var(--text-primary)")
        if addr and str(addr) != sender:
            theme.copyable_address(addr, f"<{addr}>", style="color: var(--text-secondary)")
        ui.label(_short_time(_value(msg, "received_at"))).classes("mf-who__time")
    for prefix, name in (("To:", "to_addrs"), ("Cc:", "cc_addrs")):
        raw = str(_value(msg, name, "") or "")
        if raw:
            theme.copyable_addresses(raw, prefix=prefix, style="overflow-wrap: anywhere").classes("mf-who")


def _message_reader(
    store: object,
    settings: object,
    message_id: int,
    bridge: object | None,
    *,
    full_page: bool = False,
    filters: dict[str, str] | None = None,
    neighbors: tuple[int | None, int | None] = (None, None),
    on_dismiss: Callable[[list[int], str], None] | None = None,
    nav_buttons: dict[str, Any] | None = None,
    on_quick: Callable[[list[int], Any], None] | None = None,
    open_draft: bool = False,
    on_changed: Callable[[list[int]], None] | None = None,
    hooks: dict[str, Callable[[], None]] | None = None,
    on_open: Callable[[int], None] | None = None,
    mark_seen: bool = True,
) -> Any:
    """The reading pane. ``filters`` is the list view the user came from, so
    archive/trash/mark-unread return there instead of to the unfiltered
    inbox; ``neighbors`` = (previous id, next id) in that list for ⬆/⬇.

    ``on_dismiss(ids, notice)`` is supplied by the list page: a message that
    leaves the current view (saved, deleted, marked spam) is removed from the
    list and the pane at once, with no page reload. Without it (the stand-alone
    ``/mail/<id>`` page) the page returns to the list as before.

    ``on_changed(ids)`` tells the list page that the reader changed the mail in
    place (its needs label or a tag), so its row, its membership of the view and
    the counts follow. ``hooks`` receives the reader's own refresh functions,
    which the list page calls when the mail changed under it.

    ``on_open(id)`` opens another mail in place (the list page); ``mark_seen`` False
    leaves the mail New for now (the list page opened it by itself, after Done on the
    one before). Returns the AI drawer, which lives outside the pane."""

    def _gone(notice: str) -> None:
        if on_dismiss is not None:
            on_dismiss([int(message_id)], notice)
        else:
            _notify_then_navigate(notice, back_url)
    filters = {k: v for k, v in (filters or {}).items() if v}
    back_url = "/mail?" + urlencode(filters) if filters else "/mail"
    try:
        msg = store.get_message(int(message_id))  # type: ignore[attr-defined]
    except Exception as e:  # noqa: BLE001
        log.warning("get_message failed: %s", e)
        msg = None
    if msg is None:
        with ui.column().classes("w-full items-center q-pa-xl"):
            ui.icon("search_off", size="42px").style("color: var(--text-tertiary)")
            ui.label("Message not found.").style("color: var(--text-secondary)")
        return None

    if mark_seen:
        try:
            _open_marks_seen(store, int(message_id))
        except Exception:
            pass

    sender = _value(msg, "from_name") or _value(msg, "from_addr") or "(unknown sender)"
    subject = theme.clean_subject(_value(msg, "subject"))
    quarantined = bool(_value(msg, "quarantined", 0))
    archived = bool(_value(msg, "archived", 0))
    trashed = bool(_value(msg, "trashed", 0))
    screening_status = str(_value(msg, "screening_status", "UNSCREENED") or "UNSCREENED").upper()
    screening_withheld = not ai_may_read(screening_status)
    reply_to = str(_value(msg, "from_addr") or "")
    reply_subject = subject if subject.lower().startswith("re:") else f"Re: {subject}"
    try:
        working = store.latest_draft_for_message(int(message_id))  # type: ignore[attr-defined]
    except Exception:
        working = None

    def _current_body() -> str:
        return str(_value(working, "body", "") or "")

    self_url = (
        f"/mail/{int(message_id)}" if full_page else _message_url(int(message_id), **filters)
    )

    def _apply_body(_body: str, draft_id: int) -> None:
        ui.navigate.to(self_url)

    ai_drawer = assistant.render_drawer(
        store,
        settings,
        bridge,
        message=msg,
        draft_id=int(_value(working, "id")) if working is not None else None,
        current_body=_current_body,
        apply_body=_apply_body,
        current_rev=lambda: int(_value(working, "edit_rev", 0) or 0),
    )

    def _quick_reader(action: str, role: str = "", day: str = "") -> None:
        """A one-tap action from the reader, with Undo in the list view."""
        from ...triage import actions as A

        try:
            res = (A.remind(store, [int(message_id)], day) if action == "remind"
                   else A.apply(store, action, [int(message_id)], role=role))
        except Exception as e:  # noqa: BLE001
            label = A.ACTIONS[action][0].lower() if action in A.ACTIONS else "set the reminder"
            ui.notify(f"Could not {label}: {e}", type="negative")
            return
        if action == "delete":
            res.message += _soon_note(_purged_soon(store, [int(message_id)]))
        if on_quick is not None:
            on_quick([int(message_id)], res)
        else:
            _notify_then_navigate(res.message, back_url)

    def _mark_unread() -> None:
        if on_quick is not None:
            _quick_reader("new")
            return
        try:
            store.mark_message_unseen(message_id)  # type: ignore[attr-defined]
            _notify_then_navigate("Marked unread.", back_url)
        except Exception as e:  # noqa: BLE001
            ui.notify(f"Could not mark unread: {e}", type="negative")

    def _archive() -> None:
        if on_quick is not None:
            _quick_reader("archive")
            return
        try:
            store.set_message_archived(message_id, True)  # type: ignore[attr-defined]
            _gone(SAVED_NOTICE)
        except Exception as e:  # noqa: BLE001
            ui.notify(f"Could not save: {e}", type="negative")

    def _trash() -> None:
        if on_quick is not None:
            _quick_reader("delete")
            return
        try:
            store.set_message_trashed(message_id, True)  # type: ignore[attr-defined]
            _gone(_delete_notice(settings, 1, _purged_soon(store, [int(message_id)])))
        except Exception as e:  # noqa: BLE001
            ui.notify(f"Could not move message to Trash: {e}", type="negative")

    def _restore() -> None:
        try:
            # The stored state, not the state at render: the mail may have been
            # deleted or saved since (from this reader in a search, or elsewhere).
            now = store.get_message(int(message_id))  # type: ignore[attr-defined]
            if bool(_value(now, "trashed", 0)):
                store.set_message_trashed(message_id, False)  # type: ignore[attr-defined]
            if bool(_value(now, "archived", 0)):
                store.set_message_archived(message_id, False)  # type: ignore[attr-defined]
            _notify_then_navigate("Message restored to the inbox.", _message_url(message_id))
        except Exception as e:  # noqa: BLE001
            ui.notify(f"Could not restore message: {e}", type="negative")

    def _record_screening(label: str, learn_similar: bool, note: str = "") -> None:
        try:
            store.record_screening_feedback(  # type: ignore[attr-defined]
                message_id,
                label,
                actor="user",
                note=note,
                learn_similar=learn_similar,
            )
            try:
                from ...audit.log import AuditLog

                AuditLog(store).record(
                    actor="user",
                    event="approval",
                    subject_table="messages",
                    subject_id=message_id,
                    detail={
                        "action": "screening_feedback",
                        "label": label,
                        "learn_similar": bool(learn_similar),
                    },
                )
            except Exception:  # noqa: BLE001
                log.exception("audit append failed for screening feedback")
            in_quarantine_view = "quarantined" in (filters.get("filter"), filters.get("tag"))
            if label == "SPAM" and in_quarantine_view:
                # The Quarantined view lists by quarantine, not spam status:
                # the message stays there, so show its new status instead.
                _notify_then_navigate("Marked as spam.", _message_url(message_id, **filters))
            elif label == "SPAM":
                # Like Delete: the message leaves the view and the person stays
                # where they were (it is listed under Filtered spam).
                _gone(
                    "Marked as spam: it is out of your inbox (see Spam and held). Similar "
                    "sender/subject patterns will be filtered locally; nothing was deleted "
                    "on the mail server."
                )
            elif label == "CONTENT" and not learn_similar:
                _notify_then_navigate(
                    "Cleared, this message only. Reply and AI drafts are available for it; "
                    "nothing was learned, so similar mail is screened as before.",
                    _message_url(message_id, **filters),
                )
            elif label == "CONTENT":
                _notify_then_navigate(
                    "Marked content-related. Similar messages may proceed to normal triage; "
                    "account/security claims still require direct-site verification.",
                    _message_url(message_id),
                )
            else:
                _notify_then_navigate(
                    "Added to the questionable review queue.",
                    _message_url(message_id, tag=f"screening:{label}"),
                )
        except Exception as e:  # noqa: BLE001
            ui.notify(f"Could not save screening feedback: {e}", type="negative")

    def _ask_learn(label: str, learn_similar: bool = True) -> None:
        """Ask before teaching a rule here: it affects later mail and has no Undo."""
        if label == "SPAM":
            ask_first(
                "Mark as spam and learn?",
                "Later mail from this sender, or with a subject like this, is filtered too, and "
                "an open reply draft for this mail is thrown away.",
                "Spam & learn", lambda: _record_screening("SPAM", learn_similar),
            )
        else:
            ask_first(
                "Mark as wanted and learn?",
                "Later mail like this from the sender is no longer held back, and the AI and "
                "agents you allow can read it.",
                "Mark & learn", lambda: _record_screening(label, learn_similar),
            )

    with (
        ui.dialog() as review_dialog,
        ui.card().classes("bb-card").style("width: min(560px, 94vw); padding: 18px"),
    ):
        ui.label("Flag for review").style("font-size: 17px; font-weight: 800")
        ui.label(
            "Potential spam is unsolicited or off-topic. Potential issue is a login, "
            "account, payment, renewal, or legal claim that you will verify by opening "
            "the known site directly. Neither choice teaches an automatic spam rule yet."
        ).style("font-size: 12.5px; color: var(--text-secondary)")
        review_note = (
            ui.textarea(
                "Optional note for future alignment",
                placeholder="Why this is questionable…",
            )
            .props("outlined autogrow")
            .classes("w-full")
        )
        with ui.row().classes("w-full justify-end bb-toolbar"):
            ui.button("Cancel", on_click=review_dialog.close).props("flat no-caps")
            ui.button(
                "Potential spam",
                icon="report",
                on_click=lambda: _record_screening(
                    "POTENTIAL_SPAM", False, str(review_note.value or "")
                ),
            ).props("outline no-caps color=warning")
            ui.button(
                "Potential issue",
                icon="gpp_maybe",
                on_click=lambda: _record_screening(
                    "POTENTIAL_ISSUE", False, str(review_note.value or "")
                ),
            ).props("outline no-caps color=negative")

    with ui.row().classes("w-full items-start bb-reader-head").style("gap: 6px"):
        if full_page:
            ui.button(icon="arrow_back", on_click=lambda: ui.navigate.to(back_url)).props(
                'flat round dense aria-label="Back to the list"'
            ).tooltip("Back to the list")
        with ui.column().classes("col").style("gap: 2px; min-width: 0"):
            theme.subject_label(subject, full=True, style="font-size: 19px; font-weight: 700; line-height: 1.3")
            _who_line(msg, str(sender))
        prev_id, next_id = neighbors

        def _step(target: int | None) -> None:
            if target is None:
                return
            if on_open is not None:
                on_open(int(target))
            else:
                ui.navigate.to(_message_url(int(target), **filters))

        if prev_id is not None or next_id is not None:
            with ui.row().classes("mf-step no-wrap").style("gap: 2px"):
                prev_btn = ui.button(
                    icon="expand_less",
                    on_click=lambda: _step(prev_id),
                ).props('flat round dense aria-label="Previous message"').tooltip("Previous message (k)")
                next_btn = ui.button(
                    icon="expand_more",
                    on_click=lambda: _step(next_id),
                ).props('flat round dense aria-label="Next message"').tooltip("Next message (j)")
            if prev_id is None:
                prev_btn.props("disable")
            if next_id is None:
                next_btn.props("disable")
            if nav_buttons is not None:
                nav_buttons.update(prev=(prev_id, prev_btn), next=(next_id, next_btn))
        star = {"on": bool(_value(msg, "starred", 0))}

        def _star() -> None:
            star["on"] = not star["on"]
            store.set_starred(int(message_id), star["on"])  # type: ignore[attr-defined]
            _paint_star()
            if on_changed is not None:
                on_changed([int(message_id)])

        def _paint_star() -> None:
            star_btn.props(f'icon={"star" if star["on"] else "star_border"} aria-pressed={str(star["on"]).lower()}')
            star_btn.style("color: " + ("var(--text-link)" if star["on"] else "var(--text-tertiary)"))

        star_btn = ui.button(icon="star_border", on_click=_star).props(
            'flat round dense color=none aria-label="Star" data-testid=reader-star').tooltip(
            "Star it: find it again under Filter, Starred, and in your other mail programs")
        _paint_star()
        if not full_page:
            ui.button(
                icon="open_in_new",
                on_click=lambda: ui.navigate.to(f"/mail/{message_id}", new_tab=True),
            ).props('flat round dense aria-label="Open in a new window"').classes(
                "mf-wide-only").tooltip("Open in new window")

    # Filled at the end, when everything it leads to exists (the translation, the draft).
    actions_slot = ui.element("div").classes("contents")
    # the reply's save bar goes here: above the mail, so it is in view wherever the mail is read
    editor_bar_host = ui.element("div").classes("contents")

    from ..agent_history import render_history

    render_history(store, settings, int(message_id))

    if quarantined:
        with (
            ui.card().classes("w-full bb-card").style("padding: 12px; border-color: var(--danger-text)")
        ):
            with ui.row().classes("w-full items-center bb-notice").style("gap: 8px"):
                ui.icon("gpp_maybe", size="22px").style("color: var(--danger-text)")
                with ui.column().classes("col").style("gap: 1px"):
                    ui.label("Quarantined: it tries to give orders to an AI").style(
                        "font-weight: 800; color: var(--danger-text)"
                    )
                    ui.label(
                        str(_value(msg, "quarantine_reason", "") or "")
                        + ". No AI (local, hosted or an agent) can read this "
                        "message until you release it. Reading it here is safe."
                    ).style("font-size: 13px; color: var(--text-secondary)")

                def _release() -> None:
                    try:
                        store.set_message_quarantined(  # type: ignore[attr-defined]
                            message_id, False, None
                        )
                        try:
                            from ...audit.log import AuditLog

                            AuditLog(store).record(
                                actor="user",
                                event="approval",
                                subject_table="messages",
                                subject_id=message_id,
                                detail={"action": "quarantine_release"},
                            )
                        except Exception:  # noqa: BLE001
                            log.exception("audit append failed for release")
                        _notify_then_navigate(
                            "Released from quarantine.", _message_url(message_id)
                        )
                    except Exception as e:  # noqa: BLE001
                        ui.notify(f"Release failed: {e}", type="negative")

                ui.button("Release", icon="lock_open", on_click=lambda: ask_first(
                    "Release this message from quarantine?",
                    "Its text tried to give instructions to an AI. Once released, the AI you "
                    "chose and your agents can read it. Reading it yourself needs no release.",
                    "Release", _release,
                )).props(
                    "outline no-caps color=negative"
                )

    if screening_withheld:
        filed = screening_status == "FILED"
        severe = screening_status in {"POTENTIAL_ISSUE", "SPAM"}
        tone = "info" if filed else ("error" if severe else "warning")
        with (
            ui.card()
            .classes("w-full bb-card")
            .style(f"padding: 12px; border-color: {theme.tone_border(tone)}")
        ):
            with ui.row().classes("w-full items-center bb-notice").style("gap: 8px"):
                ui.icon(
                    "gpp_maybe" if screening_status == "POTENTIAL_ISSUE"
                    else ("folder_special" if filed else "report"),
                    size="22px",
                ).style(f"color: {theme.tone_text(tone)}")
                with ui.column().classes("col").style("gap: 2px"):
                    theme.screening_badge(screening_status)
                    ui.label(str(_value(msg, "screening_reason", "") or "")).style(
                        "font-size: 13px; color: var(--text-secondary)"
                    )
                    ui.label(
                        "Filed by a sender rule and kept out of the Inbox and away "
                        "from AI. Mark it content-related if an AI should read it."
                        if filed else
                        "No AI can read this message in its current state. Review the "
                        "sanitized copy below, then mark it content-related or spam."
                    ).style("font-size: 13px; color: var(--text-secondary)")
                if screening_status != "SPAM":
                    ui.button(
                        "Spam & learn",
                        icon="block",
                        on_click=lambda: _ask_learn("SPAM"),
                    ).props("outline no-caps color=negative")
                ui.button(
                    "Not spam, this one only"
                    if screening_status in {"SPAM", "POTENTIAL_SPAM"} else "Allow this one only",
                    icon="check_circle_outline",
                    on_click=lambda: _record_screening("CONTENT", False),
                ).props("outline no-caps color=positive").tooltip(
                    "Clear just this message so you can reply and use AI on it. Nothing is "
                    "learned: similar mail is still screened."
                )
                ui.button(
                    "Mark as content & learn",
                    icon="verified",
                    on_click=lambda: _ask_learn("CONTENT"),
                ).props("outline no-caps color=positive").tooltip(
                    "Clear this message and let similar mail from this sender through."
                )

    wants = str(_value(msg, "reply_to_addrs", "") or "")
    if wants and not (quarantined or screening_withheld):
        with ui.row().classes("items-center").style("gap: 6px").props("data-testid=reader-reply-to"):
            ui.label(f"Asks for answers at {wants}, not at the sender's address.").style(
                "font-size: 12px; color: var(--warning-text); overflow-wrap: anywhere")
            ui.button("Write there", icon="edit", on_click=lambda: ui.navigate.to(reply_compose_url(
                wants, reply_subject, account=store.account_username(_value(msg, "account_id")) or "",  # type: ignore[attr-defined]
                reply_to=message_id))).props("flat dense no-caps")

    from .. import triage_view as TV

    body_text = str(_value(msg, "sanitized_text", "") or "(no text content)")
    links = links_ui.load_links(store, message_id)

    def _text_view() -> None:
        # Plain text, never Markdown: a "|" line in a mail is not a table.
        links_ui.body_with_links(
            store,
            message_id,
            body_text,
            screening_status=_value(msg, "screening_status", ""),
            quarantined=_value(msg, "quarantined", 0),
            render_plain=lambda: markdown_ui.plain_text(body_text),
        )

    TV.message_body(
        store,
        msg,
        render_text=_text_view,
        links=links,
        risky=links_ui.is_risky(_value(msg, "screening_status", ""), _value(msg, "quarantined", 0)),
        on_links_revealed=lambda count: links_ui.audit_revealed(store, message_id, count),
    )

    run_translation = _translation_card(store, settings, bridge, msg)

    _attachments_card(
        store, message_id, bool(_value(msg, "has_attachments", 0)),
        preview=not (quarantined or screening_withheld),
    )

    conversation_box = ui.element("div").classes("contents")

    editable_draft = (
        working is not None
        and str(_value(working, "state", "") or "").upper() in detail_page.EDITABLE
    )
    editor_box = ui.column().classes("w-full").style("gap: 8px").props("data-testid=reader-editor")

    bar: dict[str, Any] = {}

    def _show_editor() -> None:
        editor_box.clear()
        editor_bar_host.clear()
        bar["editing"] = True
        if "reply_btn" in bar:  # the editor has its own Send: one Reply is enough
            bar["reply_btn"].set_visibility(False)
        with editor_box:
            saver = detail_page.render(
                store, settings, int(_value(working, "id")), bridge,
                embedded=True, back_url=self_url, bar_host=editor_bar_host,
            )
        if hooks is not None and saver is not None:
            hooks["leave"] = saver  # flushed before the editor is taken away

    if editable_draft:
        ui.timer(0.3, lambda: ui.run_javascript(
            "if (sessionStorage.getItem('mf-go-to-editor')) {"
            f"sessionStorage.removeItem('mf-go-to-editor'); {_GO_TO_EDITOR}}}"), once=True)
        agent = presend.agent_label(presend.draft_author(working))
        mine = (not agent) or bool(_value(working, "human_opened_at", None))
        if open_draft or mine:
            _show_editor()
        else:
            # An agent's draft stays the agent's until the owner opens it: reading
            # the mail alone does not stop the agent from improving the draft.
            with editor_box, ui.card().classes("w-full bb-card").style("padding: 11px"):
                with ui.row().classes("w-full items-center"):
                    ui.icon("edit_note", size="20px").style("color: var(--text-link)")
                    ui.label(f"Draft ready, written by {agent}.").style(
                        "color: var(--text-secondary)"
                    )
                    ui.space()
                    ui.button("Open draft", on_click=_show_editor).props(
                        "unelevated dense no-caps color=primary data-testid=reader-open-draft"
                    )
    elif working is not None and str(_value(working, "state", "") or "").upper() == "APPROVED":
        with ui.row().classes("w-full items-center").style("gap: 8px"):
            ui.icon("schedule_send", size="20px").style("color: var(--warning-text)")
            ui.label("Sending, or not confirmed yet: see Sent.").style(
                "color: var(--text-secondary)"
            ).props("data-testid=reader-approved")
    elif working is not None and str(_value(working, "state", "") or "").upper() == "SENT":
        with ui.row().classes("w-full items-center").style("gap: 8px"):
            ui.icon("check_circle", size="20px").style("color: var(--text-secondary)")
            ui.label("You replied to this mail.").style("color: var(--text-secondary)")

    def _leave_to(url: str) -> None:
        """Another page: what is in the editor is saved first, or the mail stays."""
        saver = hooks.get("leave") if hooks is not None else None
        if saver is not None and not saver.flush():
            ui.notify(f"The mail stays open. {saver.why_not()}", type="warning")
            return
        ui.navigate.to(url)

    with conversation_box:
        conversation.render(store, message=int(message_id), go=_leave_to)

    def _reply() -> None:
        if editable_draft:
            if not bar.get("editing"):  # drawing it again would lose what is being typed
                _show_editor()
            ui.run_javascript(_GO_TO_EDITOR)
            return
        try:
            did = start_reply_draft(store, settings, msg)
        except Exception as e:  # noqa: BLE001
            log.exception("could not start a reply")
            ui.notify(f"Could not start a reply: {e}", type="negative")
            return
        if did is None:
            ui.notify("This mail cannot be replied to from here.", type="warning")
            return
        ui.run_javascript("sessionStorage.setItem('mf-go-to-editor', '1')")
        ui.navigate.to(self_url)

    held = quarantined or screening_withheld
    if hooks is not None and not held:
        hooks["reply"] = _reply
    private = bool(int(_value(msg, "owner_private", 0) or 0))

    def _answer_buttons() -> None:
        """Reply, and the AI's help with it where the pane has room for both."""
        reply_btn = ui.button("Reply", icon="reply", on_click=_reply).props(
            "outline no-caps dense color=none data-act=reply data-testid=reader-reply"
        ).classes("mf-act").mark("reader-reply")
        reply_btn.tooltip("Write a reply; you check it before anything is sent (a)")
        bar["reply_btn"] = reply_btn
        reply_btn.set_visibility("editing" not in bar)
        if held:
            reply_btn.props("disable")
        if not (editable_draft or private):
            ai_btn = ui.button("AI draft", icon="auto_awesome", on_click=ai_drawer.show).props(
                "outline no-caps dense color=none data-act=ai-draft").classes("mf-act mf-roomy")
            if held:
                ai_btn.props("disable")
            ai_btn.tooltip("Unavailable until quarantine/screening review is cleared." if held
                           else "Ask the AI for a draft. Nothing is sent by itself")

    def _print() -> None:
        name = str(_value(msg, "from_name", "") or "")
        address = str(_value(msg, "from_addr", "") or "")
        print_mail.open_dialog(print_mail.document(
            subject, [("From", f"{name} <{address}>" if name else address),
                      ("To", str(_value(msg, "to_addrs", "") or "")), ("Cc", str(_value(msg, "cc_addrs", "") or "")),
                      ("Date", _short_time(_value(msg, "received_at")))],
            html=str(_value(msg, "raw_html", "") or ""), text=body_text,
            images=store.images_allowed(address.lower())))  # type: ignore[attr-defined]

    def _more_entries() -> None:
        """The rest of the reader's actions, for its More menu."""
        if not (editable_draft or private):
            TV.menu_entry("AI draft", "auto_awesome", ai_drawer.show, act="ai-draft",
                          disabled=held, classes="mf-tight")
        if not held:
            from .compose import everyone_on

            box = store.account_username(_value(msg, "account_id")) or ""  # type: ignore[attr-defined]
            all_of_them = everyone_on(msg, [box, *(a.username for a in getattr(settings, "imap_accounts", []) or [])])
            if len(all_of_them) > 1:
                TV.menu_entry("Reply all", "reply_all", lambda: _leave_to(reply_compose_url(
                    all_of_them[0], reply_subject, cc=", ".join(all_of_them[1:]),
                    account=box, reply_to=message_id)),
                    act="reply-all", testid="reader-reply-all")
            if "@" in str(_value(msg, "from_addr", "") or ""):
                started = any(d["message_id"] == int(message_id)
                              for d in store.list_open_drafts())  # type: ignore[attr-defined]
                TV.menu_entry(
                    "Reply to other people…", "group_add", lambda: _leave_to(reply_compose_url(
                        ", ".join(all_of_them[:1]), reply_subject, account=box,
                        reply_to=message_id)),
                    hint="Your reply under this mail stays in Drafts" if started else "",
                    testid="reader-reply-others")
            TV.menu_entry("Forward", "forward", lambda: _leave_to(
                f"/compose?forward={int(message_id)}"), act="forward", testid="reader-forward")
        TV.menu_entry(
            "Reply with template", "content_copy",
            lambda: _leave_to("/settings/drafting/templates?" + urlencode(
                {"to": reply_to, "subject": reply_subject, "message_id": message_id})),
            act="template", disabled=held)
        ui.separator()
        sender_addr = str(_value(msg, "from_addr", "") or "")
        if "@" in sender_addr and store.get_contact(sender_addr) is None:  # type: ignore[attr-defined]
            TV.menu_entry("Add to contacts", "person_add", lambda: contacts_page.edit_dialog(
                store, email=sender_addr, name=str(_value(msg, "from_name", "") or "")),
                testid="reader-add-contact")
        TV.menu_entry("Print", "print", _print, testid="reader-print")
        if run_translation is not None:
            # Always on offer: the automatic pass only picks up mail its quick
            # language check flags, and only recent mail.
            TV.menu_entry("Translate", "translate", run_translation, act="translate",
                          hint="Into English, under the mail")
        if screening_status not in {"POTENTIAL_SPAM", "POTENTIAL_ISSUE"}:
            TV.menu_entry("Flag for review", "flag", review_dialog.open, act="flag",
                          hint="Questionable: keep every AI away from it")

    with actions_slot:
        _reader_triage(
            store, msg, message_id,
            quick=_quick_reader, archive=_archive, trash=_trash, restore=_restore,
            mark_unread=_mark_unread, record_screening=_ask_learn,
            archived=archived, trashed=trashed, screening_status=screening_status,
            on_changed=on_changed, hooks=hooks,
            answer=_answer_buttons, more=_more_entries,
            lead=not editable_draft,  # with a reply open, Send is the filled button
        )
        if held:
            ui.label(
                "Reply is off while this mail is held. "
                "Use New mail to write to this address."
            ).classes("mf-legend").props("data-testid=reply-why")
        elif private and not editable_draft:
            ui.label("Private to you: no agent or model sees who wrote this.").props(
                "data-testid=reader-private").classes("mf-legend")
    return ai_drawer


def render(
    store: object,
    settings: object,
    bridge: object | None = None,
    *,
    message_id: int | None = None,
    account: str = "",
    q: str = "",
    filter: str = "all",
    tag: str = "",
    page: int = 0,
    sort: str = "",
    needs: str = "",
    ready: str = "",
) -> None:
    """The mail list: view tabs and tag chips, search, rows with one-tap
    actions, a selection bar, Undo, and the reading pane."""
    from ...triage import actions as A
    from ...triage import search as S
    from .. import triage_view as TV

    register_rule_categories(settings)
    accounts = _account_options(settings)
    try:
        db_accounts = [
            str(r["name"]) for r in store.list_accounts(kind="imap")  # type: ignore[attr-defined]
        ]
    except Exception:  # noqa: BLE001
        db_accounts = []
    if message_id is not None:
        # Opening a message moves it from New to Later (and sets \Seen). Done
        # BEFORE anything is counted or listed, so its row loses the New dot and
        # every count on this paint (tabs, mailbox switcher) agrees.
        try:
            _open_marks_seen(store, int(message_id))
        except Exception:  # noqa: BLE001
            pass
    account_options, account = account_select_options(accounts, account, db_accounts)
    try:
        page = max(0, int(page))
    except (TypeError, ValueError):
        page = 0
    try:
        tag_counts = store.message_tag_counts(  # type: ignore[attr-defined]
            account_name=account or None
        )
    except Exception:  # noqa: BLE001
        tag_counts = {}
    triage_tag = ""
    if str(tag or "").startswith(TV.TAG_PREFIX):
        key = tag_key(str(tag).removeprefix(TV.TAG_PREFIX))
        triage_tag = key or ""
        tag = TV.TAG_PREFIX + triage_tag if triage_tag else ""
        filter = filter if filter in _VIEW_LABELS else "all"
    else:
        filter, tag, _select_value = resolve_view(filter, tag, tag_counts)
    order = "newest" if sort == "newest" else "relevance"
    from ...triage import needs as N

    from ...triage import today as TD

    needs = needs if needs in N.NEEDS else ""
    ready = "1" if str(ready) in {"1", "true", "yes"} else ""
    if filter == "now" and (needs or ready or tag):
        filter = "new"  # a narrowed list is a plain list
    filters = {"account": account, "q": q, "filter": filter, "tag": tag,
               "sort": sort if q else "", "needs": needs, "ready": ready}
    if page:
        filters["page"] = str(page)
    picks = A.picks(getattr(getattr(settings, "tagging", None), "quick_picks", None))
    multi_account = len(db_accounts) > 1 and not account

    def _current_url(**changes: str) -> str:
        current = dict(filters)
        if any(k != "page" for k in changes):
            current.pop("page", None)  # a new view starts at its first page
        current.update(changes)
        if "q" in changes and not changes["q"]:
            current.pop("sort", None)
        path = "/mail"
        return path + ("?" + urlencode({k: v for k, v in current.items() if v})
                       if any(current.values()) else "")

    def _go(**changes: str) -> None:
        ui.navigate.to(_current_url(**changes))

    # ---- counts for the tabs (recomputed after every action and on every return)
    def _counts() -> dict[str, Any]:
        try:
            state_counts = store.state_counts(account or None)  # type: ignore[attr-defined]
            tag_totals = store.tag_totals(account or None)  # type: ignore[attr-defined]
            found_count = int(store.conn.execute(  # type: ignore[attr-defined]
                "SELECT COUNT(*) FROM messages WHERE found_in_trash=1 AND purged_at IS NULL"
            ).fetchone()[0])
        except Exception:  # noqa: BLE001
            state_counts, tag_totals, found_count = {}, {}, 0
        for key in ("archived", "spam", "trash"):
            state_counts.pop(key, None)
        try:
            due = TD.collect(store, account or None)
            state_counts["now"] = len(due.needs) + len(due.waiting)
        except Exception:  # noqa: BLE001
            log.exception("today view failed")
        try:
            legacy_counts = store.message_tag_counts(  # type: ignore[attr-defined]
                account_name=account or None
            )
        except Exception:  # noqa: BLE001
            legacy_counts = {}
        legacy_tags = {
            t: f"{_tag_label(t)} ({n})"
            for t, n in sorted(legacy_counts.items(), key=lambda kv: _tag_label(kv[0]).lower())
            if int(n) > 0 and t not in _VIEW_COVERED_TAGS
        }
        needs_state = filter if filter in {"new", "later", "done"} else "new"
        try:
            needs_counts = store.needs_counts(needs_state, account or None)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            needs_counts = {}
        return {"drafts": TV.draft_count(store, account), "state": state_counts, "tags": tag_totals, "found": found_count,
                "legacy": legacy_tags, "needs": needs_counts}

    # ---- what agents changed (only shown when there is something)
    from ...agents import store as _astore

    agent_changes: dict[int, Any] = {}
    agent_moved: list[int] = []

    def _load_agent_changes() -> int:
        """Refresh what agents changed (in place: the row painter and _fetch read
        these). Returns the count for the "Changed by agents" tab."""
        try:
            changes = _astore.changed_by_agents(store)
            moved = _astore.moved_out_of_new(store)
            count = store.count_received_in(moved, account or None) if moved else 0  # type: ignore[attr-defined]
        except Exception as e:  # noqa: BLE001 - agents are optional; the inbox must still open
            log.warning("agent change lookup failed: %s", e)
            changes, moved, count = {}, [], 0
        agent_changes.clear()
        agent_changes.update(changes)
        agent_moved[:] = moved
        return int(count)

    agent_count = _load_agent_changes()

    counts_refreshers: list[Callable[[], None]] = []

    # ---- one row of controls: compose, search, the views, Filter, mailbox
    def _mailbox_select(classes: str) -> Any:
        # The "(N new)" counts follow every action, like the tabs.
        return ui.select(
            with_new_counts(store, account_options),
            value=account,
            on_change=lambda e: _go(account=str(e.value or "")),
        ).props('dense outlined aria-label="Mailbox"').classes(classes)

    one_box = len([k for k in account_options if k]) < 2 and not account

    try:
        from ...triage import needs_ai

        cap_notes = needs_ai.cap_notices(store, settings)
    except Exception:  # noqa: BLE001 - a quiet note must never block the inbox
        cap_notes = []

    @ui.refreshable
    def _tabs_bar() -> None:
        c = _counts()
        TV.view_tabs(
            account=account,
            drafts=c["drafts"],
            needs_counts=c["needs"],
            current_needs=needs,
            current_ready=bool(ready),
            cap_notes=cap_notes,
            current=filter if not q else "",
            current_tag=tag,
            state_counts=c["state"],
            tag_totals=c["tags"],
            found=c["found"],
            # From Today a needs chip or a tag opens a plain list of New mail.
            url=lambda **ch: _current_url(**{
                "q": "", **({"filter": "new"} if filter == "now" else {}), **ch}),
            legacy_tags=c["legacy"],
            agents_changed=tab_state["agents"],
            mailboxes=None if one_box else lambda: _mailbox_select("w-full"),
        )

    tab_state = {"agents": agent_count}
    TV.sync_banner()
    with ui.element("div").classes("w-full mf-listchrome mf-topbar"):
        ui.button("New mail", icon="edit", on_click=lambda: ui.navigate.to("/compose")).props(
            'unelevated no-caps color=primary aria-label="New mail"'
        ).classes("mf-compose")
        with ui.element("div").classes("mf-topbar__views"):
            _tabs_bar()
        search = (
            ui.input(placeholder=TV.SEARCH_PLACEHOLDER, value=q)
            .props('dense outlined clearable aria-label="Search all mail"')
            .classes("mf-search")
        )
        search.on("keydown.enter", lambda: _go(q=str(search.value or "")))
        # The ✕ only empties the field client-side; apply it to the list too.
        search.on("clear", lambda: _go(q=""))
        with search.add_slot("prepend"):
            ui.button(icon="search", on_click=lambda: _go(q=str(search.value or ""))).props(
                'flat round dense size=sm color=none aria-label="Search"').tooltip("Search (Enter)")
        with search.add_slot("append"):
            with ui.button(icon="help_outline").props(
                    'flat round dense size=sm color=none aria-label="How to search" aria-haspopup="true"'):
                with ui.menu().classes("mf-panel").props('max-width="min(360px, 92vw)"'):
                    with ui.column().classes("mf-panel__body"):
                        ui.label("How to search").classes("mf-panel__title")
                        ui.label(TV.SEARCH_HELP).style("font-size: 13px")
        if not one_box:

            @ui.refreshable
            def _account_picker() -> None:
                _mailbox_select("mf-boxpick mf-wide-only")

            _account_picker()
            counts_refreshers.append(_account_picker.refresh)
    counts_refreshers.append(_tabs_bar.refresh)

    def _refresh_counts() -> None:
        """Every count on the page (tabs, needs chips, mailbox switcher) from the store."""
        tab_state["agents"] = _load_agent_changes()
        for refresh in counts_refreshers:
            try:
                refresh()
            except Exception:  # noqa: BLE001 - a count must never break an action
                log.exception("count refresh failed")

    # ---- the rows for this view
    page_size = 300
    search_result: Any = None
    snippets: dict[int, str] = {}

    def _fetch(id_in: list[int] | None = None) -> list[Any]:
        common: dict[str, Any] = {"account_name": account or None, "id_in": id_in}
        narrow: dict[str, Any] = {"needs": needs or None, "draft_ready_only": bool(ready)}
        if q:
            found = search_state["r"].ids if search_state["r"] is not None else []
            ids = found if id_in is None else [i for i in found if i in id_in]
            got = {int(_value(r, "id")): r for r in store.list_received(  # type: ignore[attr-defined]
                limit=page_size, everywhere=True, account_name=account or None, id_in=ids)}
            return [got[i] for i in ids if i in got]
        if filter == "now":
            t = TD.collect(store, account or None)
            now_state["t"] = t
            shown = [n.message_id for n in t.needs]
            shown += t.bulk if now_state["bulk_open"] else []
            shown += t.rest
            wanted = shown if id_in is None else [i for i in shown if i in set(id_in)]
            return [t.rows[i] for i in wanted]
        if filter == "found":
            return list(store.list_received(  # type: ignore[attr-defined]
                limit=page_size, offset=page * page_size, found_in_trash=True, **common))
        if filter == "agents":  # in every view: inbox, Saved, Spam and Trash alike
            return list(store.list_received(  # type: ignore[attr-defined]
                limit=page_size, offset=page * page_size, everywhere=True,
                **{**common, "id_in": agent_moved if id_in is None else [i for i in agent_moved if i in id_in]}))
        if triage_tag:
            return list(store.list_received(  # type: ignore[attr-defined]
                limit=page_size, offset=page * page_size, triage_tag=triage_tag,
                include_spam=True, any_place=filter not in {"archived", "trash"},
                archived_only=filter == "archived", trashed_only=filter == "trash",
                triage_state=filter if filter in {"new", "later", "done"} else None,
                **narrow, **common))
        if filter == "starred":  # wherever it is, but not in Trash
            return list(store.list_received(  # type: ignore[attr-defined]
                limit=page_size, offset=page * page_size, starred_only=True, any_place=True,
                include_spam=True, **narrow, **common))
        if filter in {"new", "later", "done"}:
            return list(store.list_received(  # type: ignore[attr-defined]
                limit=page_size, offset=page * page_size, triage_state=filter, **narrow, **common))
        return list(
            store.list_received(  # type: ignore[attr-defined]
                limit=page_size,
                offset=page * page_size,
                drafted_only=filter == "drafted",
                q=None,
                unseen_only=filter == "unread",
                today_only=filter == "today",
                urgent_only=filter == "urgent",
                needs_reply_only=filter == "needs-reply",
                needs_action_only=filter == "needs-action",
                quarantined_only=filter == "quarantined",
                questionable_only=filter == "review",
                spam_only=filter == "spam",
                include_spam=(filter in {"archived", "trash"} or bool(tag)),
                message_tag=tag or None,
                archived_only=filter == "archived",
                trashed_only=filter == "trash",
                **narrow,
                **common,
            )
        )

    search_state: dict[str, Any] = {"r": None}
    now_state: dict[str, Any] = {"t": TD.Today(), "bulk_open": False}

    def _load_rows() -> list[Any]:
        """This view's rows as stored now (search re-run, snippets refreshed)."""
        try:
            if q:
                found = S.search(store, q, tag=triage_tag, account=account, order=order,
                                 limit=page_size)
                search_state["r"] = found
                snippets.clear()
                snippets.update({i: S.snippet_html(t) for i, t in found.snippets.items()})
            return _fetch()
        except Exception as e:  # noqa: BLE001
            log.warning("mail list failed: %s", e)
            return []

    rows = _load_rows()
    search_result = search_state["r"]

    if q and search_result is not None:
        with ui.row().classes("w-full items-center").style("gap: 8px"):
            ui.label(
                f"{len(rows)}{'+' if search_result.truncated else ''} result(s) in all mail "
                f"({search_result.elapsed_ms:.0f} ms)"
            ).style("font-size: 12.5px; color: var(--text-secondary)")
            TV.tab_row("Order", [("relevance", "Best match"), ("newest", "Newest first")], order,
                       lambda o: _current_url(sort="" if o == "relevance" else "newest"))
            if not re.search(r"\w:\S", q):  # tag: and from: are words of the inbox search only
                boxes = {"q": q, **({"account": account} if account else {})}
                from . import outbox as sent_page

                for where, path, found in (
                        ("Sent", "/sent", len(sent_page.collect_rows(store, account=account, q=q))),
                        ("Drafts", "/drafts", store.open_draft_counts(account, q)["all"])):  # type: ignore[attr-defined]
                    if found:
                        ui.link(f"{found} in {where}", f"{path}?{urlencode(boxes)}").style("font-size: 12.5px")
            ui.space()
            ui.button("Clear search", icon="close", on_click=lambda: _go(q="")).props(
                "flat no-caps dense")
    elif filter == "found":
        ui.label(
            "Found in your provider's Trash: mail that looks like a receipt or payment but was "
            "not certain enough to restore by itself. Restore brings it back (receipts and "
            "payments into their folders); Leave keeps it in Trash. Nothing else in Trash is touched."
        ).style("font-size: 12px; color: var(--text-secondary)")
    elif filter == "spam":
        ui.label(
            "Filtered locally and reversible. These messages remain on the mail server."
        ).style("font-size: 12px; color: var(--text-secondary)")
    elif tag in {"screening:POTENTIAL_SPAM", "screening:POTENTIAL_ISSUE"}:
        ui.label(
            "Questionable bodies are withheld from every AI until you mark them "
            "content-related or spam."
        ).style("font-size: 12px; color: var(--text-secondary)")
    elif triage_tag in {"receipt", "payment"}:
        ui.label(
            f"{TV.TAGS[triage_tag].description} File puts it in your "
            f"{'Receipts' if triage_tag == 'receipt' else 'Payments'} folder on the mail server, "
            "so any mail app (and your accountant) finds it. See Taxes for the year's list."
        ).style("font-size: 12px; color: var(--text-secondary)")
    elif rule_category_label(tag):
        rule_label = rule_category_label(tag)
        with ui.row().classes("w-full items-center").style("gap: 8px"):
            ui.label(
                f"{rule_label} mail is filed by a sender rule: kept out of the Inbox "
                "and away from every AI. Security and account notices are not filed; "
                "they stay in the Inbox for you to check."
            ).style("font-size: 12px; color: var(--text-secondary)")
            ui.space()
            ui.button(
                f"Delete all filed {rule_label}",
                icon="delete_sweep",
                on_click=lambda: _delete_all_in_tag(),
            ).props("flat dense no-caps color=negative")
    elif filter == "trash":
        from ...mail.retention import delete_mode, retention_days

        days = retention_days(settings)
        where = {
            "trash": "and moved to your provider's Trash folder",
            "expunge": "and removed from the mail server",
            "off": "(the mail server keeps its copy — provider deletion is off)",
        }[delete_mode(settings)]
        with ui.row().classes("w-full items-center").style("gap: 8px"):
            ui.label(
                f"Deleted mail waits here for {days} days, then is erased here "
                f"{where}. Spam and scam mail is held only for the Undo window. "
                "Restore anything you want to keep."
            ).style("font-size: 12px; color: var(--text-secondary)")
            ui.space()
            ui.button(
                "Deletion queue",
                icon="schedule",
                on_click=lambda: ui.navigate.to("/spam"),
            ).props("flat dense no-caps color=primary")

    visible_ids = [int(_value(row, "id")) for row in rows]

    def _tags_of(ids: list[int]) -> dict[int, list[Any]]:
        try:
            got = store.tags_for(ids)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            got = {}
        return {
            mid: [t for t in ts if float(t["confidence"]) >= 0.6 or t["source"] in {"user", "sender_rule"}]
            for mid, ts in got.items()
        }

    def _facts_of(ids: list[int]) -> dict[int, Any]:
        try:
            return store.facts_for(ids)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            return {}

    tag_map = _tags_of(visible_ids)
    fact_map = _facts_of(visible_ids)
    selection = RangeSelection(visible_ids)
    # The open message, and — once it was saved/deleted/marked spam in place —
    # where it sat, so j/k carry on from there instead of the top of the list.
    # ``pushed``: the browser has a history entry for the open mail, so Back closes it.
    # ``left``: the mail the page moved on from by itself; Undo goes back to it.
    open_state: dict[str, Any] = {"id": message_id, "pos": None, "pushed": False,
                                  "drawer": None, "left": None}
    go_next = str(getattr(getattr(settings, "tagging", None), "after_action", "next")) == "next"

    def _open_relative(step: int) -> None:
        """j/k: open the next/previous message in this list."""
        if not visible_ids:
            return
        current = open_state["id"]
        if current is not None and int(current) in visible_ids:
            i = visible_ids.index(int(current)) + step
        elif open_state["pos"] is not None:
            # The row at the old position is the one after the dismissed message.
            i = int(open_state["pos"]) + (0 if step > 0 else -1)
        else:
            i = 0
        if i < 0 or i >= len(visible_ids):
            return
        _open(visible_ids[i])

    def _targets() -> list[int]:
        if selection.ids:
            return selection.ids
        return [int(open_state["id"])] if open_state["id"] is not None else []

    async def _escape() -> None:
        """Esc closes the open mail, unless it was meant for a dialog or a menu."""
        if not await ui.run_javascript("!!document.querySelector('.q-dialog, .q-menu')"):
            with workspace:
                _close()

    def _on_key(e: Any) -> Any:
        # ui.keyboard already ignores keys typed into inputs/textareas.
        if not e.action.keydown or e.modifiers.ctrl or e.modifiers.meta or e.modifiers.alt:
            return
        key = str(e.key)
        quick = {"e": "done", "l": "later", "#": "delete", "Delete": "delete", "!": "spam",
                 "s": "archive", "n": "new"}
        if key == "j":
            _open_relative(1)
        elif key == "k":
            _open_relative(-1)
        elif key == "/":
            search.run_method("focus")
        elif key == "c":
            ui.navigate.to("/compose")
        elif key == "r":
            ui.navigate.to(_current_url())
        elif key in {"z", "u"} and undo_bar.action_id:
            undo_bar._undo()
        elif key == "b" and _targets():
            _pick_reminder(_targets())
        elif key == "Escape" and open_state["id"] is not None:
            return _escape()
        elif key == "?":
            keys_dialog.open()
        elif key == "a" and open_state["id"] is not None:
            _run_hook("reply")
        elif key == "x" and open_state["id"] is not None:
            mid = int(open_state["id"])
            box = checkboxes.get(mid)
            if box is not None:
                box.set_value(not bool(box.value))
        elif key in quick and _targets():
            _quick(quick[key], _targets())

    ui.keyboard(on_key=_on_key)
    checkboxes: dict[int, Any] = {}
    dots: dict[int, Any] = {}
    bulk_buttons: list[Any] = []
    syncing_checks = False

    def _sync_selection_controls() -> None:
        nonlocal syncing_checks
        n = len(selection.ids)
        selection_label.set_text(f"{n} selected")
        selbar.set_visibility(bool(n))
        select_all.parent_slot.parent.set_visibility(not n)
        for button in bulk_buttons:
            button.enable() if n else button.disable()
        if bool(select_all.value) != selection.all_selected:
            syncing_checks = True
            select_all.set_value(selection.all_selected)
            syncing_checks = False

    def _push(message_ids: list[int], checked: bool) -> None:
        """Mirror model state onto checkboxes without re-entering the handler."""
        nonlocal syncing_checks
        syncing_checks = True
        try:
            for mid in message_ids:
                box = checkboxes.get(mid)
                if box is not None and bool(box.value) != checked:
                    box.set_value(checked)
        finally:
            syncing_checks = False

    def _note_click_intent(message_id: int, shift: bool) -> None:
        selection.note_intent(message_id, shift)

    def _set_selected(message_id: int, checked: bool) -> None:
        if syncing_checks:
            return
        _push(selection.toggle(message_id, checked), checked)
        _sync_selection_controls()

    def _select_all(e: Any) -> None:
        if syncing_checks:
            return
        checked = bool(e.value)
        selection.set_all(checked)
        _push(visible_ids, checked)
        _sync_selection_controls()

    def _clear_selection() -> None:
        selection.set_all(False)
        _push(visible_ids, False)
        _sync_selection_controls()

    def _select_spam() -> None:
        ids = [mid for mid in visible_ids if _is_spammy(mid)]
        selection.set_all(False)
        _push(visible_ids, False)
        for mid in ids:
            selection.selected.add(mid)
        _push(ids, True)
        _sync_selection_controls()

    def _is_spammy(mid: int) -> bool:
        row = rows_by_id.get(mid)
        status = str(_value(row, "screening_status", "") or "").upper() if row is not None else ""
        return status in {"SPAM", "POTENTIAL_SPAM"} or any(
            t["tag"] == "spam" for t in tag_map.get(mid, []))

    def _audit_bulk(action: str, message_ids: list[int], changed: int) -> None:
        try:
            from ...audit.log import AuditLog

            AuditLog(store).record(
                actor="user",
                event="tool_call",
                subject_table="messages",
                subject_id=message_ids[0] if len(message_ids) == 1 else None,
                detail={"action": action, "selected": len(message_ids), "changed": changed},
            )
        except Exception:  # noqa: BLE001
            log.exception("audit append failed for bulk message action")

    def _quick(action: str, message_ids: list[int], role: str = "") -> None:
        """One-tap action on rows (or the open message): apply, then drop the
        rows that left this view and offer Undo."""
        if not message_ids:
            return
        try:
            res = A.apply(store, action, message_ids, role=role)
        except Exception as e:  # noqa: BLE001
            ui.notify(f"Could not {A.ACTIONS[action][0].lower()}: {e}", type="negative")
            return
        if action == "delete":
            res.message += _soon_note(_purged_soon(store, message_ids))
        _audit_bulk(f"quick:{action}", message_ids, res.count)
        _after(message_ids, res.message, res.action_id)

    def _remind(message_ids: list[int], day: str) -> None:
        """Later, until a day: the mail leaves New and comes back in Today then."""
        if not message_ids:
            return
        try:
            res = A.remind(store, message_ids, day)
        except Exception as e:  # noqa: BLE001
            ui.notify(f"Could not set the reminder: {e}", type="negative")
            return
        _audit_bulk("quick:remind", message_ids, res.count)
        _after(message_ids, res.message, res.action_id)

    def _pick_reminder(message_ids: list[int]) -> None:
        with workspace:
            TV.reminder_dialog(lambda day: _remind(message_ids, day))

    def _after(message_ids: list[int], notice: str, action_id: int = 0) -> None:
        _sync(message_ids, notice, action_id)

    def _sync(message_ids: list[int], notice: str = "", action_id: int = 0, *,
              keep_open: bool = False) -> None:
        """Make the page match the store after ``message_ids`` changed, from a row,
        the selection bar, the reader or a key: rows that left this view go at
        once, rows that stay are redrawn with their new state and chips, rows
        that now belong here appear, and every count follows. Undo is offered
        when ``action_id`` is set. ``keep_open``: the change came from the reader
        itself (a needs label, a tag), so the open mail stays in the pane even
        when its row leaves this view."""
        ids = [int(m) for m in message_ids]
        try:
            fresh = {int(_value(r, "id")): r for r in _fetch(id_in=list(ids))}
        except Exception:  # noqa: BLE001
            fresh = {}
        listed = set(row_elements)
        entering = [m for m in fresh if m not in listed]
        with workspace:
            # Rows that stay (the All view) must not stay ticked, and the bar
            # must not keep saying "2 selected" after the action it was for.
            _clear_selection()
            if entering:
                # A row joined this view (Mark new in New, Not spam, Undo...): its
                # place in the order is the store's, so the list is drawn again.
                _reload_list()
                if notice:
                    _announce(notice, action_id)
            else:
                leaving = {m for m in ids if m not in fresh}
                for mid in ids:
                    if mid in fresh and mid in row_elements:
                        _repaint_row(fresh[mid])
                if leaving:
                    _dismiss_now(leaving, notice, action_id, keep_open=keep_open)
                elif notice:
                    _announce(notice, action_id)
            _refresh_counts()
            _retitle_today()
            if open_state["id"] is not None and int(open_state["id"]) in ids:
                _refresh_reader()
        watch.mark()

    def _announce(notice: str, action_id: int = 0) -> None:
        if action_id:
            undo_bar.show(notice, action_id)
        else:
            ui.notify(notice, type="positive", timeout=7000)

    def _undo(action_id: int) -> None:
        try:
            n = A.undo(store, action_id)
        except MoveInProgress:
            undo_bar.show("The mail server is moving this mail right now. Try Undo again in a "
                          "moment.", action_id)
            return
        except Exception as e:  # noqa: BLE001
            ui.notify(f"Undo failed: {e}", type="negative")
            return
        # The rows come back where they belong, at once (no reload, no wait).
        with workspace:
            _reload_list()
            _refresh_counts()
            back, open_state["left"] = open_state["left"], None
            if back is not None and int(back) in visible_ids and open_state["id"] != back:
                _open(int(back), seen=False)  # the mail it was for, not the one after it
            else:
                _refresh_reader()
            if n:
                ui.notify(f"Undone ({n} message(s) put back).", type="positive")
            else:
                ui.notify("This was undone already. Nothing was changed.", type="info")
        watch.mark()

    def _apply_bulk(action: str) -> None:
        message_ids = selection.ids
        if not message_ids:
            return
        try:
            if action == "read":
                changed = store.mark_messages_seen(message_ids, True)  # type: ignore[attr-defined]
                notice = f"Marked {changed} message(s) read."
            elif action == "unread":
                changed = store.mark_messages_seen(message_ids, False)  # type: ignore[attr-defined]
                notice = f"Marked {changed} message(s) unread."
            elif action == "archive":
                changed = store.set_messages_archived(message_ids, True)  # type: ignore[attr-defined]
                notice = f"Saved {changed} message(s) — they are under Saved."
            elif action == "trash":
                changed = store.set_messages_trashed(message_ids, True)  # type: ignore[attr-defined]
                notice = _delete_notice(settings, changed, _purged_soon(store, message_ids))
            elif action == "restore":
                if filter == "trash":
                    changed = store.set_messages_trashed(message_ids, False)  # type: ignore[attr-defined]
                else:
                    changed = store.set_messages_archived(message_ids, False)  # type: ignore[attr-defined]
                notice = f"Restored {changed} message(s) to the inbox."
            else:
                raise ValueError(f"unsupported bulk action: {action}")
            _audit_bulk(action, message_ids, changed)
            # The ticks and the "N selected" bar go now, rows that left this view
            # go, rows that stay show their new state, and the counts follow.
            _sync(message_ids, notice)
        except Exception as e:  # noqa: BLE001
            ui.notify(f"Bulk action failed: {e}", type="negative")

    async def _delete_all_in_tag() -> None:
        """Move every message under the current rule category to Trash.

        Covers all pages, not just the ticked rows. Reversible (normal Trash
        holding period), but it can be hundreds of messages, so it asks first.
        """
        try:
            # Only FILED mail: the rule's security/account notices are left for
            # a human to read one by one (deleting them skips the undo window).
            message_ids = store.message_ids_for_tag(  # type: ignore[attr-defined]
                tag, account_name=account or None, statuses=("FILED",)
            )
            everything = store.message_ids_for_tag(  # type: ignore[attr-defined]
                tag, account_name=account or None
            )
        except Exception as e:  # noqa: BLE001
            ui.notify(f"Could not list messages: {e}", type="negative")
            return
        kept = len(everything) - len(message_ids)
        if not message_ids:
            ui.notify("Nothing filed to delete." + (
                f" {kept} security/account notice(s) are left for you to review." if kept else ""
            ))
            return
        label = rule_category_label(tag) or _tag_label(tag)
        with ui.dialog() as confirm, ui.card().classes("bb-card").style(
            "width: min(500px, 94vw); padding: 18px; gap: 8px"
        ):
            ui.label(f"Delete all {label} mail?").style("font-size: 17px; font-weight: 800")
            ui.label(
                f"{len(message_ids)} message(s) will move to Trash"
                + (f" for {account}" if account else "")
                + ". You can restore them from Trash until the holding period ends."
                + (
                    f" {kept} security or account notice(s) are not included; review "
                    "those individually." if kept else ""
                )
            ).style("font-size: 12.5px; color: var(--text-secondary)")
            with ui.row().classes("w-full justify-end bb-toolbar"):
                ui.button("Cancel", on_click=lambda: confirm.submit(False)).props("flat no-caps")
                ui.button(f"Delete {len(message_ids)}", icon="delete_sweep",
                          on_click=lambda: confirm.submit(True)).props(
                    "unelevated no-caps color=negative"
                )
        if not await confirm:
            return
        try:
            changed = store.set_messages_trashed(message_ids, True)  # type: ignore[attr-defined]
        except Exception as e:  # noqa: BLE001
            ui.notify(f"Delete failed: {e}", type="negative")
            return
        _audit_bulk("trash_category", message_ids, changed)
        _notify_then_navigate(_delete_notice(settings, changed), _current_url(tag=""))

    async def _purge_selected() -> None:
        """Skip the holding period for the selected Trash messages.

        Irreversible, and it reaches the provider, so it asks first — the rest of
        the bulk actions are all undoable and deliberately do not.
        """
        from ...mail.retention import delete_mode, purge_now_isolated

        message_ids = selection.ids
        if not message_ids:
            return
        with ui.dialog() as confirm, ui.card().classes("bb-card").style(
            "width: min(500px, 94vw); padding: 18px; gap: 8px"
        ):
            ui.label("Delete permanently?").style("font-size: 17px; font-weight: 800")
            ui.label(
                f"{len(message_ids)} message(s) will be erased from this app now, without "
                "waiting out the holding period, and "
                + {
                    "trash": "moved to your provider's Trash folder. ",
                    "expunge": "removed from the mail server for good. ",
                    "off": "left untouched on the mail server (provider deletion is off). ",
                }[delete_mode(settings)]
                + "This cannot be undone here."
            ).style("font-size: 12.5px; color: var(--text-secondary)")
            with ui.row().classes("w-full justify-end bb-toolbar"):
                ui.button("Cancel", on_click=lambda: confirm.submit(False)).props("flat no-caps")
                ui.button("Delete permanently", icon="delete_forever",
                          on_click=lambda: confirm.submit(True)).props(
                    "unelevated no-caps color=negative"
                )
        if not await confirm:
            return
        progress = ui.notification(
            f"Deleting {len(message_ids)} message(s) — contacting the mail server…",
            spinner=True,
            timeout=None,
        )
        client = ui.context.client  # the page may close while the server is contacted
        try:
            report = await asyncio.to_thread(purge_now_isolated, store, settings, message_ids)
        except Exception as e:  # noqa: BLE001
            presend.safe_notify(client, f"Delete failed: {e}", type="negative")
            return
        finally:
            try:
                progress.dismiss()
            except Exception:  # noqa: BLE001
                pass
        _audit_bulk("purge_now", message_ids, report.purged)
        try:
            for err in report.errors:
                ui.notify(
                    f"The mail server refused the delete — {err}", type="negative", timeout=9000
                )
            if report.ok:
                _dismiss(message_ids, report.summary())
            else:
                _notify_then_navigate(report.summary(), _current_url(), kind="warning")
        except Exception:  # the page closed while the server was contacted
            log.debug("purge finished after its page was closed: %s", report.summary())

    def _tag_selected(tag_name: str) -> None:
        ids = selection.ids
        if not ids:
            return
        try:
            for mid in ids:
                store.set_user_tag(mid, tag_name, True, remember_sender=False)  # type: ignore[attr-defined]
        except Exception as e:  # noqa: BLE001
            ui.notify(f"Could not tag: {e}", type="negative")
            return
        _sync(ids, f"Tagged {len(ids)} message(s) {TV.TAGS[tag_name].label}.")

    rows_by_id = {int(_value(r, "id")): r for r in rows}
    spam_on_page = sum(1 for mid in visible_ids if _is_spammy(mid))

    with ui.dialog() as keys_dialog, ui.card().classes("bb-card").style(
            "width: min(420px, 94vw); padding: 18px; gap: 6px"):
        ui.label("Shortcuts").style("font-size: 17px; font-weight: 700")
        for key, what in TV.KEYS:
            with ui.row().classes("w-full items-center no-wrap").style("gap: 12px"):
                ui.html(f'<kbd class="mf-key">{TV.escape(key)}</kbd>').style("min-width: 64px")
                ui.label(what).style("font-size: 13.5px")
        ui.separator()
        with ui.row().classes("w-full items-center no-wrap").style("gap: 10px"):
            ui.element("div").classes("mf-dot").style("margin: 0 27px")
            ui.label(TV.LEGEND).classes("mf-legend").style("font-size: 12.5px")
        with ui.row().classes("w-full justify-end"):
            ui.button("Close", on_click=keys_dialog.close).props("flat no-caps")

    def _list_head() -> tuple[Any, Any, Any]:
        """The line on top of the list: select all, or (with a selection) what to do with it.
        Both share one place, so the rows never jump."""
        with ui.row().classes("items-center mf-listhead"):
            pick_all = ui.checkbox("Select all", on_change=_select_all).props("dense")
            ui.space()
            if spam_on_page:
                ui.button(f"Select likely spam ({spam_on_page})", on_click=_select_spam).props(
                    "flat no-caps dense color=none").classes("mf-act mf-spampick").tooltip(
                    "Select every mail on this page that looks like spam")
            with ui.button(icon="more_horiz").props(
                    'flat round dense color=none aria-label="More for this list" aria-haspopup="true"'
            ).classes("mf-listmore"):
                with ui.menu().classes("mf-menu"):
                    TV.menu_entry("Newsletters", "unsubscribe", lambda: ui.navigate.to("/senders"),
                                  hint="Who sends you newsletters and ads, and how to stop them")
                    TV.menu_entry("Shortcuts", "keyboard", keys_dialog.open,
                                  hint="Keys, and what the dot means")
        with ui.row().classes("items-center mf-selbar") as bar:
            label = ui.label("0 selected").classes("mf-selbar__n")
            everything = (["restore", "leave"] if filter == "found" else
                          [] if filter == "trash" else
                          ["notspam", "done", "delete", "later", "archive"] if filter == "spam" else
                          ["done", "delete", "later", "archive", "spam", "new", "file"])
            if filter in {"archived", "trash"}:
                bulk_buttons.append(
                    ui.button("Restore", on_click=lambda: _apply_bulk("restore")).props(
                        "flat dense no-caps color=none data-act=restore").classes("mf-act"))
            if filter == "trash":
                bulk_buttons.append(
                    ui.button("Delete permanently", on_click=_purge_selected).props(
                        "flat dense no-caps color=none data-act=delete").classes("mf-act"))
            for act in everything[:2]:
                bulk_buttons.append(TV.action_button(act, lambda a=act: _quick(a, selection.ids), quiet=True))
            if filter not in {"trash", "found"}:
                with ui.button("More", icon="expand_more").props(
                        'flat no-caps dense color=none aria-haspopup="true" data-act=more').classes("mf-act") as more:
                    with ui.menu().classes("mf-menu").props('max-height="80vh"'):
                        for act in everything[2:]:
                            TV.action_entry(act, lambda a=act: _quick(a, selection.ids))
                        if filter != "spam":
                            TV.menu_entry("Until…", "event", lambda: _pick_reminder(selection.ids), act="remind",
                                          hint="Back in Today on a day you choose")
                        ui.separator()
                        ui.label("Tag as").classes("mf-panel__title mf-menu__title")
                        with ui.row().classes("mf-menu__tags"):
                            for key, t in TV.TAGS.items():
                                ui.menu_item(t.label, on_click=lambda k=key: _tag_selected(k)).classes(
                                    "mf-chip").props(f'data-tag-as="{key}"')
                bulk_buttons.append(more)
            ui.space()
            ui.button(icon="close", on_click=_clear_selection).props(
                'flat round dense color=none aria-label="Clear the selection"').tooltip("Clear the selection")
        return pick_all, bar, label

    workspace_classes = "bb-mail-workspace bb-card w-full"
    if message_id is not None:
        workspace_classes += " has-selection"
    row_elements: dict[int, Any] = {}
    nav_buttons: dict[str, Any] = {}
    empty_text = {
        "now": "Nothing needs you today, and nothing is new.",
        "new": "Nothing new. Everything you have not opened yet shows up here.",
        "later": "Nothing kept for later. Mail you open moves here until you mark it Done.",
        "done": "Nothing marked Done yet.",
        "found": "Nothing left to review from Trash.",
    }.get(filter, "No matching messages.")
    if q:
        empty_text = "No mail matches. Try fewer words, or a tag word like receipt or invoice."
    # Search and "Changed by agents" span every place (inbox, Saved, Trash): a row
    # there says where its mail is now, so a delete or a save visibly took effect.
    spans_places = bool(q) or filter == "agents"

    def _place(row: Any) -> str:
        if not spans_places:
            return ""
        if int(_value(row, "trashed", 0) or 0):
            return "In Trash"
        if int(_value(row, "archived", 0) or 0):
            return "Saved"
        return ""

    def _paint_row(row: Any) -> Any:
        row_id = int(_value(row, "id"))
        tags = tag_map.get(row_id, [])
        row_needs = N.effective(row, tags)
        el, box, dot = TV.mail_row(
            row,
            tags,
            needs=row_needs,
            line=N.row_line(row, row_needs[0], fact_map.get(row_id), [t["tag"] for t in tags]),
            draft_ready=str(_value(row, "draft_state", "") or "") in DRAFT_READY_STATES,
            href=_message_url(row_id, **filters),
            selected=open_state["id"] is not None and int(open_state["id"]) == row_id,
            show_account=multi_account,
            actions=TV.row_actions_for(row, tags, filter, picks),
            more=TV.row_actions_for(row, tags, filter, ["done", "later", "archive", "file", "spam", "delete"]),
            on_remind=(lambda mid: _pick_reminder([mid])) if filter not in {"trash", "found"} else None,
            on_action=lambda a, mid: _quick(a, [mid]),
            on_open=_open,
            why=now_state["t"].why.get(row_id) if filter == "now" and not q else None,
            remind_text=TV.remind_label(_value(row, "remind_on")),
            on_select=_set_selected,
            on_intent=_note_click_intent,
            snippet_html=snippets.get(row_id, ""),
            rule_label=rule_category_label(f"category:{_value(row, 'category', '')}")
            if _value(row, "screening_status") == "FILED" else "",
            time_text=_short_time(_value(row, "received_at")),
            copy_address=theme.copyable_address,
            agent_label=_astore.row_chip_text(store, agent_changes[row_id])
            if row_id in agent_changes else "",
            place=_place(row),
        )
        row_elements[row_id] = el
        dots[row_id] = dot
        if box is not None:
            checkboxes[row_id] = box
        return el

    def _paint_list() -> None:
        if not rows:
            with ui.column().classes("items-center q-pa-xl mf-empty"):
                ui.icon("inbox", size="38px").style("color: var(--text-tertiary)")
                ui.label(empty_text)
        if filter == "now" and not q:
            _paint_today()
            return
        group_days = not q or order == "newest"
        last_day = None
        for row in rows:
            if group_days:
                day = TV.day_label(_value(row, "received_at"))
                if day != last_day:
                    ui.label(day).classes("mf-day")
                    last_day = day
            _paint_row(row)
        if len(rows) >= page_size or page:
            with ui.row().classes("w-full items-center justify-between").style(
                "padding: 4px 2px"
            ):
                newer = ui.button(
                    "Newer", icon="chevron_left", on_click=lambda: _go(page=str(page - 1))
                ).props("flat dense no-caps")
                if not page:
                    newer.props("disable")
                ui.label(
                    f"Page {page + 1} · {len(rows)} shown"
                ).style("font-size: 11.5px; color: var(--text-tertiary)")
                older = ui.button(
                    "Older", icon="chevron_right", on_click=lambda: _go(page=str(page + 1))
                ).props("flat dense no-caps")
                if len(rows) < page_size:
                    older.props("disable")

    today_titles: dict[str, Any] = {}

    def _retitle_today() -> None:
        """The counts in Today's headings follow every action, like the tabs."""
        needy, folded = set(now_state["t"].why), set(now_state["t"].bulk)
        left = {"needs": sum(1 for i in visible_ids if i in needy),
                "rest": sum(1 for i in visible_ids if i not in needy | folded)}
        for key, words in (("needs", "Needs you"), ("rest", "Everything else new")):
            label = today_titles.get(key)
            if label is not None and not label.is_deleted:
                label.set_text(f"{words} ({left[key]})")

    def _paint_today() -> None:
        """Today: what needs you, what you wait for, newsletters in one line, the rest."""
        t = now_state["t"]
        today_titles.clear()
        needy = set(t.why)
        folded = set(t.bulk)
        head = [r for r in rows if int(_value(r, "id")) in needy]
        rest = [r for r in rows if int(_value(r, "id")) not in needy | folded]
        ads = [r for r in rows if int(_value(r, "id")) in folded]
        if head:
            today_titles["needs"] = ui.label(f"Needs you ({len(head)})").classes("mf-day mf-day--needs")
            for row in head:
                _paint_row(row)
        elif rows or t.bulk or t.waiting:
            with ui.row().classes("w-full items-center mf-clear").style("gap: 8px"):
                ui.icon("task_alt", size="20px").style("color: var(--success-text)")
                ui.label("Nothing needs you right now.")
        if t.waiting:
            ui.label(f"No answer yet ({len(t.waiting)})").classes("mf-day")
            for w in t.waiting:
                TV.waiting_row(w, on_write=_write_again, on_stop=_stop_waiting)
        if t.bulk:
            n = len(t.bulk)
            with ui.row().classes("w-full items-center mf-fold").props('data-fold="1"'):
                ui.label(f"{n} newsletter{'s and ads' if n != 1 else ' or ad'}").classes("col").style(
                    "font-weight: 650; min-width: 0")
                ui.button("Hide" if now_state["bulk_open"] else "Show", on_click=_toggle_bulk).props(
                    "flat no-caps dense").classes("mf-act")
                ui.button("All done", on_click=lambda: _quick("done", list(now_state["t"].bulk))).props(
                    "flat no-caps dense").classes("mf-act").tooltip(
                    "Mark these Done (Undo brings them back)")
                ui.button("Stop them", on_click=lambda: ui.navigate.to("/senders")).props(
                    "flat no-caps dense").classes("mf-act").tooltip("Unsubscribe, sender by sender")
            for row in ads:
                _paint_row(row)
        if rest:
            today_titles["rest"] = ui.label(f"Everything else new ({len(rest)})").classes("mf-day")
            for row in rest:
                _paint_row(row)

    def _toggle_bulk() -> None:
        now_state["bulk_open"] = not now_state["bulk_open"]
        with workspace:
            _reload_list()
        watch.mark()

    def _write_again(sent_id: int) -> None:
        sent = store.get_sent_message(int(sent_id))  # type: ignore[attr-defined]
        if sent is None:
            return
        subject = theme.clean_subject(sent["subject"])
        query = {"to": str(sent["to_addrs"] or ""),
                 "subject": subject if subject.lower().startswith("re:") else f"Re: {subject}"}
        if sent["cc_addrs"]:  # never Bcc: who got a hidden copy is not written again unasked
            query["cc"] = str(sent["cc_addrs"])
        ui.navigate.to("/compose?" + urlencode(query))

    def _stop_waiting(sent_id: int) -> None:
        store.stop_followup(int(sent_id))  # type: ignore[attr-defined]
        with workspace:
            _reload_list()
            _refresh_counts()
            ui.notify("Not waiting for this one any more. The sent mail is kept.", type="info")
        watch.mark()

    # ---- opening mail in place: no page reload between one mail and the next
    def _neighbors(mid: int) -> tuple[int | None, int | None]:
        if mid not in visible_ids:
            return None, None
        i = visible_ids.index(mid)
        return (visible_ids[i - 1] if i > 0 else None,
                visible_ids[i + 1] if i + 1 < len(visible_ids) else None)

    def _can_leave() -> bool:
        """True when what is in the open editor is saved; else the mail stays, and why."""
        saver = reader_hooks.get("leave")
        if saver is None or saver.flush():
            return True
        with workspace:
            ui.notify(f"The mail stays open. {saver.why_not()}", type="warning")
        return False

    def _drop_reader() -> None:
        saver = reader_hooks.get("leave")
        if saver is not None:
            saver.stop()
        nav_buttons.clear()
        reader_hooks.clear()
        drawer, open_state["drawer"] = open_state["drawer"], None
        if drawer is not None and not drawer.is_deleted:
            drawer.delete()  # it lives beside the page, not in the pane
        pane.clear()

    def _fill_pane(mid: int, *, seen: bool) -> None:
        with pane:
            with ui.row().classes("w-full bb-back-row"):
                ui.button("Back", icon="arrow_back", on_click=_close).props(
                    'flat no-caps dense color=none aria-label="Back to the list"')
            open_state["drawer"] = _message_reader(
                store, settings, mid, bridge,
                filters=filters,
                neighbors=_neighbors(mid),
                on_dismiss=lambda ids, notice: _sync(ids, notice),
                on_quick=lambda ids, res: _sync(ids, res.message, res.action_id),
                on_changed=lambda ids: _sync(ids, keep_open=True),
                nav_buttons=nav_buttons,
                hooks=reader_hooks,
                on_open=_open,
                mark_seen=seen,
            )
            if not seen:
                # Opened by the page, not by the person: it stays New until it has
                # really been on screen for a moment.
                ui.timer(TV.DWELL_S, lambda: _seen_now(mid), once=True)

    def _seen_now(mid: int) -> None:
        if open_state["id"] != mid:
            return
        _open_marks_seen(store, mid)
        _show_read(mid)
        _refresh_reader()

    def _show_read(mid: int) -> None:
        """The opened mail keeps its place in the list, without its New dot."""
        row = rows_by_id.get(mid)
        fresh = store.list_received(limit=1, everywhere=True, id_in=[mid])  # type: ignore[attr-defined]
        if row is not None and fresh:
            with workspace:
                _repaint_row(fresh[0])
                rows[:] = [fresh[0] if int(_value(r, "id")) == mid else r for r in rows]
        _refresh_counts()
        watch.mark()

    def _open(mid: int, *, seen: bool = True, from_history: bool = False) -> None:
        """Show ``mid`` in the pane without loading the page again."""
        mid = int(mid)
        if not _can_leave():
            return
        before = open_state["id"]
        open_state.update(id=mid, pos=None)
        with workspace:
            _drop_reader()
            _fill_pane(mid, seen=seen)
            for other in (before, mid):
                el = row_elements.get(int(other)) if other is not None else None
                if el is not None:
                    el.classes(add="bb-row--selected") if other == mid else el.classes(
                        remove="bb-row--selected")
            workspace.classes(add="has-selection")
            _show_read(mid)
        url = json.dumps(_message_url(mid, **filters))
        verb = "replaceState" if from_history or open_state["pushed"] or before is not None else "pushState"
        open_state["pushed"] = open_state["pushed"] or verb == "pushState"
        ui.run_javascript(
            f"history.{verb}({{mf: {mid}}}, '', {url});"
            f"document.querySelector('.bb-mail-pane')?.scrollTo(0, 0);"
            # a phone shows one thing at a time: keep the list's place for Back
            f"if ({'true' if before is None else 'false'}) window.__mfListY = window.scrollY;"
            f"if (getComputedStyle(document.querySelector('.mf-listcol')).display === 'none') "
            f"window.scrollTo(0, 0);"
            f"else document.querySelector('.bb-row[data-mid=\"{mid}\"]')"
            f"?.scrollIntoView({{block: 'nearest'}});")

    def _close(*, history: bool = True) -> None:
        """Back to the list, where it was. ``history`` False: the browser's Back did it."""
        current = open_state["id"]
        if current is None:
            return
        if not _can_leave():
            if not history:  # the browser already went back: name the open mail again
                url = json.dumps(_message_url(int(current), **filters))
                ui.run_javascript(f"history.pushState({{mf: {int(current)}}}, '', {url});")
                open_state["pushed"] = True
            return
        open_state.update(id=None, pos=visible_ids.index(int(current)) if int(current) in visible_ids else None)
        pushed, open_state["pushed"] = open_state["pushed"], False
        with workspace:
            _drop_reader()
            with pane:
                _empty_pane()
            workspace.classes(remove="has-selection")
            el = row_elements.get(int(current))
            if el is not None:
                el.classes(remove="bb-row--selected")
        with workspace:  # the Back button that was pressed went with the pane
            if history:
                list_url = json.dumps("/mail?" + urlencode({k: v for k, v in filters.items() if v}))
                ui.run_javascript("history.back();" if pushed
                                  else f"history.replaceState(null, '', {list_url});")
            ui.run_javascript("window.scrollTo(0, window.__mfListY || 0);")

    def _on_history(e: Any) -> None:
        """The browser's Back or Forward: close the open mail, or open the one it names."""
        wanted = e.args if isinstance(e.args, int) else 0
        if not wanted:
            _close(history=False)
        elif wanted != open_state["id"] and wanted in visible_ids:
            _open(wanted, from_history=True)
            open_state["pushed"] = True

    def _run_hook(name: str) -> None:
        hook = reader_hooks.get(name)
        if hook is not None:
            hook()

    def _repaint_row(row: Any) -> None:
        """Redraw one listed row in place with its stored state (dot, chips, line)."""
        mid = int(_value(row, "id"))
        old = row_elements.get(mid)
        if old is None:
            return
        rows_by_id[mid] = row
        tag_map[mid] = _tags_of([mid]).get(mid, [])
        fact_map.update(_facts_of([mid]))
        children = mail_list.default_slot.children
        index = children.index(old) if old in children else len(children)
        with mail_list:
            new = _paint_row(row)
        new.move(mail_list, target_index=index)
        old.delete()

    def _reload_list() -> None:
        """Draw the whole list again from the store (rows that joined or left
        elsewhere, new order), keeping the open message in the pane."""
        rows[:] = _load_rows()
        visible_ids[:] = [int(_value(r, "id")) for r in rows]
        rows_by_id.clear()
        rows_by_id.update({int(_value(r, "id")): r for r in rows})
        tag_map.clear()
        tag_map.update(_tags_of(visible_ids))
        fact_map.clear()
        fact_map.update(_facts_of(visible_ids))
        row_elements.clear()
        checkboxes.clear()
        dots.clear()
        selection.visible_ids = list(visible_ids)
        selection.selected.clear()
        selection.anchor = None
        mail_list.clear()
        with mail_list:
            _paint_list()
        _sync_selection_controls()
        for _key, (target, button) in list(nav_buttons.items()):
            if target is not None and int(target) not in visible_ids:
                button.props("disable")

    def _refresh_reader() -> None:
        """The open message's action row, state and chips, from the store."""
        for name, refresh in list(reader_hooks.items()):
            if name in ("reply", "leave"):
                continue  # an action or the editor's autosave, not a redraw
            try:
                refresh()
            except Exception:  # noqa: BLE001 - the reader must never break an action
                log.exception("reader refresh failed")

    reader_hooks: dict[str, Callable[[], None]] = {}
    with ui.element("div").classes(workspace_classes) as workspace:
        with ui.element("div").classes("mf-listcol"):
            select_all, selbar, selection_label = _list_head()
            with ui.column().classes("bb-mail-list") as mail_list:
                _paint_list()
        with ui.column().classes("bb-mail-pane") as pane:
            if message_id is None:
                _empty_pane()
            else:
                _fill_pane(int(message_id), seen=True)
    undo_bar = TV.UndoBar(_undo)
    ui.add_head_html(TV.HISTORY_JS)
    ui.on(TV.HISTORY_EVENT, _on_history)
    _sync_selection_controls()

    def _drop_empty_day_labels() -> None:
        """A day heading ("Today") whose rows all left goes with them."""
        children = list(mail_list.default_slot.children)
        for i, child in enumerate(children):
            if "mf-day" not in child.classes:
                continue
            following = children[i + 1] if i + 1 < len(children) else None
            if following is None or "bb-row" not in following.classes:
                child.delete()

    def _digest() -> tuple[Any, ...]:
        """What this page shows, as stored now: rows and their states, tags,
        counts, and the open message's state."""
        current = _load_rows()
        ids = [int(_value(r, "id")) for r in current]
        sig = [
            (int(_value(r, "id")), str(_value(r, "triage_state", "") or ""),
             str(_value(r, "needs", "") or ""), int(_value(r, "archived", 0) or 0),
             int(_value(r, "trashed", 0) or 0), str(_value(r, "screening_status", "") or ""),
             str(_value(r, "draft_state", "") or ""), int(_value(r, "seen", 0) or 0))
            for r in current
        ]
        tags = sorted((mid, sorted(str(t["tag"]) for t in ts)) for mid, ts in _tags_of(ids).items())
        opened: Any = None
        if open_state["id"] is not None:
            m = store.get_message(int(open_state["id"]))  # type: ignore[attr-defined]
            opened = None if m is None else tuple(
                str(_value(m, k, "")) for k in ("triage_state", "archived", "trashed",
                                                "screening_status", "needs"))
        shown = (sorted(now_state["t"].bulk), [w.sent_id for w in now_state["t"].waiting],
                 sorted((n.message_id, n.why) for n in now_state["t"].needs)) if filter == "now" else None
        return (sig, tags, repr(sorted(_counts().items())), opened, shown)

    def _return_refresh() -> None:
        # Changed elsewhere (another tab or window, the frame, an agent, new mail):
        # draw the list and counts again; the open message keeps its pane (a draft
        # being written in it is never lost), only its action row follows.
        with workspace:
            _reload_list()
            _refresh_counts()
            _refresh_reader()

    watch = freshness.watch(_digest, _return_refresh)

    def _dismiss(message_ids: list[int], notice: str) -> None:
        """Messages changed and may have left this view: sync, instantly, no reload.

        The old flow toasted, waited 2.6 s and reloaded the whole page, so a
        deleted row sat on screen long enough to look like the delete failed.
        """
        _sync(message_ids, notice)

    def _dismiss_now(gone: set[int], notice: str, action_id: int = 0, *,
                     keep_open: bool = False) -> None:
        if notice:
            _announce(notice, action_id)
        old_positions = {mid: i for i, mid in enumerate(visible_ids)}
        for mid in gone:
            element = row_elements.pop(mid, None)
            if element is not None:
                element.delete()
            checkboxes.pop(mid, None)
        visible_ids[:] = [i for i in visible_ids if i not in gone]
        rows[:] = [r for r in rows if int(_value(r, "id")) not in gone]
        for mid in gone:
            rows_by_id.pop(mid, None)
        _drop_empty_day_labels()
        selection.visible_ids = [i for i in selection.visible_ids if i not in gone]
        selection.selected -= gone
        if selection.anchor in gone:
            selection.anchor = None
        _sync_selection_controls()
        # ⬆/⬇ in the reader must not lead to a message that just left.
        for _key, (target, button) in list(nav_buttons.items()):
            if target is not None and int(target) in gone:
                button.props("disable")
        if not row_elements:
            with mail_list:
                with ui.column().classes("items-center q-pa-xl mf-empty") as empty:
                    ui.icon("inbox", size="38px").style("color: var(--text-tertiary)")
                    ui.label(
                        "Nothing left on this page." if page or len(rows) >= page_size
                        else empty_text
                    )
            empty.move(mail_list, target_index=0)  # above the pager, if any
        current = open_state["id"]
        if current is not None and int(current) in gone and (keep_open or not _can_leave()):
            # Still reading it: only j/k carry on from where its row was.
            open_state["pos"] = old_positions.get(int(current))
        elif current is not None and int(current) in gone:
            at = old_positions.get(int(current))
            after = visible_ids[at] if at is not None and at < len(visible_ids) else None
            if go_next and after is not None and len(gone) == 1 and action_id:
                # Done with this one: the next mail is already open. Undo returns here.
                open_state["left"] = int(current)
                _open(after, seen=False)
                return
            open_state["pos"] = at
            open_state["id"] = None
            # The open message left: empty the pane, show the list again on a
            # phone, and point the address bar at the list (a reload must not
            # reopen it).
            _drop_reader()
            with pane:
                _empty_pane()
            workspace.classes(remove="has-selection")
            open_state["pushed"] = False
            list_url = "/mail?" + urlencode({k: v for k, v in filters.items() if v})
            ui.run_javascript(f"history.replaceState(null, '', {json.dumps(list_url)})")


def unsubscribe_action(target: str) -> tuple[str, str]:
    """``("open", url)`` for a web unsubscribe page, ``("compose", url)`` for a
    mail one (a compose page filled in, never sent), else ``("", "")``."""
    from urllib.parse import parse_qs, unquote, urlsplit

    t = str(target or "").strip()
    low = t.lower()
    if low.startswith("https://"):
        return "open", t
    if low.startswith("mailto:"):
        parts = urlsplit(t)
        to = unquote(parts.path or "")
        qs = parse_qs(parts.query or "")
        subject = (qs.get("subject") or ["unsubscribe"])[0]
        if "@" not in to:
            return "", ""
        return "compose", "/compose?" + urlencode({"to": to, "subject": subject})
    return "", ""


def _reader_triage(
    store: Any,
    msg: Any,
    message_id: int,
    *,
    quick: Callable[..., None],
    archive: Callable[[], None],
    trash: Callable[[], None],
    restore: Callable[[], None],
    mark_unread: Callable[[], None],
    record_screening: Callable[..., None],
    archived: bool,
    trashed: bool,
    screening_status: str,
    on_changed: Callable[[list[int]], None] | None = None,
    hooks: dict[str, Callable[[], None]] | None = None,
    answer: Callable[[], None] | None = None,
    more: Callable[[], None] | None = None,
    lead: bool = True,
) -> None:
    """The reader's action row (Reply, Done, Until and a More menu) and one quiet line
    under it: what the mail needs, where it is, its tags and the money facts.

    ``answer`` draws the Reply button, ``more`` the entries of the More menu that belong
    to the reader (forward, translate, flag).

    The action row and the state chip are drawn from the stored message each
    time, so after an action that keeps the mail in view (Done in All, Delete in
    a search) they show what is true now: Restore for a deleted mail, Later for
    a done one. In the list (``on_changed`` set) Spam and Not spam are the quick
    picks, with Undo, and a needs or tag change tells the list."""
    from .. import triage_view as TV
    from ...triage.tags import TAGS, registered_domain, sender_domain

    in_list = on_changed is not None

    def _changed() -> None:
        if on_changed is not None:
            on_changed([int(message_id)])

    def _stored_day() -> str:
        try:
            return str(_value(store.get_message(int(message_id)), "remind_on", "") or "")
        except Exception:  # noqa: BLE001
            return ""

    def _stored() -> tuple[Any, str, bool, bool, str]:
        try:
            now = store.get_message(int(message_id))
        except Exception:  # noqa: BLE001
            now = None
        if now is None:
            return msg, str(_value(msg, "triage_state", "") or ""), archived, trashed, screening_status
        return (now, str(_value(now, "triage_state", "") or ""), bool(_value(now, "archived", 0)),
                bool(_value(now, "trashed", 0)),
                str(_value(now, "screening_status", "UNSCREENED") or "UNSCREENED").upper())

    try:
        facts = store.facts_for([int(message_id)]).get(int(message_id), {})
    except Exception:  # noqa: BLE001
        facts = {}

    @ui.refreshable
    def _action_row() -> None:
        _now, state, archived_now, trashed_now, status_now = _stored()
        try:
            tags = store.tags_for([int(message_id)]).get(int(message_id), [])
        except Exception:  # noqa: BLE001
            tags = []
        tagset = {str(t["tag"]) for t in tags}
        spammy = status_now in {"SPAM", "POTENTIAL_SPAM"} or "spam" in tagset
        _actions_for(state, archived_now, trashed_now, status_now, tagset, spammy)

    def _actions_for(state: str, archived: bool, trashed: bool, screening_status: str,
                     tagset: set[str], spammy: bool) -> None:
        with ui.row().classes("w-full items-center mf-actions mf-reader-actions"):
            if answer is not None and not trashed:
                answer()
            if trashed:
                TV.action_button("restore", restore).tooltip("Back to the inbox")
            else:
                if spammy:
                    TV.action_button("notspam", (lambda: quick("notspam")) if in_list
                                     else (lambda: record_screening("CONTENT", True)))
                if state != "done":
                    TV.action_button("done", lambda: quick("done"), lead=lead)
                else:
                    TV.action_button("later", lambda: quick("later"))
                if screening_status != "SPAM":
                    TV.remind_button(lambda day: quick("remind", day=day), current=_stored_day())
            with ui.button("More", icon="more_horiz").props(
                    'outline no-caps dense color=none aria-haspopup="true" data-act=more').classes("mf-act"):
                with ui.menu().classes("mf-menu").props('max-height="80vh"'):
                    _menu_entries(archived, trashed, screening_status, tagset)

    def _menu_entries(archived: bool, trashed: bool, screening_status: str, tagset: set[str]) -> None:
        if not trashed:
            if archived:
                TV.menu_entry("Back to inbox", "restore", restore, act="unsave")
            else:
                TV.action_entry("archive", archive)
            if {"receipt", "payment"} & tagset:
                TV.action_entry("file", lambda: quick("file"))
            TV.action_entry("new", mark_unread)
            if screening_status != "SPAM":
                TV.action_entry("spam", (lambda: quick("spam")) if in_list
                                else (lambda: record_screening("SPAM", True)))
            TV.action_entry("delete", trash)
            ui.separator()
        if more is not None:
            more()
        kind, _target = unsubscribe_action(str(_value(msg, "unsubscribe", "") or ""))
        if kind:
            def _unsub() -> None:
                from .senders import unsubscribe_dialog

                unsubscribe_dialog(store, str(_value(msg, "unsubscribe", "") or ""),
                                   str(_value(msg, "from_addr", "") or ""))

            TV.menu_entry("Unsubscribe", "unsubscribe", _unsub, act="unsubscribe",
                          hint="Opens the sender's page, or prepares a mail for you to send")

    _action_row()

    @ui.refreshable
    def _needs_row() -> None:
        from ...triage import needs as N

        row = store.conn.execute(
            "SELECT needs, needs_source, needs_conf, needs_reason, subject, sanitized_text FROM messages WHERE id=?",
            (int(message_id),)).fetchone()
        label, source, conf, why = N.effective(row, store.tags_for([int(message_id)]).get(int(message_id), []))
        reason = f"{N.source_text(source, conf)}. {why}".strip()

        def _pick(k: str) -> None:
            store.set_needs(int(message_id), k, 1.0, "user", "set by you")
            _needs_row.refresh()
            _changed()  # its row's chip, the Needs counts, a filtered view

        with ui.element("div").classes("mf-needsbar").props('data-reader-needs="1"'):
            with ui.button(on_click=None).props('flat no-caps dense aria-haspopup="true"').classes(
                    f"mf-pickchip mf-needs--{label}") as b:
                ui.label(f"Needs: {N.LABELS.get(label, label)}")
                ui.icon("expand_more", size="16px")
                with ui.menu().classes("mf-menu"):
                    ui.label("What does this mail need?").classes("mf-panel__title mf-menu__title")
                    for key in N.NEEDS:
                        on = key == label
                        with ui.menu_item(on_click=lambda k=key: _pick(k)).classes(
                                "mf-entry" + (" mf-entry--on" if on else "")).props(
                                f'data-needs-pick="{key}"' + (' aria-current="true"' if on else "")):
                            ui.icon("check" if on else "", size="20px")
                            with ui.column().classes("mf-entry__text"):
                                ui.label(N.LABELS[key])
                                ui.label(N.HINTS[key]).classes("mf-legend")
                    ui.label(f"Now: {reason}").classes("mf-legend mf-menu__foot")
            b.tooltip(reason)

    @ui.refreshable
    def _tags() -> None:
        try:
            current = store.tags_for([int(message_id)]).get(int(message_id), [])
        except Exception:  # noqa: BLE001
            current = []
        state = _stored()[1]
        with ui.element("div").classes("mf-tagsrow"):
            for t in current:
                key = str(t["tag"])
                if key not in TAGS:
                    continue
                chip = ui.element("span").classes(TV.tag_chip_class(key) + " mf-chip--edit")
                # Set as a value, never inside a props string: the reason can be an agent's
                # own text, and a crafted one became an event handler on this page.
                chip._props["title"] = str(t.get("reason") or "")
                with chip:
                    ui.label(TAGS[key].label)
                    drop = ui.button(icon="close", on_click=lambda k=key: _set(k, False)).props(
                        "flat round dense size=xs color=none").classes("mf-chip__x")
                    drop._props["aria-label"] = f"Remove the tag {TAGS[key].label}"
                    drop.tooltip("Remove this tag (remembered for this sender)")
            with ui.button("Tag", icon="add").props(
                    'flat no-caps dense aria-label="Add a tag" aria-haspopup="true"').classes("mf-act mf-addtag"):
                with ui.menu().classes("mf-menu").props('max-height="60vh"'):
                    have = {str(t["tag"]) for t in current}
                    for key, t in TAGS.items():
                        if key not in have:
                            ui.menu_item(t.label, on_click=lambda k=key: _set(k, True))
            words = []
            where = {"new": "In New", "later": "In Later", "done": "Done"}.get(state, "")
            if where:
                words.append(where)
            if facts.get("amount"):
                words.append(f"Amount {facts['amount']}")
            if facts.get("due_date"):
                words.append(f"due {facts['due_date']}")
            if facts.get("vendor") and (facts.get("amount") or facts.get("due_date")):
                words.append(f"from {facts['vendor']}")
            if len(words) > (1 if where else 0):
                words[-1] += " (read from the mail text, not verified)"
            if words:
                ui.label(" · ".join(words)).classes("mf-legend").props("data-reader-state=1")

    def _set(tag: str, on: bool) -> None:
        try:
            store.set_user_tag(int(message_id), tag, on, remember_sender=True)
        except Exception as e:  # noqa: BLE001
            ui.notify(f"Could not change the tag: {e}", type="negative")
            return
        who = registered_domain(sender_domain(str(_value(msg, "from_addr", "") or ""))) or "this sender"
        ui.notify(f"{'Tagged' if on else 'Removed'} {TAGS[tag].label}; remembered for mail "
                  f"from {who}.", type="positive")
        _tags.refresh()
        _action_row.refresh()  # File appears with a Receipt or Payment tag
        _changed()  # its row's chips, the tag counts, a tag view it no longer belongs to

    with ui.row().classes("w-full items-center mf-quiet"):
        _needs_row()
        _tags()
    if hooks is not None:
        hooks.update(actions=_action_row.refresh, needs=_needs_row.refresh, tags=_tags.refresh)


def _translation_card(
    store: object, settings: object, bridge: object | None, msg: Any
) -> Callable[[], Any] | None:
    """The English translation of a non-English message, under the original.

    Only the translated text is shown (no model chatter), as plain text — never
    Markdown/HTML, so nothing in it is clickable. See ``mailforge.translate``
    for why this is safe for held mail and never runs on quarantined mail.
    """
    from ...translate import leaves_machine, looks_non_english, may_translate, translate_message

    message_id = int(_value(msg, "id"))
    subject = str(_value(msg, "subject", "") or "")
    body = str(_value(msg, "sanitized_text", "") or "")
    if not may_translate(msg, settings, on_request=True,
                         remote=leaves_machine(bridge, settings)):
        return None
    busy = {"on": False}

    async def _run() -> None:
        if busy["on"]:
            return
        busy["on"] = True
        client = ui.context.client
        note = ui.notification("Translating…", spinner=True, timeout=None)
        try:
            status = await translate_message(
                store, bridge, settings, message_id, on_request=True
            )
        except Exception as e:  # noqa: BLE001
            log.exception("translation failed for msg %s", message_id)
            status = f"error: {type(e).__name__}"
        finally:
            busy["on"] = False
            try:
                note.dismiss()
            except Exception:  # noqa: BLE001
                pass
        messages = {
            "unavailable": ("The AI model is not reachable right now — try again later.",
                            "warning"),
            "busy": ("The AI model is busy with other work — try again in a few minutes.", "warning"),
            "english": ("The model says this message is already in English.", "info"),
            "failed": ("Translation failed — the model gave no usable answer.", "negative"),
            "skipped": ("This message cannot be translated.", "warning"),
        }
        if status in messages:
            text, kind = messages[status]
            presend.safe_notify(client, text, type=kind)
        elif status.startswith("error"):
            presend.safe_notify(client, f"Translation failed ({status}).", type="negative")
        try:
            _card.refresh()
        except Exception:  # noqa: BLE001 — the page was closed meanwhile
            pass

    @ui.refreshable
    def _card() -> None:
        try:
            tr = store.get_translation(message_id)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            tr = None
        status = str(_value(tr, "status", "") or "")
        if status == "done":
            with ui.card().classes("w-full bb-card bb-translation").style(
                "padding: 12px; gap: 6px; border-left: 3px solid var(--text-link)"
            ):
                with ui.row().classes("w-full items-center no-wrap").style("gap: 8px"):
                    ui.icon("translate", size="19px").style("color: var(--text-link)")
                    lang = str(_value(tr, "source_language", "") or "another language")
                    ui.label(f"English translation, from {lang}").classes("col").style("font-weight: 700")
                    ui.space()
                    theme.badge("AI", "accent")
                    ui.button(icon="refresh", on_click=_run).props(
                        "flat round dense size=sm"
                    ).tooltip("Translate again")
                t_subject = str(_value(tr, "subject", "") or "")
                if t_subject:
                    ui.label(t_subject).style(
                        "font-weight: 700; font-size: 13.5px; overflow-wrap: anywhere"
                    )
                ui.label(str(_value(tr, "body", "") or "")).style(
                    "white-space: pre-wrap; overflow-wrap: anywhere; font-size: 13.5px; "
                    "line-height: 1.5"
                )
                if int(_value(tr, "truncated", 0) or 0):
                    ui.label(
                        "This is a long message: only its first part was translated."
                    ).style("font-size: 12px; color: var(--warning-text)")
                held = not ai_may_read(_value(msg, "screening_status", ""))
                if held:
                    ui.label(
                        "This message is held as suspicious. A clean translation does not "
                        "make it trustworthy: do not open its links or attachments, reply "
                        "with personal details, or pay anything it asks for."
                    ).style("font-size: 12px; color: var(--danger-text); font-weight: 700")
                ui.label(
                    f"Machine translation ({str(_value(tr, 'model', '') or 'AI model')}). It "
                    "can be wrong, and a hostile message can make it say something the "
                    "original does not. Check the original before acting on anything it "
                    "asks. Links stay disabled."
                ).classes("mf-legend")
            return
        if status == "english" or not (status == "failed" or looks_non_english(subject, body)):
            return
        with ui.row().classes("w-full items-center bb-card").style(
            "padding: 8px 12px; gap: 8px"
        ):
            ui.icon("translate", size="19px").style("color: var(--text-secondary)")
            ui.label(
                "Translation failed last time." if status == "failed"
                else "This message does not look like it is in English."
            ).style("font-size: 12.5px; color: var(--text-secondary)")
            ui.space()
            ui.button("Translate", icon="translate", on_click=_run).props(
                "outline dense no-caps color=primary"
            )

    _card()
    return _run


def _empty_pane() -> None:
    with ui.column().classes("w-full items-center q-pa-xl"):
        ui.icon("drafts", size="40px").style("color: var(--text-tertiary)")
        ui.label("Select a message to read").style("font-size: 17px; font-weight: 700")
        ui.label("j and k step through the list. Press ? for every shortcut.").style(
            "color: var(--text-secondary)"
        )


def draft_open_target(store: Any, message_id: int) -> str | None:
    """Where the "Draft ready" chip leads: the mail's own page with its draft
    open in the editor, or None (no ready draft): then the mail opens as usual."""
    try:
        draft = store.ready_draft_for(int(message_id))
    except Exception:  # noqa: BLE001
        return None
    return f"/mail/{int(message_id)}?draft=open" if draft is not None else None


def start_reply_draft(store: Any, settings: object, msg: Any) -> int | None:
    """The draft a person's Reply opens in the editor: the mail's open draft if it
    has one, else a new one addressed to the sender, signed, with the mail quoted.

    The draft belongs to the mail (so the send path checks the source mail,
    threads the reply and binds the recipient) and has no author: it is the
    owner's own text. Nothing is sent from here.
    """
    from .compose import quoted_reply_body

    mid = int(_value(msg, "id"))
    existing = store.latest_draft_for_message(mid)
    if existing is not None and str(existing["state"] or "").upper() in detail_page.EDITABLE:
        return int(existing["id"])
    if existing is not None and str(existing["state"] or "").upper() == "APPROVED":
        # approved but not confirmed sent: a second draft could send the reply twice
        raise RuntimeError(
            "A reply to this mail is being sent or is not confirmed yet. "
            "Look in Sent before writing another."
        )
    recipient = str(_value(msg, "from_addr") or "").strip()
    if not recipient or "@" not in recipient:
        return None
    if bool(_value(msg, "quarantined", 0)) or not ai_may_read(
        _value(msg, "screening_status", "UNSCREENED")
    ):
        return None
    subject = theme.clean_subject(_value(msg, "subject"))
    subject = subject if subject.lower().startswith("re:") else f"Re: {subject}"
    account = store.account_username(_value(msg, "account_id")) or ""
    body = quoted_reply_body(
        str(_value(msg, "from_name") or recipient),
        _value(msg, "received_at"),
        str(_value(msg, "sanitized_text", "") or ""),
    )
    body = append_signature(body, signature_for(settings, account, reply=True) if account else "")
    return int(
        store.create_draft(
            message_id=mid,
            thread_id=str(_value(msg, "thread_id") or f"reply:{mid}"),
            recipient=recipient,
            subject=subject,
            body=body,
            state="DRAFT",
            sender_addr=account or None,
            kind="reply",
        )
    )


def render_detail(
    store: object,
    settings: object,
    message_id: int,
    bridge: object | None = None,
    *,
    open_draft: bool = False,
) -> None:
    from ...triage import actions as A
    from .. import triage_view as TV

    hooks: dict[str, Callable[[], None]] = {}

    def _undo(action_id: int) -> None:
        try:
            n = A.undo(store, action_id)
        except MoveInProgress:
            undo_bar.show("The mail server is moving this mail right now. Try Undo again in a moment.",
                          action_id)
            return
        except Exception as e:  # noqa: BLE001
            ui.notify(f"Undo failed: {e}", type="negative")
            return
        ui.notify("Undone." if n else "This was undone already.", type="positive" if n else "info")
        _refresh()

    def _after_quick(_ids: list[int], res: Any) -> None:
        undo_bar.show(res.message, res.action_id)
        _refresh()

    undo_bar = TV.UndoBar(_undo)
    with ui.column().classes("w-full bb-mail-pane bb-mail-pane--page"):
        _message_reader(
            store, settings, message_id, bridge, full_page=True, open_draft=open_draft,
            hooks=hooks, on_quick=_after_quick,
        )

    def _digest() -> Any:
        m = store.get_message(int(message_id))  # type: ignore[attr-defined]
        tags = store.tags_for([int(message_id)]).get(int(message_id), [])  # type: ignore[attr-defined]
        return None if m is None else (
            tuple(str(_value(m, k, "")) for k in ("triage_state", "archived", "trashed",
                                                    "screening_status", "needs")),
            sorted(str(t["tag"]) for t in tags))

    def _refresh() -> None:
        for name, refresh in list(hooks.items()):
            if name not in ("reply", "leave"):  # actions, not redraws
                refresh()

    # Changed in another tab or window (the list it was opened from, say): the
    # action row and chips follow when the person comes back; the text and any
    # draft being written stay as they are.
    freshness.watch(_digest, _refresh)
