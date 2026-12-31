"""Settings > Agents: who may read or sort your mail, and what each may do.

Everything here changes things only from the owner's signed-in session: the page is served
after the sign-in gate, and the handlers below are closures of that page. There is no API
route, agent call or bridge op that reaches the functions they call (pinned by
``test_grid_change_is_owner_session_only``).

An agent can never send mail: there is no capability, tick or button for it anywhere.
"""

from __future__ import annotations

import inspect
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from contextlib import nullcontext as _nullcontext
from typing import Any
from urllib.parse import quote

from nicegui import run, ui

from ....agents import owner as agate
from ....agents import store as astore
from ....agents.capabilities import LABELS, PRESETS, Capability
from ....agents.keys import issue_key, key_state, key_working, revoke_key, rotate_key
from ....agents.limits import DEFAULTS as LIMIT_DEFAULTS
from ....agents.limits import effective
from ... import settings_kit as kit
from ._ctx import Ctx

log = logging.getLogger(__name__)

TITLE = "Agents"
ICON = "smart_toy"
HINT = "Programs that read or sort your mail"
INTRO = ("Agents are programs, such as an assistant, that read or sort your mail for you. "
         "You decide what each one may do, mailbox by mailbox.")

#: Shown on the tick of anything beyond reading and tagging.
KEY_WARNING = "Any program that can read this agent's key can then do this."

PRESET_CHOICES: list[tuple[str, str, str]] = [
    ("reader", "Reader", "Reads, searches and adds tags. Changes nothing else."),
    ("sorter", "Sorter", "Reader, plus Done and Later, Save, filing and spam marks."),
    ("drafter", "Drafter", "Reader, plus reply drafts for you to check, and your knowledge."),
    ("none", "Nothing yet", "Starts with no ticks; you choose each one."),
]

#: The grid: group title -> capabilities, in the order shown.
GROUPS: list[tuple[str, tuple[Capability, ...]]] = [
    ("Read and search", (Capability.READ_LIST, Capability.READ_BODY, Capability.SEARCH,
                         Capability.READ_ATTACHMENTS, Capability.KNOWLEDGE_READ, Capability.READ_SETTINGS)),
    ("Sort and tag", (Capability.TAG, Capability.ANNOTATE, Capability.CHANGE_STATE, Capability.ARCHIVE,
                      Capability.FILE, Capability.MOVE_FOLDER, Capability.MARK_SPAM)),
    ("Remove", (Capability.TRASH,)),
    ("Write drafts", (Capability.DRAFT_REPLY, Capability.DRAFT_NEW, Capability.DRAFT_EDIT,
                      Capability.DRAFT_ATTACH)),
    ("Export and knowledge", (Capability.EXPORT, Capability.KNOWLEDGE_WRITE)),
]
HINTS: dict[Capability, str] = {
    Capability.READ_ATTACHMENTS: "Can download the attached files.",
    Capability.TAG: "Only adds tags from MailForge's own list. Yours always win.",
    Capability.MARK_SPAM: "Never teaches MailForge to filter that sender.",
    Capability.TRASH: "Kept for the whole holding period, so Undo works.",
    Capability.DRAFT_REPLY: "Always addressed to the sender. You press Send, never the agent.",
    Capability.DRAFT_NEW: "Addressed to one address. You press Send, never the agent.",
    Capability.DRAFT_EDIT: "Only its own drafts, and only until you open them.",
    Capability.DRAFT_ATTACH: ("Only to its own drafts, and only until you open them. "
                              "The confirm lists every file."),
    Capability.EXPORT: "The Taxes list as a file.",
    Capability.KNOWLEDGE_WRITE: "Can change your templates, references and guidance.",
}
MOVE_LOCKED = "Pick folders below"
MOVE_HINT = ("Moves one mail into a folder you pick for this mailbox, never Trash, Junk, Sent or "
             "Drafts. The move waits 20 seconds, so Undo can cancel it.")
FOLDERS_WARNING = ("Any program that can read this agent's key can then move mail into a ticked "
                   "folder. A move waits 20 seconds and Undo reverses it, also after it ran.")

LIMIT_LABELS: dict[str, tuple[str, str]] = {
    "requests_per_min": ("Calls per minute", "All calls, reading included."),
    "writes_per_min": ("Changes per minute", "Tags, moves, drafts and the like."),
    "ids_per_call": ("Messages per call", "How many messages one call may touch."),
    "day_tag_state": ("Tags and state changes a day", "Counted in messages, over 24 hours."),
    "day_trash": ("Trash moves a day", "Counted in messages."),
    "day_spam": ("Spam marks a day", "Counted in messages."),
    "day_file_move": ("Filings and folder moves a day", "Counted in messages."),
    "day_drafts": ("Drafts a day", "Counted in drafts."),
    "day_exports": ("Exports a day", "Counted in exports."),
    "day_notes": ("Notes a day", "Counted in notes."),
}

