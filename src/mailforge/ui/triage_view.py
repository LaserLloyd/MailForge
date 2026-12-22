"""Inbox building blocks: view tabs, tag chips, rows with one-tap actions,
the selection bar, the Undo bar, and the sandboxed message view.

Wording rule for this screen: every indicator says what it means (the New dot
has a tooltip and a legend line), every button has a word on it, and nothing
is shown twice on a row (one chip per tag; the mailbox once, styled apart).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from html import escape
from typing import Any, Callable
from urllib.parse import urlencode

from nicegui import ui

from ..triage import actions as A
from ..triage import needs as N
from ..triage.tags import MAIN_TAGS, MONEY_TAGS, TAGS

#: Views shown as tabs, in order.
STATE_TABS: list[tuple[str, str, str]] = [
    ("now", "Today", "What needs you now: answers, bills, reminders; then everything new"),
    ("new", "New", "Mail you have not opened yet"),
    ("later", "Later", "Opened, kept for later"),
    ("done", "Done", "Handled"),
    ("archived", "Saved", "Kept out of the inbox, never auto-deleted"),
    ("spam", "Spam", "Filtered or marked spam"),
    ("trash", "Trash", "Deleted; kept for the holding period"),
]
#: Older views, kept under "More".
MORE_VIEWS: list[tuple[str, str]] = [
    ("all", "All inbox mail"),
    ("today", "Received today"),
    ("urgent", "Urgent"),
    ("needs-reply", "Needs reply"),
    ("needs-action", "Needs action"),
    ("drafted", "AI drafted"),
    ("quarantined", "Quarantined"),
    ("review", "Questionable"),
]
TAG_PREFIX = "t:"
LEGEND = (
    "● = New (not opened yet). Opening a message moves it to Later; Done clears it. "
    "Nothing is deleted from the mail server unless you delete it."
)
SEARCH_PLACEHOLDER = "Search all mail: sender, subject, text, attachment names"
SEARCH_HELP = (
    'Words match anywhere. "exact phrase" · from:shop · tag:receipt · has:attachment · '
    "before:2026-12-01 · after:2026-01 · is:later · in:trash (Trash is left out unless asked for). "
    "Tag words (receipt, invoice, tax, 領収書…) also find mail tagged that way."
)


#: Seconds a mail the page opened by itself stays New while it is on screen.
DWELL_S = 3.0
KEYS: list[tuple[str, str]] = [
    ("j  k", "Next, previous mail"),
    ("e", "Done"),
    ("l", "Later"),
    ("b", "Back on a day (remind me)"),
    ("a", "Answer"),
    ("s", "Save"),
    ("n", "Mark new"),
    ("!", "Spam"),
    ("#", "Delete"),
    ("z", "Undo"),
    ("x", "Select"),
    ("/", "Search"),
    ("c", "New mail"),
    ("Esc", "Back to the list"),
]

HISTORY_EVENT = "mf_history"
#: The open mail is a history entry: the browser's Back button (a phone's back gesture)
#: closes it instead of leaving the inbox.
HISTORY_JS = """<script>
(function () {
  if (window.__mfHistory) return;
  window.__mfHistory = true;
  window.addEventListener("popstate", function () {
    var id = parseInt(new URLSearchParams(location.search).get("message_id") || "0", 10) || 0;
    if (location.pathname === "/" || location.pathname === "/mail") {
      if (typeof window.emitEvent === "function") window.emitEvent("%s", id);
    }
  });
})();
</script>""" % HISTORY_EVENT


def remind_label(day: Any) -> str:
    """"Back Fri 26 Dec" for a mail put away until a later day, else ''."""
    try:
        d = date.fromisoformat(str(day))
    except (TypeError, ValueError):
        return ""
    if d <= datetime.now().astimezone().date():
        return ""
    return f"Back {d.strftime('%a')} {d.day} {d.strftime('%b')}"


def reminder_dialog(on_pick: Callable[[str], Any]) -> None:
    """Pick any day for a mail to come back."""
    from ..triage.today import remind_choices

    today = datetime.now().astimezone().date()
    with ui.dialog() as dlg, ui.card().classes("bb-card").style(
            "width: min(360px, 94vw); padding: 18px; gap: 10px"):
        ui.label("Bring it back on").style("font-size: 17px; font-weight: 800")

        def _pick(day: str) -> None:
            dlg.close()
            on_pick(day)

        for label, d in remind_choices(today):
            ui.button(f"{label}, {d.strftime('%a')} {d.day} {d.strftime('%b')}",
                      on_click=lambda x=d.isoformat(): _pick(x)).props(
                "flat no-caps align=left").classes("w-full")
        field = ui.input("Another day", value=(today + timedelta(days=3)).isoformat()).props(
            f'type=date outlined dense min={(today + timedelta(days=1)).isoformat()}').classes("w-full")

        def _own() -> None:
            try:
                d = date.fromisoformat(str(field.value or ""))
            except ValueError:
                ui.notify("Pick a day first.", type="warning")
                return
            if d <= today:
                ui.notify("Pick a day after today.", type="warning")
                return
            _pick(d.isoformat())

        with ui.row().classes("w-full justify-end").style("gap: 8px"):
            ui.button("Cancel", on_click=dlg.close).props("flat no-caps")
            ui.button("Set", on_click=_own).props("unelevated no-caps color=primary")
    dlg.on("hide", dlg.delete)
    dlg.open()


def remind_button(on_pick: Callable[[str], Any], *, current: str = "") -> Any:
    """"Until...": Later, until a day."""
    back = remind_label(current)
    b = ui.button(back or "Until…", icon="event",
                  on_click=lambda: reminder_dialog(on_pick)).props(
        "outline no-caps dense color=none data-remind=1").classes("mf-act")
    b.tooltip("Put it away and bring it back in Today on a day you choose (b)")
    return b


def waiting_row(item: Any, *, on_write: Callable[[int], Any], on_stop: Callable[[int], Any]) -> None:
    """A mail you sent that nobody answered. It is not a received mail: no quick picks."""
    with ui.element("div").classes("bb-row mf-waiting w-full").props(f'data-waiting="{item.sent_id}"').on(
            "click", lambda: ui.navigate.to(f"/sent/sent/{item.sent_id}")):
        with ui.row().classes("w-full items-center no-wrap").style("gap: 6px"):
            ui.label(f"To {item.to}").classes("bb-clip-1").style("font-weight: 650")
            ui.space()
            ui.html(f'<span class="mf-why">{item.days} days</span>')
        ui.label(item.subject or "(no subject)").classes("bb-subject").style(
            "font-size: 13px; color: var(--text-secondary)")
        with ui.row().classes("mf-actions mf-actions--stay").on(
                "click", js_handler="event => event.stopPropagation()"):
            ui.button("Write again", on_click=lambda: on_write(item.sent_id)).props(
                "flat no-caps dense").classes("mf-act")
            ui.button("Stop waiting", on_click=lambda: on_stop(item.sent_id)).props(
                "flat no-caps dense").classes("mf-act")


def tag_chip_class(tag: str) -> str:
    if tag == "spam":
        return "mf-chip mf-chip--spam"
    if tag == "invoice":
        return "mf-chip mf-chip--due"
    if tag in MONEY_TAGS:
        return "mf-chip mf-chip--money"
    return "mf-chip"


def row_chips(tags: list[dict[str, Any]], row: Any, rule_label: str = "") -> list[tuple[str, str, str]]:
    """``(label, css class, tooltip)`` for a row: one chip per tag, never two
    with the same label. Screening states fold into the matching tag."""
    out: dict[str, tuple[str, str, str]] = {}
    for t in tags:
        key = str(t["tag"])
        if key not in TAGS:
            continue
        label = TAGS[key].label
        why = str(t.get("reason") or "")
        src = {"user": "set by you", "sender_rule": "your rule for this sender",
               "model": "suggested by a model"}.get(str(t.get("source")), "found by a rule")
        out.setdefault(label.lower(), (label, tag_chip_class(key), f"{label}: {src}. {why}".strip()))
    status = str(_v(row, "screening_status", "") or "").upper()
    if status in {"SPAM", "POTENTIAL_SPAM"} and "likely spam" not in out:
        out["likely spam"] = ("Likely spam", "mf-chip mf-chip--spam", "Screening flagged this as spam")
    if status == "POTENTIAL_ISSUE":
        out["check first"] = ("Check first", "mf-chip mf-chip--due",
                              "A login, payment or account claim: verify on the real site")
    if int(_v(row, "quarantined", 0) or 0):
        out["quarantined"] = ("Quarantined", "mf-chip mf-chip--spam", "Hidden from every AI")
    if rule_label and rule_label.lower() not in out:
        out[rule_label.lower()] = (rule_label, "mf-chip", "Filed by your sender rule")
    return list(out.values())


def _v(row: Any, name: str, default: Any = None) -> Any:
    try:
        return row[name]
    except (KeyError, IndexError, TypeError):
        return getattr(row, name, default) if not isinstance(row, dict) else row.get(name, default)


def day_label(iso: str | None) -> str:
    try:
        dt = datetime.fromisoformat(str(iso))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        d = dt.astimezone().date()
    except (TypeError, ValueError):
        return ""
    today = datetime.now().astimezone().date()
    delta = (today - d).days
    if delta == 0:
        return "Today"
    if delta == 1:
        return "Yesterday"
    if 0 < delta < 7:
        return d.strftime("%A")
    return d.strftime("%a %d %b %Y")


# --------------------------------------------------------------------------- #
# Tabs
# --------------------------------------------------------------------------- #
def view_tabs(
    *,
    current: str,
    current_tag: str,
    state_counts: dict[str, int],
    tag_totals: dict[str, int],
    found: int,
    url: Callable[..., str],
    legacy_tags: dict[str, str] | None = None,
    agents_changed: int = 0,
    needs_counts: dict[str, int] | None = None,
    current_needs: str = "",
    current_ready: bool = False,
    cap_notes: list[str] | None = None,
) -> None:
    """Views as tabs (New · Later · Done · Saved · Spam · Trash), then what the
    mail needs (Reply · Pay · File · FYI · Junk · Draft ready) with counts, then
    "More filters" for the tags and the older views."""
    with ui.row().classes("w-full items-center mf-tabs").props('role="tablist"'):
        for key, label, hint in STATE_TABS:
            on = current == key and not current_tag
            btn = ui.button(on_click=lambda k=key: ui.navigate.to(url(filter=k, tag=""))).props(
                "flat no-caps dense" + (' aria-selected="true"' if on else "")
            ).classes("mf-tab" + (" mf-tab--on" if on else ""))
            with btn:
                ui.label(label)
                n = state_counts.get(key)
                if n is not None:
                    ui.html(f'<span class="mf-count">{int(n)}</span>')
            btn.tooltip(hint)
        if found:
            on = current == "found"
            with ui.button(on_click=lambda: ui.navigate.to(url(filter="found", tag=""))).props(
                "flat no-caps dense"
            ).classes("mf-tab" + (" mf-tab--on" if on else "")) as b:
                ui.label("Found in Trash")
                ui.html(f'<span class="mf-count">{int(found)}</span>')
            b.tooltip("Receipts and payments found in your provider's Trash: review them")
        if agents_changed:  # only when an agent took mail out of New in the last 7 days
            on = current == "agents"
            with ui.button(on_click=lambda: ui.navigate.to(url(filter="agents", tag=""))).props(
                "flat no-caps dense" + (' aria-selected="true"' if on else "")
            ).classes("mf-tab" + (" mf-tab--on" if on else "")) as b:
                ui.label("Changed by agents")
                ui.html(f'<span class="mf-count">{int(agents_changed)}</span>')
            b.tooltip("Mail an agent moved out of New in the last 7 days, wherever it is now")
        if current == "now":  # already sorted by need: one quiet button leads to the rest
            _more_filters(tag_totals, legacy_tags, url)
    counts = needs_counts or {}
    if current == "now":
        for note in cap_notes or ():
            ui.label(note).classes("mf-capnote")
        return
    with ui.row().classes("w-full items-center mf-tabs").props('data-needs-bar="1"'):
        ui.label("Needs").classes("mf-legend").style("flex-shrink: 0")
        for key in N.NEEDS:
            on = current_needs == key
            with ui.button(
                on_click=lambda k=key, o=on: ui.navigate.to(url(needs="" if o else k, ready="", tag=""))
            ).props("flat no-caps dense" + (' aria-selected="true"' if on else "")).classes(
                "mf-tab" + (" mf-tab--on" if on else "")
            ).props(f'data-needs="{key}"') as b:
                ui.label(N.LABELS[key])
                ui.html(f'<span class="mf-count">{int(counts.get(key, 0))}</span>')
            b.tooltip(N.HINTS[key])
        with ui.button(
            on_click=lambda o=current_ready: ui.navigate.to(url(ready="" if o else "1", needs="", tag=""))
        ).props("flat no-caps dense" + (' aria-selected="true"' if current_ready else "")).classes(
            "mf-tab" + (" mf-tab--on" if current_ready else "")
        ).props('data-needs="ready"') as b:
            ui.label("Draft ready")
            ui.html(f'<span class="mf-count">{int(counts.get("ready", 0))}</span>')
        b.tooltip("Mail with a reply already drafted for you; open it to edit and send")
        _more_filters(tag_totals, legacy_tags, url)
    for note in cap_notes or ():
        ui.label(note).classes("mf-capnote")
    if current in {"new", "later", "done"}:
        ui.label(LEGEND).classes("mf-legend mf-wide-only")


def sync_banner() -> None:
    """Above the list, only while a mailbox is in trouble: which one, since when, why, and
    what happens next. "Nothing new" must never mean "nothing was fetched"."""
    from ..mail import problems
    from ..mail.sync_state import human_age, registry

    shown: dict[str, Any] = {"key": None}

    @ui.refreshable
    def _band() -> None:
        import time

        failing = [a for a in registry.snapshot() if a.last_error]
        shown["key"] = _key()
        if not failing:
            return
        by: dict[str, list[Any]] = {}
        for a in failing:
            by.setdefault(problems.explain(a.last_error).kind, []).append(a)
        with ui.column().classes("w-full mf-trouble").props('role="status" data-trouble="1"').style("gap: 4px"):
            for accts in by.values():
                p = problems.explain(accts[0].last_error)
                ages = [a.age(time.time()) for a in accts]
                last = "not checked since MailForge started" if any(x is None for x in ages) \
                    else f"last checked {human_age(max(ages))}"
                with ui.row().classes("w-full items-center").style("gap: 10px"):
                    ui.icon("cloud_off" if not p.credential else "key_off", size="20px")
                    ui.label(f"{', '.join(a.account for a in accts)}: {p.what}, {last}. {p.next}").classes(
                        "col").style("min-width: 200px; font-size: 13px")
                    if p.credential:
                        ui.button("Open Keys", on_click=lambda: ui.navigate.to("/settings/keys")).props(
                            "outline no-caps dense").classes("mf-act")
                    ui.button("Try now", on_click=lambda xs=accts: [registry.request_refresh(a.account) for a in xs]
                              ).props("outline no-caps dense").classes("mf-act")

    def _key() -> tuple[Any, ...]:
        return tuple((a.account, problems.explain(a.last_error).kind) for a in registry.snapshot() if a.last_error)

    _band()
    ui.timer(3.0, lambda: _band.refresh() if _key() != shown["key"] else None)


def _more_filters(tag_totals: dict[str, int], legacy_tags: dict[str, str] | None,
                  url: Callable[..., str]) -> None:
    with ui.button("More filters", icon="expand_more").props("flat no-caps dense").classes("mf-tab"):
        with ui.menu():
            for key in MAIN_TAGS:
                n = int(tag_totals.get(key, 0))
                ui.menu_item(f"{TAGS[key].label} ({n})", on_click=lambda k=key: ui.navigate.to(
                    url(tag=TAG_PREFIX + k, filter="all", needs="", ready="")))
            for key, tag in TAGS.items():
                if key in MAIN_TAGS:
                    continue
                n = int(tag_totals.get(key, 0))
                ui.menu_item(f"{tag.label} ({n})", on_click=lambda k=key: ui.navigate.to(
                    url(tag=TAG_PREFIX + k, filter="all", needs="", ready="")))
            ui.separator()
            for key, label in (legacy_tags or {}).items():
                ui.menu_item(label, on_click=lambda k=key: ui.navigate.to(url(tag=k, filter="all")))
            for key, label in MORE_VIEWS:
                ui.menu_item(label, on_click=lambda k=key: ui.navigate.to(url(filter=k, tag="")))


# --------------------------------------------------------------------------- #
# Rows
# --------------------------------------------------------------------------- #
def row_actions_for(row: Any, tags: list[dict[str, Any]], view: str, picks: list[str]) -> list[str]:
    """Which one-tap actions a row gets, in order."""
    status = str(_v(row, "screening_status", "") or "").upper()
    tagset = {str(t["tag"]) for t in tags}
    if view == "found":
        return ["restore", "leave"]
    if view == "trash":
        return []
    out: list[str] = []
    spammy = status in {"SPAM", "POTENTIAL_SPAM"} or "spam" in tagset
    for p in picks:
        if p == "file" and not ({"receipt", "payment"} & tagset):
            continue
        if p == "spam" and status == "SPAM":
            continue
        if p == "later" and (_v(row, "triage_state") == "later" or view == "later"):
            continue
        if p == "done" and _v(row, "triage_state") == "done":
            continue
        if p == "archive" and int(_v(row, "archived", 0) or 0):
            continue
        out.append(p)
    if spammy:
        out = ["notspam"] + [p for p in out if p != "notspam"]
    if {"receipt", "payment"} & tagset and "file" not in out:
        out.append("file")
    return out


def action_button(action: str, on_click: Callable[[], Any], *, quiet: bool = False) -> Any:
    """``quiet``: a plain word on a list row. Else a tonal button with its icon; only Done
    is filled, so one action leads."""
    label, icon, hint = A.ACTIONS[action]
    if quiet:
        b = ui.button(label, on_click=on_click).props(f"flat no-caps dense color=none data-act={action}")
    else:
        # No Quasar colour on the outline ones: its text classes are !important inside a cascade
        # layer, which no app rule can override, and its "negative" is a fill tone (pale on Paper).
        style = "unelevated color=primary" if action == "done" else "outline color=none"
        b = ui.button(label, icon=icon, on_click=on_click).props(
            f"{style} no-caps dense data-act={action}")
    b.classes("mf-act")
    b.tooltip(hint)
    return b


def mail_row(
    row: Any,
    tags: list[dict[str, Any]],
    *,
    href: str,
    selected: bool,
    show_account: bool,
    actions: list[str],
    on_action: Callable[[str, int], Any],
    on_select: Callable[[int, bool], None] | None,
    on_intent: Callable[[int, bool], None] | None,
    snippet_html: str = "",
    rule_label: str = "",
    time_text: str = "",
    copy_address: Callable[..., Any] | None = None,
    agent_label: str = "",
    needs: tuple[str, str, float, str] | None = None,
    line: str = "",
    draft_ready: bool = False,
    place: str = "",
    on_open: Callable[[int], Any] | None = None,
    why: Any = None,
    remind_text: str = "",
) -> tuple[Any, Any, Any]:
    """One message row. Returns ``(row element, checkbox, dot)``.

    ``needs`` = (label key, source, confidence, reason); ``line`` is the one
    "why" line under the subject; ``draft_ready`` adds the Draft ready chip that
    opens the mail straight into its draft; ``place`` ("In Trash", "Saved") says
    where the mail is now, in views that span every place (search).

    ``on_open(id)`` opens the mail in place (else the row is a page load); ``why`` is
    the Today view's reason (:class:`mailforge.triage.today.Need`); ``remind_text``
    says when a mail put away comes back."""
    mid = int(_v(row, "id"))
    is_new = _v(row, "triage_state") == "new"
    with ui.element("div").classes("bb-row w-full" + (" bb-row--selected" if selected else "")).on(
        "click", lambda: on_open(mid) if on_open is not None else ui.navigate.to(href)
    ).props(f'data-mid="{mid}"') as el:
        with ui.row().classes("w-full items-start no-wrap").style("gap: 9px"):
            box = None
            if on_select is not None:
                box = ui.checkbox(value=False, on_change=lambda e: on_select(mid, bool(e.value))).props(
                    'dense aria-label="Select"').style("margin: -5px -3px 0 -5px; flex-shrink: 0")
                box.on("click", js_handler="event => event.stopPropagation()")
                if on_intent is not None:
                    box.on("mousedown", lambda e: on_intent(mid, _shift(e)), ["shiftKey"])
                box.tooltip("Select (shift-click for a range)")
            dot = ui.element("div").classes("mf-dot" + ("" if is_new else " mf-dot--off"))
            dot.tooltip("New: you have not opened it yet" if is_new else "")
            with ui.column().classes("col").style("gap: 2px; min-width: 0"):
                with ui.row().classes("w-full items-center no-wrap").style("gap: 6px"):
                    sender = str(_v(row, "from_name") or _v(row, "from_addr") or "(unknown sender)")
                    if copy_address is not None:
                        copy_address(_v(row, "from_addr"), sender, classes="bb-clip-1",
                                     style="font-weight: 800" if is_new else "font-weight: 600")
                    else:
                        ui.label(sender).classes("bb-clip-1")
                    ui.space()
                    if int(_v(row, "has_attachments", 0) or 0):
                        ui.icon("attach_file", size="15px").props('aria-label="Has attachments"').style(
                            "color: var(--text-tertiary); flex-shrink: 0").tooltip("Has attachments")
                    if why is not None:
                        ui.html(f'<span class="mf-why{" mf-why--late" if why.late else ""}" '
                                f'data-why="{why.section}">{escape(why.why)}</span>')
                    ui.label(time_text).classes("mf-time")
                ui.label(" ".join(str(_v(row, "subject") or "(no subject)").split())).classes(
                    "bb-subject").style(("font-weight: 700; " if is_new else "")
                                        + "font-size: 13px; color: var(--text-secondary)")
                if not int(_v(row, "quarantined", 0) or 0):
                    if snippet_html:
                        ui.html(f'<div class="mf-preview mf-snip">{snippet_html}</div>')
                    elif line:
                        ui.label(line).classes("mf-line").props('data-row-line="1"')
                    else:
                        text = str(_v(row, "preview") or "")
                        if text:
                            ui.label(text).classes("mf-preview")
                elif line:
                    ui.label(line).classes("mf-line").props('data-row-line="1"')
                with ui.row().classes("items-center").style("gap: 4px; flex-wrap: wrap"):
                    if place:
                        ui.html(f'<span class="mf-chip mf-chip--place" data-place="{escape(place)}" '
                                f'title="Where this mail is now">{escape(place)}</span>')
                    if remind_text:
                        ui.html(f'<span class="mf-chip mf-chip--back" data-back="1" title="Put away until '
                                f'then">{escape(remind_text)}</span>')
                    if show_account:
                        ui.html(
                            '<span class="mf-acct" title="Mailbox it arrived in">'
                            f'@ {escape(str(_v(row, "account_name") or ""))}</span>')
                    if needs is not None and why is None:  # Today's reason says it already
                        key, source, conf, needs_why = needs
                        tip = f"{N.LABELS[key]}: {N.HINTS[key]} ({N.source_text(source, conf)}). {needs_why}".strip()
                        ui.html(f'<span class="mf-chip mf-needs mf-needs--{key}" data-needs-chip="{key}" '
                                f'title="{escape(tip)}">{escape(N.LABELS[key])}</span>')
                    if draft_ready:
                        # a real link; the row's own click must not also fire (the page
                        # sanitiser drops inline handlers, so the stop is a client-side handler)
                        link = ui.link("Draft ready", f"/mail/{mid}?draft=open").classes(
                            "mf-chip mf-chip--draft").props('data-draft-ready="1"')
                        link.on("click", js_handler="event => event.stopPropagation()")
                        link.tooltip("A reply is drafted for you: open it to edit and send")
                    for label, cls, tip in row_chips(tags, row, rule_label):
                        if needs is not None and needs[0] == "pay" and label == TAGS["invoice"].label:
                            continue  # the Pay chip says it already
                        if why is not None and label in {TAGS["personal"].label, TAGS["compliance"].label}:
                            continue
                        ui.html(f'<span class="{cls}" title="{escape(tip)}">{escape(label)}</span>')
                    if agent_label:
                        ui.html(f'<span class="mf-chip mf-chip--agent" data-agent-chip="1" '
                                f'title="An agent changed this mail in the last 7 days. Open it to see '
                                f'what and to undo.">{escape(agent_label)}</span>')
                if actions:
                    with ui.row().classes("mf-actions").on(
                        "click", js_handler="event => event.stopPropagation()"
                    ):
                        for act in actions:
                            action_button(act, lambda a=act: on_action(a, mid), quiet=True)
    return el, box, dot


def _shift(event: Any) -> bool:
    args = getattr(event, "args", None)
    if isinstance(args, list):
        args = args[0] if args else None
    return bool(isinstance(args, dict) and args.get("shiftKey"))


# --------------------------------------------------------------------------- #
# Undo bar
# --------------------------------------------------------------------------- #
class UndoBar:
    """A bar at the bottom: what just happened, and an Undo button for
    :data:`mailforge.triage.actions.UNDO_SECONDS` seconds."""

    def __init__(self, on_undo: Callable[[int], Any]) -> None:
        self.on_undo = on_undo
        self.action_id = 0
        self._timer: Any = None
        with ui.row().classes("mf-undo items-center").props(
            'role="status" aria-live="polite"') as self.el:
            self.label = ui.label("").style("font-size: 13px; flex: 1 1 auto; min-width: 0")
            ui.button("Undo", icon="undo", on_click=self._undo).props(
                "unelevated no-caps dense color=primary").classes("mf-act")
            ui.button(icon="close", on_click=self.hide).props("flat round dense").tooltip("Dismiss")
        self.el.set_visibility(False)

    def show(self, text: str, action_id: int) -> None:
        self.action_id = int(action_id)
        self.label.set_text(text)
        self.el.set_visibility(True)
        if self._timer is not None:
            self._timer.cancel()
        self._timer = ui.timer(A.UNDO_SECONDS, self.hide, once=True)

    def hide(self) -> None:
        # The offer ends with the bar (the z key too): after it a queued move may run.
        self.action_id = 0
        self.el.set_visibility(False)

    def _undo(self) -> None:
        aid = self.action_id
        self.hide()
        if aid:
            self.on_undo(aid)


# --------------------------------------------------------------------------- #
# The message itself
# --------------------------------------------------------------------------- #
def message_body(
    store: Any,
    msg: Any,
    *,
    render_text: Callable[[], None],
    links: list[Any],
    risky: bool,
    on_links_revealed: Callable[[], None],
) -> None:
    """Formatted (the mail's own HTML in a sandboxed frame) or Text.

    The frame gets a ``srcdoc`` built by :func:`mailforge.mail.html_render.
    display_document`: allowlist-sanitised HTML, no scripts or forms, no
    external CSS/fonts, a CSP meta, and ``sandbox`` without ``allow-scripts``
    or ``allow-same-origin``. Remote images are held until you ask (this mail
    or always for this sender); links are inert until you accept the warning.
    """
    from ..mail import html_render as H
    from . import links as links_ui

    raw = _v(msg, "raw_html")
    sender = str(_v(msg, "from_addr") or "").strip().lower()
    try:
        always = bool(store.images_allowed(sender)) if sender else False
    except Exception:  # noqa: BLE001
        always = False
    state = {"mode": "formatted" if raw else "text", "images": always, "links": False}

    @ui.refreshable
    def _view() -> None:
        if state["mode"] == "formatted" and raw:
            doc, blocked = H.display_document(raw, allow_images=state["images"],
                                              show_links=state["links"])
            with ui.row().classes("w-full items-center").style("gap: 6px; flex-wrap: wrap"):
                if blocked and not state["images"]:
                    ui.label(f"{blocked} remote image(s) held back (they can tell the sender you "
                             "opened the mail).").classes("mf-legend")
                    ui.button("Show images", icon="image",
                              on_click=lambda: _images(False)).props(
                        "unelevated no-caps dense color=primary").classes("mf-act")
                    if sender:
                        ui.button("Always for this sender", icon="verified_user",
                                  on_click=lambda: _images(True)).props(
                            "flat no-caps dense").classes("mf-act")
                elif state["images"] and always and sender:
                    ui.button("Stop showing images from this sender", icon="hide_image",
                              on_click=_no_images).props("flat no-caps dense").classes("mf-act")
            if links and not state["links"]:
                dialog = links_ui.warning_dialog(links, risky=risky, on_confirm=_links_ok)
                ui.button(f"Show links ({len(links)})", icon="link", on_click=dialog.open).props(
                    "outline no-caps dense")
            frame = ui.element("iframe").classes("mf-frame").props(
                f'sandbox="{H.frame_sandbox(state["links"])}" referrerpolicy="no-referrer" '
                'title="Message (formatted, sandboxed)"')
            frame._props["srcdoc"] = doc
            frame.update()
        else:
            render_text()

    def _images(remember: bool) -> None:
        nonlocal always
        state["images"] = True
        if remember and sender:
            try:
                store.set_images_allowed(sender, True)
                always = True
            except Exception:  # noqa: BLE001
                pass
        _view.refresh()

    def _no_images() -> None:
        nonlocal always
        try:
            store.set_images_allowed(sender, False)
        except Exception:  # noqa: BLE001
            pass
        always = False
        state["images"] = False
        _view.refresh()

    def _mode(m: str) -> None:
        state["mode"] = m
        _view.refresh()

    def _links_ok() -> None:
        state["links"] = True
        on_links_revealed()
        _view.refresh()

    with ui.card().classes("w-full bb-card bb-reader-card").style("padding: 12px; gap: 8px"):
        if raw:
            with ui.row().classes("w-full items-center").style("gap: 6px"):
                ui.toggle({"formatted": "Formatted", "text": "Text"}, value=state["mode"],
                          on_change=lambda e: _mode(str(e.value))).props("dense no-caps")
        _view()
        ui.label(
            "Formatted shows the sender's layout in a locked frame: no scripts, no forms, "
            "remote images only if you allow them. Text shows the words only."
            if raw else "Text only: scripts, remote images and active content are never loaded."
        ).classes("mf-legend")
