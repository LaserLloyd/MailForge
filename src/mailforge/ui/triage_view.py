"""Inbox building blocks: view tabs, tag chips, rows with one-tap actions,
the selection bar, the Undo bar, and the sandboxed message view.

Wording rule for this screen: every indicator says what it means (the New dot
has a tooltip and a legend line), every button has a word on it, and nothing
is shown twice on a row (one chip per tag; the mailbox once, styled apart).
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from html import escape
from typing import Any, Callable
from urllib.parse import urlencode

from nicegui import ui

from ..triage import actions as A
from ..triage import needs as N
from ..triage import today
from ..triage.tags import MAIN_TAGS, MONEY_TAGS, TAGS

log = logging.getLogger(__name__)

#: Views shown as tabs, in order. Saved and Spam are places of their own in the menu;
#: Trash and the spam list are under Filter, so no place is shown twice.
STATE_TABS: list[tuple[str, str, str]] = [
    ("now", "Today", "What needs you now: answers, bills, reminders; then everything new"),
    ("new", "New", "Mail you have not opened yet"),
    ("later", "Later", "Opened, kept for later"),
    ("done", "Done", "Handled"),
]
#: Places outside the inbox, under Filter.
PLACES: list[tuple[str, str, str]] = [
    ("trash", "Trash", "Deleted; kept for the holding period"),
    ("spam", "Spam list", "Filtered or marked spam, as a list you can select from"),
]
#: Narrower views of the inbox, under Filter.
MORE_VIEWS: list[tuple[str, str]] = [
    ("all", "All inbox mail"),
    ("starred", "Starred"),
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
    "The dot marks new mail. Opening a mail moves it to Later; Done clears it. "
    "Nothing is deleted from the mail server unless you delete it."
)
SEARCH_PLACEHOLDER = "Search all mail"
SEARCH_HELP = (
    "Looks in the sender, subject, text and attachment names. "
    'Words match anywhere. "exact phrase" · from:shop · tag:receipt · has:attachment · '
    "before:2026-12-01 · after:2026-01 · is:later · is:starred · in:trash (Trash is left out unless asked for). "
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
    ("?", "This list"),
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


def password_row_id(mailbox: str) -> str:
    """The Password row of one mailbox in Settings, Mailboxes (its page builds the same id)."""
    return f"mb-{mailbox}-password".replace(" ", "-")


# --------------------------------------------------------------------------- #
# Tabs
# --------------------------------------------------------------------------- #
def _tab(label: str, count: int | None, on: bool, to: str, hint: str, *,
         mark: tuple[str, str] | None = None) -> Any:
    with ui.button(on_click=lambda: ui.navigate.to(to)).props(
        "flat no-caps dense" + (' aria-current="true"' if on else "")
    ).classes("mf-tab" + (" mf-tab--on" if on else "")) as b:
        if mark:
            b._props[mark[0]] = mark[1]  # set as a value: a tag's name can come from a mail
        ui.label(label)
        if count is not None:
            ui.html(f'<span class="mf-count">{int(count)}</span>')
    if hint:
        b.tooltip(hint)
    return b


def tab_row(name: str, options: list[tuple[str, str]], current: str, url: Callable[[str], str],
            counts: dict[str, int] | None = None) -> None:
    """The same quiet tabs as the inbox's, for another page's views: each is an address."""
    row = ui.row().classes("items-center mf-tabs").props("role=group")
    row._props["aria-label"] = name
    with row:
        for key, label in options:
            _tab(label, (counts or {}).get(key), current == key, url(key), "")


def draft_count(store: Any, account: str) -> int | None:
    """None when they cannot be read: the tab then stands without a number."""
    try:
        return int(store.open_draft_counts(account)["all"])
    except Exception as e:  # noqa: BLE001
        log.warning("could not count drafts: %s", type(e).__name__)
        return None


def _box_tabs(current: str, account: str, drafts: int | None) -> None:
    """Drafts and Sent, beside the views of the inbox and one press away from them."""
    where = "?" + urlencode({"account": account}) if account else ""
    ui.element("div").classes("mf-tabs__break")  # a phone has room for them on a second line
    _tab("Drafts", drafts, current == "drafts", "/drafts" + where,
         "Mail you or an agent started and has not been sent")
    _tab("Sent", None, current == "sent", "/sent" + where, "What went out, also from other programs")


def box_bar(store: Any, settings: object, *, current: str, account: str, q: str, search: str,
            go: Callable[..., None]) -> str:
    """The inbox's top bar for Drafts and Sent: New mail, the same tabs, the search of this
    page and the mailbox. ``go(q=..)``, ``go(account=..)`` load the page again; returns the
    mailbox really chosen ("" is all of them)."""
    from .pages.mail import account_select_options

    names = [a.name for a in getattr(settings, "imap_accounts", []) or []]
    options, account = account_select_options(
        names, account, [str(r["name"]) for r in store.list_accounts(kind="imap")])
    where = {"account": account} if account else {}
    counts = store.state_counts(account or None)
    due = today.collect(store, account or None)
    counts["now"] = len(due.needs) + len(due.waiting)
    with ui.element("div").classes("w-full mf-topbar"):
        ui.button("New mail", icon="edit", on_click=lambda: ui.navigate.to("/compose")).props(
            'unelevated no-caps color=primary aria-label="New mail"').classes("mf-compose")
        with ui.element("div").classes("mf-topbar__views"):
            with ui.row().classes("items-center mf-tabs").props('role="group" aria-label="Views"'):
                for key, label, hint in STATE_TABS:
                    _tab(label, counts.get(key), False, "/mail?" + urlencode({"filter": key, **where}), hint)
                _box_tabs(current, account, draft_count(store, account))
        field = ui.input(placeholder=search, value=q).props("dense outlined clearable").classes("mf-search")
        field._props["aria-label"] = search
        field.on("keydown.enter", lambda: go(q=str(field.value or "").strip()))
        field.on("clear", lambda: go(q=""))
        with field.add_slot("prepend"):
            ui.button(icon="search", on_click=lambda: go(q=str(field.value or "").strip())).props(
                'flat round dense size=sm color=none aria-label="Search"').tooltip("Search (Enter)")
        if len(options) > 2 or account:
            ui.select(options, value=account, on_change=lambda e: go(account=str(e.value or ""))).props(
                'dense outlined aria-label="Mailbox"').classes("mf-boxpick")
    return account


def search_line(found: int, where: str, *, clear: str, everywhere: str, account: str) -> None:
    """What a search in Drafts or Sent found, the way out of it, and the same words in all mail."""
    with ui.row().classes("w-full items-center").style("gap: 8px"):
        ui.label(f"{found} result{'s' if found != 1 else ''} {where}").style(
            "font-size: 12.5px; color: var(--text-secondary)")
        ui.link("Search received mail", "/mail?" + urlencode(
            {"q": everywhere, **({"account": account} if account else {})})).style("font-size: 12.5px")
        ui.space()
        ui.button("Clear search", icon="close", on_click=lambda: ui.navigate.to(clear)).props("flat no-caps dense")


def load_failed(what: str, error: Exception, again: Callable[[], None]) -> None:
    with ui.column().classes("w-full items-start").style("gap: 8px").props("data-testid=load-failed"):
        ui.label(f"{what} could not be loaded: {error}. Nothing was changed.").style(
            "color: var(--danger-text); overflow-wrap: anywhere")
        ui.button("Try again", on_click=again).props("outline no-caps color=primary")


def view_tabs(
    *,
    account: str = "",
    drafts: int | None = None,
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
    mailboxes: Callable[[], None] | None = None,
) -> None:
    """One row: the views (Today, New, Later, Done) as tabs, then one Filter button that
    holds everything that narrows the list. What is narrowed now stands beside the tabs
    as a chip with a cross, so a short list never looks like an empty inbox.
    ``mailboxes`` draws the mailbox picker inside Filter (a phone has no room beside it)."""
    chips = active_filters(current, current_tag, current_needs, current_ready, legacy_tags, url)
    with ui.row().classes("items-center mf-viewbar"):
        with ui.row().classes("items-center mf-tabs").props('role="group" aria-label="Views"'):
            for key, label, hint in STATE_TABS:
                _tab(label, state_counts.get(key), current == key and not current_tag,
                     url(filter=key, tag="", needs="", ready=""), hint)
            _box_tabs("", account, drafts)
            if found:
                _tab("Found in Trash", found, current == "found", url(filter="found", tag=""),
                     "Receipts and payments found in your provider's Trash: review them")
            if agents_changed:  # only when an agent took mail out of New in the last 7 days
                _tab("Changed by agents", agents_changed, current == "agents", url(filter="agents", tag=""),
                     "Mail an agent moved out of New in the last 7 days, wherever it is now")
        _filter_button(tag_totals, legacy_tags, url, needs_counts or {}, current, current_tag,
                       current_needs, current_ready, len(chips), mailboxes)
    if chips:
        with ui.row().classes("w-full items-center mf-active").props('data-active-filters="1"'):
            ui.label("Showing only").classes("mf-legend")
            for label, target in chips:
                with ui.button(on_click=lambda t=target: ui.navigate.to(t)).props(
                        "flat no-caps dense").classes("mf-tab mf-tab--on") as chip:
                    # a value, never inside a props string: a tag's name can come from a mail
                    chip._props["aria-label"] = f"Remove the filter {label}"
                    ui.label(label)
                    ui.icon("close", size="15px").style("margin-left: 6px")
    for note in cap_notes or ():
        ui.label(note).classes("mf-capnote")


def active_filters(current: str, tag: str, needs: str, ready: bool, legacy_tags: dict[str, str] | None,
                   url: Callable[..., str]) -> list[tuple[str, str]]:
    """``(words, address without it)`` for every filter that narrows the list now."""
    out: list[tuple[str, str]] = []
    if needs in N.LABELS:
        out.append((f"Needs: {N.LABELS[needs]}", url(needs="")))
    if ready:
        out.append(("Draft ready", url(ready="")))
    if tag:
        key = tag.removeprefix(TAG_PREFIX)
        words = (TAGS[key].label if tag.startswith(TAG_PREFIX) and key in TAGS
                 else (legacy_tags or {}).get(tag) or tag.split(":", 1)[-1].replace("_", " ").capitalize())
        out.append((f"Tag: {words}", url(tag="", filter="now")))
    elif current in dict(MORE_VIEWS):
        out.append((dict(MORE_VIEWS)[current], url(filter="now")))
    else:
        out += [(label, url(filter="now")) for key, label, _h in PLACES if key == current]
    return out


def _filter_button(tag_totals: dict[str, int], legacy_tags: dict[str, str] | None, url: Callable[..., str],
                   needs_counts: dict[str, int], current: str, tag: str, needs: str, ready: bool,
                   active: int, mailboxes: Callable[[], None] | None) -> None:
    with ui.button("Filter", icon="tune").props(
            'flat no-caps dense aria-haspopup="true" data-filter="1"').classes(
            "mf-tab mf-filter" + (" mf-tab--on" if active else "")):
        with ui.menu().props('max-width="min(440px, 96vw)" max-height="78vh"').classes("mf-panel"):
            with ui.column().classes("mf-panel__body"):
                if mailboxes is not None:
                    with ui.column().classes("w-full mf-panel__group mf-phone-block"):
                        ui.label("Mailbox").classes("mf-panel__title")
                        mailboxes()
                with ui.column().classes("w-full mf-panel__group"):
                    ui.label("What it needs").classes("mf-panel__title")
                    with ui.row().classes("mf-panel__chips").props('data-needs-bar="1"'):
                        for key in N.NEEDS:
                            on = needs == key
                            _tab(N.LABELS[key], int(needs_counts.get(key, 0)), on,
                                 url(needs="" if on else key, ready="", tag=""), N.HINTS[key],
                                 mark=("data-needs", key))
                        _tab("Draft ready", int(needs_counts.get("ready", 0)), ready,
                             url(ready="" if ready else "1", needs="", tag=""),
                             "Mail with a reply already drafted for you; open it to edit and send",
                             mark=("data-needs", "ready"))
                with ui.column().classes("w-full mf-panel__group"):
                    ui.label("Tag").classes("mf-panel__title")
                    with ui.row().classes("mf-panel__chips"):
                        for key in [*MAIN_TAGS, *(k for k in TAGS if k not in MAIN_TAGS)]:
                            _tab(TAGS[key].label, int(tag_totals.get(key, 0)), tag == TAG_PREFIX + key,
                                 url(tag=TAG_PREFIX + key, filter="all", needs="", ready=""), "",
                                 mark=("data-tag", key))
                        for key, label in (legacy_tags or {}).items():
                            _tab(label, None, tag == key, url(tag=key, filter="all"), "",
                                 mark=("data-tag", key))
                with ui.column().classes("w-full mf-panel__group"):
                    ui.label("Other views").classes("mf-panel__title")
                    with ui.row().classes("mf-panel__chips"):
                        for key, label in MORE_VIEWS:
                            _tab(label, None, current == key and not tag, url(filter=key, tag=""), "",
                                 mark=("data-view", key))
                        for key, label, hint in PLACES:
                            _tab(label, None, current == key and not tag, url(filter=key, tag=""), hint,
                                 mark=("data-view", key))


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
                        ui.button("Change the password", on_click=lambda xs=accts: ui.navigate.to(
                            "/settings/mailboxes" + (f"#{password_row_id(xs[0].account)}" if len(xs) == 1 else ""))).props(
                            "outline no-caps dense").classes("mf-act")
                    ui.button("Try now", on_click=lambda xs=accts: [registry.request_refresh(a.account) for a in xs]
                              ).props("outline no-caps dense").classes("mf-act")

    def _key() -> tuple[Any, ...]:
        return tuple((a.account, problems.explain(a.last_error).kind) for a in registry.snapshot() if a.last_error)

    _band()
    ui.timer(3.0, lambda: _band.refresh() if _key() != shown["key"] else None)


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


def action_button(action: str, on_click: Callable[[], Any], *, quiet: bool = False, lead: bool = True) -> Any:
    """``quiet``: a plain word on a list row. Else a tonal button with its icon; only Done
    is filled, so one action leads (``lead=False``: another button on the page does)."""
    label, icon, hint = A.ACTIONS[action]
    if quiet:
        b = ui.button(label, on_click=on_click).props(f"flat no-caps dense color=none data-act={action}")
    else:
        # No Quasar colour on the outline ones: its text classes are !important inside a cascade
        # layer, which no app rule can override, and its "negative" is a fill tone (pale on Paper).
        style = "unelevated color=primary" if action == "done" and lead else "outline color=none"
        b = ui.button(label, icon=icon, on_click=on_click).props(
            f"{style} no-caps dense data-act={action}")
    b.classes("mf-act")
    b.tooltip(hint)
    return b


#: The key that does the same, shown at the end of a menu entry.
ACTION_KEYS = {"done": "e", "later": "l", "archive": "s", "spam": "!", "delete": "#", "new": "n", "reply": "a",
               "remind": "b"}


def menu_entry(label: str, icon: str, on_click: Callable[[], Any], *, act: str = "", hint: str = "",
               danger: bool = False, disabled: bool = False, testid: str = "", classes: str = "") -> Any:
    """One line of a More menu: icon, words, and the key that does the same."""
    item = ui.menu_item(on_click=on_click).classes(
        f"mf-entry {classes}" + (" mf-entry--danger" if danger else ""))
    if act:
        item.props(f"data-act={act}")
    if testid:
        item.props(f"data-testid={testid}")
    if disabled:
        item.props("disable")
    item._props["aria-label"] = label
    with item:
        ui.icon(icon, size="20px")
        with ui.column().classes("mf-entry__text"):
            ui.label(label)
            if hint:
                ui.label(hint).classes("mf-legend")
        if act in ACTION_KEYS:
            ui.html(f'<kbd class="mf-key">{escape(ACTION_KEYS[act])}</kbd>').classes("mf-wide-only")
    return item


def action_entry(action: str, on_click: Callable[[], Any]) -> Any:
    label, icon, hint = A.ACTIONS[action]
    return menu_entry(label, icon, on_click, act=action, danger=action in {"spam", "delete", "leave"})


def row_more(rest: list[str], on_action: Callable[[str], Any], on_remind: Callable[[], Any] | None) -> Any:
    """The More button on a row. Its menu is drawn when it is opened: a list of 300 mails
    must not carry 300 menus."""
    button = ui.button(icon="more_vert").props(
        'flat no-caps dense color=none aria-label="More" aria-haspopup="true" data-act=more').classes(
        "mf-act mf-more")
    button.tooltip("More")

    def _open() -> None:
        with button:
            menu = ui.menu().props("no-parent-event").classes("mf-menu")
            with menu:
                for act in rest:
                    action_entry(act, lambda a=act: on_action(a))
                if on_remind is not None:
                    menu_entry("Until…", "event", on_remind, act="remind")
        menu.on("hide", lambda: None if menu.is_deleted else menu.delete())
        menu.open()

    button.on_click(_open)
    return button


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
    more: list[str] | None = None,
    on_remind: Callable[[int], Any] | None = None,
) -> tuple[Any, Any, Any]:
    """One message row. Returns ``(row element, checkbox, dot)``.

    ``needs`` = (label key, source, confidence, reason); ``line`` is the one
    "why" line under the subject; ``draft_ready`` adds the Draft ready chip that
    opens the mail straight into its draft; ``place`` ("In Trash", "Saved") says
    where the mail is now, in views that span every place (search).

    ``on_open(id)`` opens the mail in place (else the row is a page load); ``why`` is
    the Today view's reason (:class:`mailforge.triage.today.Need`); ``remind_text``
    says when a mail put away comes back. ``actions`` show on the row under a mouse; a
    phone shows the first one and More, whose menu holds ``more``."""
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
                    if int(_v(row, "starred", 0) or 0):
                        ui.icon("star", size="16px").props('aria-label="Starred"').style(
                            "color: var(--text-link); flex-shrink: 0").tooltip("Starred")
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
                with ui.row().classes("items-center mf-rowchips").style("gap: 4px; flex-wrap: wrap"):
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
                        lead = "done" if "done" in actions else actions[0]
                        for act in actions:
                            b = action_button(act, lambda a=act: on_action(a, mid), quiet=True)
                            if act == lead:
                                b.classes("mf-lead")
                        if more:
                            row_more([a for a in more if a != lead], lambda a: on_action(a, mid),
                                     (lambda: on_remind(mid)) if on_remind is not None else None)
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
def formatted_warning_links(stored: list[Any], html_links: list[tuple[str, str]]) -> list[Any]:
    """Warning entries for the Formatted view, built from the HTML links that
    will be turned on. A host the stored (plain-text) list does not have is marked."""
    from . import links as links_ui

    stored_hosts = {str(getattr(link, "host", "") or "").lower() for link in stored}
    out: list[Any] = []
    for target, text in html_links:
        # a link around a picture has no words of its own
        info = links_ui.analyze("", target, text or "(picture)")
        if info.host not in stored_hosts:
            info.flags.append("Not in the message's stored links.")
        out.append(info)
    return out


def message_body(
    store: Any,
    msg: Any,
    *,
    render_text: Callable[[], None],
    links: list[Any],
    risky: bool,
    on_links_revealed: Callable[[int], None],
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
            if state["links"]:
                doc, blocked = H.display_document(raw, allow_images=state["images"],
                                                  show_links=True)
                view_links: list[Any] = []
            else:
                doc, blocked, html_links = H.display_document(
                    raw, allow_images=state["images"], show_links=False, with_links=True)
                view_links = formatted_warning_links(links, html_links)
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
            if view_links and not state["links"]:
                dialog = links_ui.warning_dialog(
                    view_links, risky=risky,
                    on_confirm=lambda count=len(view_links): _links_ok(count))
                ui.button(f"Show links ({len(view_links)})", icon="link",
                          on_click=dialog.open).props("outline no-caps dense")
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

    def _links_ok(count: int) -> None:
        state["links"] = True
        on_links_revealed(count)
        _view.refresh()

    with ui.column().classes("w-full bb-reader-card mf-text"):
        if raw:
            with ui.row().classes("w-full items-center justify-end mf-text__mode"):
                ui.toggle({"formatted": "Formatted", "text": "Text"}, value=state["mode"],
                          on_change=lambda e: _mode(str(e.value))).props("dense no-caps").tooltip(
                    "Formatted shows the sender's layout in a locked frame. Text shows the words only.")
        _view()
        ui.label(
            "Locked frame: no scripts, no forms, remote images only if you allow them."
            if raw else "Text only: scripts, remote images and active content are never loaded."
        ).classes("mf-legend")