SINCE_CHOICES = {"3600": "the last hour", "86400": "the last 24 hours", "604800": "the last 7 days"}

_ID_CLEAN = re.compile(r"[^a-z0-9_-]+")


# --------------------------------------------------------------------------- helpers
def ago(iso: str | None) -> str:
    """'3 min ago', 'yesterday', or 'never'."""
    if not iso:
        return "never"
    try:
        then = datetime.fromisoformat(str(iso))
    except ValueError:
        return "at an unknown time"
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    secs = max(0, int((datetime.now(timezone.utc) - then).total_seconds()))
    if secs < 90:
        return "just now"
    if secs < 5400:
        return f"{round(secs / 60)} min ago"
    if secs < 86400 * 1.5:
        return f"{round(secs / 3600)} h ago"
    return f"{round(secs / 86400)} days ago"


def _mailboxes(ctx: Ctx) -> list[str]:
    return [str(a.name) for a in (getattr(ctx.settings, "imap_accounts", None) or [])]


def agent_id_from_name(text: str) -> str:
    """A tidy id from what the owner typed ('Mail Reader' -> 'mail-reader')."""
    return _ID_CLEAN.sub("-", str(text or "").strip().lower()).strip("-_")[:40]


ID_RULE = "An id is 2 to 40 characters: lowercase letters, digits, - or _, starting with a letter."


def id_preview(name: str, short_id: str) -> str:
    """What the owner sees under the fields: the id the agent will really get."""
    aid = agent_id_from_name(str(short_id or "") or name)
    if not aid:
        return ""
    return f"Its id will be: {aid}" + ("" if astore.AGENT_ID_RE.match(aid) else f". {ID_RULE}")


def _audit(ctx: Ctx, what: str, **detail: Any) -> None:
    """Owner-made changes go into the hash-chained audit log too."""
    try:
        from ....audit.log import AuditLog

        AuditLog(ctx.store).record(actor="user", event="agent_admin", subject_table="agents",
                                   detail={"what": what, **detail})
    except Exception:  # noqa: BLE001 - the change itself stands; the log line is best effort
        log.exception("audit append failed for an agent change")


def _status(row: Any, keys: list[dict[str, Any]]) -> tuple[str, str]:
    if row["disabled_at"]:
        return "warn", "Disabled"
    if not any(key_working(k) for k in keys):
        return "bad", "No working key"
    return "ok", "Active"


def newest_working_key(keys: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The newest key that still works (keys come oldest first)."""
    working = [k for k in keys if key_working(k)]
    return working[-1] if working else None


def local_time(iso: str | None) -> str:
    """'14:32' (today) or '7 Dec 14:32', in this computer's time, for a grace end."""
    try:
        t = datetime.fromisoformat(str(iso)).astimezone()
    except (TypeError, ValueError):
        return "an unknown time"
    return t.strftime("%H:%M") if t.date() == datetime.now().astimezone().date() else t.strftime("%-d %b %H:%M")


def rotate_agent_key(ctx: Ctx, aid: str, *, stop_old_now: bool = False) -> tuple[str, str]:
    """A new key for the agent; the older keys work 10 more minutes, or stop now (a leaked key)."""
    key, key_id = rotate_key(ctx.store, aid, **({"grace_s": 0} if stop_old_now else {}))
    _audit(ctx, "key rotated", agent=aid, key_id=key_id, old_keys_stopped_now=bool(stop_old_now))
    return key, key_id


def _confirm(title: str, text: str, confirm_label: str, on_confirm: Any, *, danger: bool = True,
             checkbox: str | None = None) -> None:
    """``checkbox``: an extra tick in the dialog; ``on_confirm`` is then called with its value."""
    with ui.dialog() as dialog, ui.card().classes("bb-card").style("width: min(480px, 94vw); padding: 18px"):
        ui.label(title).classes("text-subtitle1 text-weight-bold")
        ui.label(text).style("font-size: 12.5px; max-width: 420px")
        extra = kit.Form("confirm")
        if checkbox:
            extra.checks("extra", "Before you confirm", {"yes": checkbox}, set())
        with ui.row().classes("justify-end w-full q-gutter-sm"):
            ui.button("Cancel", on_click=dialog.close).props("flat no-caps")

            async def go() -> None:
                ticked = bool((await extra.values()).get("extra")) if checkbox else False
                dialog.close()
                result = on_confirm(ticked) if checkbox else on_confirm()
                if inspect.isawaitable(result):
                    await result

            ui.button(confirm_label, on_click=go).props("no-caps color=negative" if danger else "no-caps color=primary")
    dialog.open()


def show_key(key: str, key_id: str, agent_name: str, on_done: Any) -> None:
    """The one time a key is shown. Closing the dialog deletes it from the page; MailForge
    keeps only a fingerprint, so a lost key means a new one (Rotate key)."""
    with ui.dialog().props("persistent") as dialog, ui.card().classes("bb-card").style(
            "width: min(560px, 94vw); padding: 18px; gap: 8px"):
        ui.label(f"Key for {agent_name}").classes("text-subtitle1 text-weight-bold")
        ui.label("Copy it now and give it to the program. It is shown only this once: MailForge keeps "
                 "only a fingerprint, so a lost key means making a new one.").style("font-size: 12.5px")
        shown = ui.label(key).props('id="mf-newkey"').style(
            "display: block; padding: 10px; border: 1px solid var(--border-strong); border-radius: 6px; "
            "background: var(--surface-sunken); color: var(--text-primary); font-family: monospace; "
            "overflow-wrap: anywhere; user-select: all; font-size: 13px")
        res = kit.result(id="mf-newkey-result")

        def copy() -> None:
            ui.run_javascript(f"navigator.clipboard && navigator.clipboard.writeText({json.dumps(key)})")
            kit.say(res, "Copied.", True, clear_after=3.0)

        def done() -> None:
            shown.set_text("")
            on_done()  # first: the navigation is queued while this button still exists
            dialog.close()
            dialog.delete()

        with ui.row().classes("justify-end w-full q-gutter-sm"):
            ui.button("Copy key", on_click=copy).props("no-caps flat")
            ui.button("I have copied it", on_click=done).props("no-caps color=primary")
        ui.label(f"Key id {key_id}: this is what you will see in lists.").style(
            "font-size: 11.5px; color: var(--text-secondary)")
    dialog.open()


# --------------------------------------------------------------------------- the list
def render(ctx: Ctx) -> None:
    kit.band("ok", "Agents never send mail. Only you can, by pressing Send in MailForge.")
    agents = astore.list_agents(ctx.store)

    with kit.section("Your agents", "Each agent has its own key. Open one to change what it may do "
                                    "or to see what it did.", id="agents-list"):
        if not agents:
            kit.empty("No agents yet", "Add one below to let a program read or sort your mail.")
        else:
            with kit.card():
                for a in agents:
                    _agent_row(ctx, a)

    _add_form(ctx, open=not agents)


def _agent_row(ctx: Ctx, a: Any) -> None:
    u = astore.usage(ctx.store, a["id"])
    state, word = _status(a, u["keys"])
    live = newest_working_key(u["keys"])
    bits = []
    if live:
        bits.append(f"Key {live['key_id']}")
    bits.append("never used" if not u["last_used_at"] else
                f"last used {ago(u['last_used_at'])} from {u['last_used_peer'] or 'this machine'}")
    bits.append(f"{u['changes']} change{'s' if u['changes'] != 1 else ''} in 24 h")
    if u["refused"]:
        bits.append(f"{u['refused']} refused")
    with kit.row(str(a["display_name"] or a["id"]), " · ".join(bits), id=f"agent-{a['id']}",
                 badges=((state, word),)):
        kit.button("Manage", "secondary",
                   on_click=lambda _e=None, i=a["id"]: ui.navigate.to(f"/settings/agents/agent/{quote(i)}"))


def _add_form(ctx: Ctx, *, open: bool = False) -> None:
    boxes = {m: m for m in _mailboxes(ctx)}
    form = kit.Form("newagent", on_change=ctx.bar.draw)
    with kit.section("Add an agent" if open else "", "", id="agents-add"):
        with kit.add_panel("Add agent", id="newagent", focus="newagent-name-c", open=open) as cancel:
            with kit.card():
                if not open:
                    kit.tag("Add an agent", "h3", "mf-card-title")
                name_row = form.text("name", "Name", "What you will see in lists, for example Mail reader.",
                                     placeholder="Mail reader")
                id_row = form.text("id", "Short id", "Lowercase letters, digits, - and _. Leave empty to use the name.",
                                   placeholder="mail-reader")
                preview = kit.result(id="newagent-id-preview").classes("mf-preview")

                def show_preview(e: Any) -> None:
                    a = e.args or {}
                    kit.say(preview, id_preview(str(a.get("name") or ""), str(a.get("id") or "")), None)

                for part in (name_row, id_row):
                    next(c for c in part.control if c.tag == "input").on(
                        "input", show_preview, throttle=0.15, leading_events=False,
                        js_handler="(e) => emit({name: document.getElementById('newagent-name-c').value, "
                                   "id: document.getElementById('newagent-id-c').value})")
            with kit.section("Start from", "This only fills in the first ticks. You can change each one afterwards.", id="agents-add-preset"):
                form.radios("preset", "Start from", PRESET_CHOICES, "reader")
            with kit.section("Mailboxes it may use", "It gets those ticks in the mailboxes you pick.",
                             id="agents-add-mailboxes"):
                if boxes:
                    form.checks("mailboxes", "Mailboxes it may use", boxes, set())
                else:
                    kit.empty("No mailbox yet", "Add a mailbox first (Settings, Mailboxes).")
            kit.tag("You get its key once, after adding.", "p", "set-note")
            with kit.actions():
                cancel()
    ctx.bar.add("newagent", kit.FormPart(
        form, on_save=lambda: _add(), save_label="Add agent", on_draw=cancel.waiting,
        on_discard=lambda: (kit.say(preview, ""), cancel.close())))

    async def _add() -> str | None:
        v = await form.values()
        name = str(v.get("name") or "").strip()
        aid = agent_id_from_name(str(v.get("id") or "") or name)
        preset = str(v.get("preset") or "reader")
        chosen = [m for m in (v.get("mailboxes") or []) if m in boxes]
        if not aid:
            return "Give the agent a name or a short id."
        try:
            created = create_agent(ctx, aid, name, preset, chosen)
        except astore.AgentError as e:
            return str(e)
        except Exception as e:  # noqa: BLE001
            log.exception("add agent failed")
            return f"Could not add the agent: {kit.reason_of(e)}"
        show_key(created["key"], created["key_id"], created["name"],
                 lambda i=aid: ui.navigate.to(f"/settings/agents/agent/{quote(i)}"))
        form.reset()  # the agent exists now: nothing waits
        return None


def create_agent(ctx: Ctx, agent_id: str, name: str, preset: str, mailboxes: list[str]) -> dict[str, str]:
    """Add an agent with its first key; fill the preset on each chosen mailbox. The key is in the
    return value only: it is not stored anywhere (a fingerprint is)."""
    if preset != "none" and preset not in PRESETS:
        raise astore.AgentError("Pick Reader, Sorter, Drafter or Nothing yet.")
    known = _mailboxes(ctx)
    for m in mailboxes:
        if m not in known:
            raise astore.AgentError(f"There is no mailbox named {m!r}.")
    if not astore.AGENT_ID_RE.match(str(agent_id)):
        raise astore.AgentError(ID_RULE)
    if astore.get_agent(ctx.store, agent_id) is not None:
        raise astore.AgentError(f"An agent with the id {agent_id} already exists. Pick another name.")
    aid = astore.add_agent(ctx.store, agent_id, name)
    if preset != "none":
        for m in mailboxes:
            astore.apply_preset(ctx.store, aid, m, preset, known_mailboxes=known)
    key, key_id = issue_key(ctx.store, aid)
    _audit(ctx, "agent added", agent=aid, preset=preset, mailboxes=mailboxes)
    return {"agent_id": aid, "key": key, "key_id": key_id, "name": astore.display_name(ctx.store, aid)}


# --------------------------------------------------------------------------- one agent
def sub_heading(ctx: Ctx, sub: str, arg: str) -> str | None:
    if sub != "agent":
        return None
    row = astore.get_agent(ctx.store, arg) if arg else None
    return str(row["display_name"] or row["id"]) if row is not None else None


def sub(ctx: Ctx, sub_name: str, arg: str, query: dict[str, str]) -> bool:
    """Render the page of one agent (``/settings/agents/agent/<id>``). False = no such page."""
    row = astore.get_agent(ctx.store, arg) if (sub_name == "agent" and arg) else None
    if row is None:
        return False
    aid = str(row["id"])
    keys = astore.list_keys_summary(ctx.store, aid)
    state, word = _status(row, keys)
    band = {"ok": "ok", "warn": "warn", "bad": "bad"}[state]
    text = {"Active": f"{row['display_name']} can connect with its key. It never sends mail.",
            "Disabled": "Disabled: every key of this agent is refused. Its ticks are kept.",
            "No working key": "This agent has no working key. Use Rotate key to make one."}[word]
    kit.band(band, text)
    _key_section(ctx, aid, row, keys)
    _grid_section(ctx, aid)
    _folders_section(ctx, aid)
    _orphan_section(ctx, aid)
    _preset_section(ctx, aid)
    _limits(ctx, aid)
    _activity(ctx, aid, str(row["display_name"] or aid), query)
    return True


def _key_section(ctx: Ctx, aid: str, row: Any, keys: list[dict[str, Any]]) -> None:
    name = str(row["display_name"] or aid)

    def reload() -> None:
        ui.navigate.reload()

    def do_rotate(stop_now: bool = False) -> None:
        try:
            key, key_id = rotate_agent_key(ctx, aid, stop_old_now=stop_now)
        except Exception as e:  # noqa: BLE001
            ui.notify(f"Could not rotate the key: {kit.reason_of(e)}", type="negative")
            return
        show_key(key, key_id, name, reload)

    def do_revoke() -> None:
        n = revoke_key(ctx.store, aid)
        _audit(ctx, "keys revoked", agent=aid, count=n)
        ui.notify(f"{n} key{'s' if n != 1 else ''} revoked. {name} is refused until you rotate the key.",
                  type="positive")
        reload()

    def set_enabled(on: bool) -> None:
        astore.set_disabled(ctx.store, aid, not on)
        _audit(ctx, "agent enabled" if on else "agent disabled", agent=aid)
        ui.timer(0.3, reload, once=True)

    with kit.section("Key", "The key is the agent's password. It is shown once when made; MailForge keeps "
                            "only a fingerprint.", id="agent-key"):
        with kit.card():
            for k in keys:
                st = key_state(k)
                badge, word = {
                    "revoked": ("bad", "Revoked"),
                    "expired": ("bad", "Expired"),
                    "ended": ("idle", "Replaced and stopped"),
                    "old": ("warn", f"Replaced, works until {local_time(k['grace_until'])}"),
                }.get(st, ("ok", "In use"))
                used = ("never used" if not k["last_used_at"] else
                        f"last used {ago(k['last_used_at'])} from {k['last_used_peer'] or 'this machine'}")
                with kit.row(f"Key {k['key_id']}", f"Made {ago(k['created_at'])}, {used}.",
                             id=f"key-{k['key_id']}", badges=((badge, word),)):
                    pass
            kit.switch_row("Allowed to connect", "Turn off to refuse every key of this agent at once. "
                           "Its ticks are kept.", id="agent-enabled", value=not row["disabled_at"],
                           on_change=set_enabled)
            with kit.row("Make a new key", "The old key keeps working for 10 minutes so you can switch "
                                           "over. The new one is shown once.", id="agent-rotate"):
                kit.button("Rotate key", "secondary", on_click=lambda: _confirm(
                    f"Make a new key for {name}?", "The old key keeps working for 10 minutes, then stops. "
                    "If the old key has leaked, tick the box so it stops now.",
                    "Make new key", do_rotate, danger=False,
                    checkbox="Stop the old key now (any program still using it is refused at once)"))
            with kit.row("Revoke every key", "Stops the agent at once. Make a new key to let it back in.",
                         id="agent-revoke"):
                kit.button("Revoke keys", "danger", on_click=lambda: _confirm(
                    f"Revoke every key of {name}?",
                    "Every key of this agent stops working at once and any program using one gets an error. "
                    "Its ticks are kept; use Rotate key to make a new key.", "Revoke keys", do_revoke))


def _grid_section(ctx: Ctx, aid: str) -> None:
    mailboxes = _mailboxes(ctx)
    grants = astore.grants_for(ctx.store, aid)
    with kit.section("What it may do", "Tick what this agent may do in each mailbox. Each tick saves at "
                                       "once; nothing is allowed until you tick it.", id="agent-grid"):
        if not mailboxes:
            kit.empty("No mailbox yet", "Add a mailbox first (Settings, Mailboxes).")
            return
        columns = [(m, m) for m in mailboxes]
        groups: list[tuple[str, list[kit.GridRow]]] = []
        for title, caps in GROUPS:
            rows = []
            for cap in caps:
                locked = cap == Capability.MOVE_FOLDER
                rows.append(kit.GridRow(
                    key=cap.value, label=LABELS[cap],
                    hint=MOVE_HINT if locked else HINTS.get(cap, ""),
                    warn=KEY_WARNING if astore.beyond_reading(cap.value) else "",
                    ticked={m for m in mailboxes if cap.value in grants.get(m, {})},
                    locked=MOVE_LOCKED if locked and not any(cap.value in grants.get(m, {}) for m in mailboxes) else "",
                ))
            groups.append((title, rows))

        def on_tick(mailbox: str, cap: str, on: bool) -> None:
            try:
                astore.set_tick(ctx.store, aid, mailbox, cap, on, known_mailboxes=_mailboxes(ctx))
            except (astore.AgentError, ValueError) as e:
                raise kit.SaveError(str(e)) from None
            _audit(ctx, "permission " + ("granted" if on else "removed"), agent=aid, mailbox=mailbox,
                   capability=cap)

        kit.tick_grid(f"grid-{aid}", "What this agent may do, by mailbox", columns, groups, on_tick)


def _folders_section(ctx: Ctx, aid: str) -> None:
    """Which folders the agent may move mail into, one switch per folder the server has."""
    from ....mail import folders as mfolders

    accounts = [a for a in (getattr(ctx.settings, "imap_accounts", None) or [])]
    if not accounts:
        return
    with kit.section("Folders it may move mail to",
                     "Choosing a folder gives the agent the folder move permission for that mailbox. "
                     + FOLDERS_WARNING, id="agent-folders"):
        for mi, acct in enumerate(accounts):
            mailbox = str(acct.name)
            holder = ui.element("div").classes("mf-folder-box")

            def build(acct: Any = acct, mailbox: str = mailbox, mi: int = mi, holder: Any = holder) -> None:
                holder.clear()
                granted = {str(f) for f in
                           (astore.grant_scope(ctx.store, aid, mailbox, Capability.MOVE_FOLDER).get("folders") or [])}
                listed = mfolders.cached_move_targets(acct)
                with holder:
                    if listed is None:
                        with kit.card():
                            with kit.row(mailbox, "The folder list is read from the mail server when you ask.",
                                         id=f"fold-{aid}-{mi}-load"):
                                kit.button("Read folders", "secondary", id=f"fold-{aid}-{mi}-read",
                                           on_click=lambda: read(True))
                        for f in sorted(granted):  # what is allowed now stays visible and removable
                            _folder_row(f, True)
                        return
                    names = sorted(set(listed) | granted, key=str.lower)
                    if not names:
                        kit.empty("No folder to offer", f"{mailbox} has no folder besides the inbox, "
                                  "Trash, Junk, Sent and Drafts.")
                        return
                    with kit.card():
                        for fi, f in enumerate(names):
                            _folder_row(f, f in granted, fi, listed)
                        with kit.row("", "", id=f"fold-{aid}-{mi}-refresh"):
                            kit.button("Read folders again", "secondary", id=f"fold-{aid}-{mi}-again",
                                       on_click=lambda: read(True))

            def _folder_row(f: str, on: bool, fi: int = 0, listed: list[str] | None = None,
                            acct: Any = acct, mailbox: str = mailbox, mi: int = mi) -> None:
                def change(new: bool, f: str = f) -> None:
                    had = bool(astore.grant_scope(ctx.store, aid, mailbox, Capability.MOVE_FOLDER).get("folders"))
                    try:
                        now = astore.set_folder_tick(ctx.store, aid, mailbox, f, new,
                                                     known_mailboxes=_mailboxes(ctx), available=listed)
                    except (astore.AgentError, ValueError) as e:
                        raise kit.SaveError(str(e)) from None
                    _audit(ctx, "permission " + ("granted" if new else "removed"), agent=aid, mailbox=mailbox,
                           capability="move_folder", folder=f)
                    if had != bool(now):
                        ui.timer(0.4, ui.navigate.reload, once=True)  # the grid above shows the new tick

                with kit.card() if listed is None else _nullcontext():
                    kit.switch_row(f, "", id=f"fold-{aid}-{mi}-{fi}", value=on, on_change=change)

            async def read(refresh: bool, acct: Any = acct, mailbox: str = mailbox, mi: int = mi,
                           build: Any = build) -> None:
                try:
                    await run.io_bound(lambda: mfolders.move_targets(acct, refresh=refresh))
                except Exception as e:  # noqa: BLE001 - any server or network failure
                    ui.notify(f"Could not read the folders of {mailbox}: {kit.reason_of(e)}",
                              type="negative", timeout=8000)
                    return
                build()

            build()


def remove_grants_on(ctx: Ctx, aid: str, mailbox: str) -> int:
    """Remove every grant of the agent on a mailbox that is no longer set up."""
    n = astore.revoke_grant(ctx.store, aid, mailbox)
    _audit(ctx, "permission removed", agent=aid, mailbox=mailbox, count=n, reason="mailbox no longer set up")
    return n


def _orphan_section(ctx: Ctx, aid: str) -> None:
    """Grants that name a mailbox the configuration no longer has: they cannot be seen in the
    grid, so list them with a way to remove them (they would apply again if a mailbox of that name
    came back)."""
    known = set(_mailboxes(ctx))
    orphans = {m: caps for m, caps in astore.grants_for(ctx.store, aid).items() if m not in known}
    if not orphans:
        return
    with kit.section("Permissions on mailboxes no longer set up",
                     "These mailboxes are not in Settings, Mailboxes any more. The agent cannot use "
                     "them, but the permissions are still stored and would apply again if a mailbox "
                     "with the same name came back. Remove them to be clean.", id="agent-orphans"):
        with kit.card():
            for mailbox, caps in orphans.items():
                names = ", ".join(LABELS[Capability(c)] if c in {x.value for x in Capability} else c
                                  for c in sorted(caps))
                with kit.row(mailbox, names, id=f"orphan-{aid}-{mailbox}"):
                    def remove(_e: Any = None, m: str = mailbox) -> None:
                        remove_grants_on(ctx, aid, m)
                        ui.navigate.reload()

                    kit.button("Remove", "danger", id=f"orphan-{aid}-{mailbox}-remove", on_click=remove)


def _preset_section(ctx: Ctx, aid: str) -> None:
    mailboxes = _mailboxes(ctx)
    if not mailboxes:
        return
    form = kit.Form("preset", on_change=ctx.bar.draw)
    with kit.section("Start from a preset", "Fills a mailbox's ticks in one go. It replaces every tick "
                                            "for that mailbox, so check the grid afterwards.",
                     id="agent-preset"):
        if len(mailboxes) > 1:
            with kit.card():
                form.select("mailbox", "Mailbox", "", {m: m for m in mailboxes}, mailboxes[0])
        form.radios("preset", "Preset", PRESET_CHOICES[:3], "")
        res = kit.result(id="preset-result")

    async def _apply() -> str | None:
        v = await form.values()
        mailbox = str(v.get("mailbox") or mailboxes[0])
        preset = str(v.get("preset") or "")
        try:
            astore.apply_preset(ctx.store, aid, mailbox, preset, known_mailboxes=_mailboxes(ctx))
        except (astore.AgentError, ValueError) as e:
            return str(e)
        _audit(ctx, "preset applied", agent=aid, mailbox=mailbox, preset=preset)
        beyond = [c.value for c in PRESETS[preset] if astore.beyond_reading(c.value)]
        kit.say(res, f"Applied {preset} to {mailbox}." + (f" {KEY_WARNING}" if beyond else ""), True)
        form.reset()
        ui.timer(1.2, ui.navigate.reload, once=True)
        return None

    class Preset(kit.FormPart):
        def count(self) -> int:  # which mailbox is only where it goes; a preset is the change
            return 1 if form.now["preset"] else 0

    ctx.bar.add("preset", Preset(form, on_save=_apply))


def _limits(ctx: Ctx, aid: str) -> None:
    current = effective(astore.agent_limits(ctx.store, aid))
    with kit.more("adv", "Limits", "How many calls, changes, drafts and exports are allowed before it is slowed down",
                  id="agent-limits"):
        with kit.card():
            for name, (label, hint) in LIMIT_LABELS.items():
                def save(v: int, n: str = name) -> None:
                    try:
                        astore.set_agent_limit(ctx.store, aid, n, int(v))
                    except astore.AgentError as e:
                        raise kit.SaveError(str(e)) from None
                    _audit(ctx, "limit changed", agent=aid, limit=n, value=int(v))

                kit.number_row(label, f"{hint} Standard: {LIMIT_DEFAULTS[name]}.", id=f"limit-{name}",
                               value=current[name], minimum=0, maximum=100000, on_save=save)


# --------------------------------------------------------------------------- activity
def _activity(ctx: Ctx, aid: str, name: str, query: dict[str, str]) -> None:
    show = query.get("show", "all")
    if show not in astore.ACTIVITY_SHOW:
        show = "all"
    base = f"/settings/agents/agent/{quote(aid)}"
    with kit.more("sub", "Activity", "What this agent asked for, newest first, with Undo.",
                  id="agent-activity", open=bool(query.get("show"))):
        with ui.element("div").classes("mf-filters"):
            for key, text in astore.ACTIVITY_SHOW.items():
                link = ui.link(text, f"{base}?show={key}#agent-activity").classes("mf-filter")
                if key == show:
                    kit.props(link, aria_current="true")

        @ui.refreshable
        def listing() -> None:
            rows = astore.activity(ctx.store, aid, show)
            if not rows:
                kit.empty("Nothing here yet", "When this agent reads or changes mail, it shows up here.")
                return
            with kit.card():
                for r in rows:
                    _activity_row(ctx, r, listing.refresh)

        listing()
        _undo_since(ctx, aid, name, listing.refresh)


def _activity_row(ctx: Ctx, r: dict[str, Any], refresh: Any) -> None:
    n = len(r["ids"])
    where = f" in {r['mailbox']}" if r["mailbox"] else ""
    count = f" ({n} message{'s' if n != 1 else ''})" if n else ""
    bits = [ago(r["ts"])]
    if r["outcome"] != "ok":
        bits.append(("refused: " if r["outcome"] == "refused" else "failed: ") + (r["reason"] or "no reason given"))
    if r["undone"]:
        bits.append(f"undone by {r['undone_by'] or 'someone'}")
    badge = (("bad", "Refused") if r["outcome"] == "refused" else
             ("bad", "Failed") if r["outcome"] == "error" else ("idle", "Undone") if r["undone"] else None)
    with kit.row(f"{r['what']}{count}{where}", " · ".join(bits), id=f"act-{r['id']}",
                 badges=((badge,) if badge else ())) as p:
        if r["undoable"]:
            def undo(_e: Any = None, aid: int = r["id"], res: Any = p.result) -> None:
                try:
                    agate.owner_undo(ctx.store, ctx.settings, aid)
                except Exception as e:  # noqa: BLE001 - refused / failed: reason shown, nothing claimed
                    kit.say(res, f"Not undone: {kit.reason_of(e)}", False)
                    return
                refresh()

            kit.button("Undo", "secondary", on_click=undo)


def since_seconds(value: Any) -> int | None:
    """The chosen window in seconds, only when it is one of the offered choices."""
    v = str(value if value is not None else "").strip()
    return int(v) if v in SINCE_CHOICES else None


def undo_since_run(ctx: Ctx, aid: str, since: str, max_id: int) -> tuple[str, bool]:
    """Undo what the agent did since ``since`` up to action ``max_id`` (what the confirm showed).
    Always returns the result line and always writes the audit entry, whatever goes wrong."""
    out: dict[str, Any] = {"undone": 0, "left_alone": 0, "failed": 0, "remaining": 0}
    crashed = ""
    try:
        out = agate.owner_undo_since(ctx.store, ctx.settings, aid, since, max_id=max_id)
    except Exception as e:  # noqa: BLE001 - the page must say what happened
        log.exception("undo since failed")
        crashed = kit.reason_of(e)
    finally:
        _audit(ctx, "undo since", agent=aid, since=since, max_id=max_id, crashed=crashed,
               **{k: out[k] for k in ("undone", "left_alone", "failed", "remaining")})
    line = f"Undid {out['undone']}."
    if out["left_alone"]:
        line += f" Left {out['left_alone']} alone because the mail changed since."
    if out["failed"]:
        line += f" {out['failed']} could not be undone: see the list."
    if out["remaining"]:
        line += f" {out['remaining']} more remain: press the button again."
    if crashed:
        line += f" Stopped by an error: {crashed}"
    return line, not out["failed"] and not crashed


def _undo_since(ctx: Ctx, aid: str, name: str, refresh: Any) -> None:
    form = kit.Form("undosince")
    with kit.card():
        form.select("since", "Undo everything since", "Puts back what this agent changed, newest first. "
                    "Anything you changed yourself afterwards is left alone.", SINCE_CHOICES, "3600")
    res = kit.result(id="undosince-result")
    with kit.actions():
        kit.button("Undo everything since...", "danger", on_click=lambda: _go())

    async def _go() -> None:
        v = await form.values()
        secs = since_seconds(v.get("since") or "3600")
        if secs is None:
            kit.say(res, "Pick one of the times in the list.", False)
            return
        since = (datetime.now(timezone.utc) - timedelta(seconds=secs)).isoformat()
        rows = agate.undoable_since(ctx.store, aid, since)
        if not rows:
            kit.say(res, f"Nothing to undo from {SINCE_CHOICES[str(secs)]}.", None)
            return
        max_id = max(int(r["id"]) for r in rows)  # what this dialog counted; later actions are not touched
        words: dict[str, int] = {}
        for r in rows:
            w = astore.op_words(str(r["op"])).lower()
            words[w] = words.get(w, 0) + 1
        summary = ", ".join(f"{n} x {w}" for w, n in sorted(words.items()))

        async def run_it() -> None:
            kit.say(res, "Undoing...", None)
            line, good = await run.io_bound(undo_since_run, ctx, aid, since, max_id)
            kit.say(res, line, good)
            refresh()

        n = len(rows)
        _confirm(f"Undo up to {n} change{'s' if n != 1 else ''} by {name}?",
                 f"From {SINCE_CHOICES[str(secs)]}: {summary}. Newest first. A change to mail you have "
                 "changed yourself since is left alone, so fewer than this may be undone.",
                 "Undo them", run_it)
