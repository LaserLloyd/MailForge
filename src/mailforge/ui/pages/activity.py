"""Activity page — audit-trail viewer (build spec §7, §0.5).

Read-only view over the chained-hash ``audit_log``: hash-chain verification
status banner, actor/event filters, and the most recent events (newest first).
Details are shown as recorded — they were REDACTED before write (spec §0.5),
so nothing sensitive can appear here.
"""

from __future__ import annotations

import logging

from nicegui import ui

from .. import theme

log = logging.getLogger(__name__)

_LIMIT = 200

# Per-process filter state (single-user localhost app).
_view: dict[str, str] = {"actor": "all", "event": "all"}

_EVENT_KINDS = {
    "approval": "success",
    "send": "success",
    "block": "error",
    "error": "error",
    "llm_call": "accent",
    "tool_call": "accent",
}


def _verify_banner(store: object) -> None:
    """Verify the chained-hash audit log and show the verdict (spec §7/§11)."""
    try:
        from ...audit.log import verify_chain

        ok, checked, bad_index = verify_chain(store.db_path)  # type: ignore[attr-defined]
    except Exception as e:
        log.warning("audit chain verify failed to run: %s", e)
        ui.label(f"Chain verification unavailable: {e}").style("color: var(--warning-text)")
        return

    with ui.row().classes("w-full items-center bb-card q-pa-md").style("gap: 10px"):
        if ok:
            ui.icon("verified", size="22px").style("color: var(--success-text)")
            ui.label(f"Hash chain verified — {checked} event(s), no tampering detected.").style(
                "color: var(--success-text); font-weight: 600"
            )
        else:
            ui.icon("gpp_bad", size="22px").style("color: var(--danger-text)")
            ui.label(
                f"HASH CHAIN BROKEN at entry index {bad_index} — the audit log "
                "was modified outside the app."
            ).style("color: var(--danger-text); font-weight: 700")


@ui.refreshable
def _event_list(store: object) -> None:
    try:
        rows = store.recent_audit(_LIMIT)  # type: ignore[attr-defined]
    except Exception as e:
        log.warning("recent_audit failed: %s", e)
        rows = []

    actor_f, event_f = _view["actor"], _view["event"]
    shown = [
        r for r in rows
        if (actor_f == "all" or r["actor"] == actor_f)
        and (event_f == "all" or r["event"] == event_f)
    ]

    if not shown:
        with ui.column().classes("w-full items-center q-pa-xl").style("gap: 6px"):
            ui.icon("history", size="40px").style("color: var(--text-tertiary)")
            ui.label("No audit events match.").style("color: var(--text-secondary)")
        return

    with ui.column().classes("w-full").style("gap: 6px"):
        for r in shown:
            with ui.element("div").classes("bb-row w-full").style("cursor: default"):
                with ui.row().classes("w-full items-center no-wrap bb-split").style("gap: 10px"):
                    theme.badge(r["event"], _EVENT_KINDS.get(r["event"], ""))
                    ui.label(r["actor"]).style("font-weight: 600; font-size: 13px")
                    subject = (
                        f"{r['subject_table']}#{r['subject_id']}"
                        if r["subject_table"] else ""
                    )
                    if subject:
                        ui.label(subject).classes("bb-mono").style(
                            "font-size: 12px; color: var(--text-secondary)"
                        )
                    detail = (r["detail_json"] or "")[:140]
                    ui.label(detail).classes("bb-mono col").style(
                        "font-size: 12px; color: var(--text-tertiary); white-space: nowrap; "
                        "overflow: hidden; text-overflow: ellipsis"
                    )
                    ui.label((r["ts"] or "")[:19].replace("T", " ")).style(
                        "font-size: 11.5px; color: var(--text-tertiary); flex-shrink: 0"
                    )


_NOTE_KINDS = {
    "incident": "error",
    "action": "accent",
    "observation": "",
    "context": "warning",
}


def _agent_notes(store: object) -> None:
    """Durable agent-notes log: what automated agents observed/did and why.

    This is the memory that stops an agent from re-diagnosing its own past
    actions (e.g. a burst of confirmation mails its own
    actions triggered) as an incident."""
    try:
        rows = list(store.list_agent_notes(limit=30))  # type: ignore[attr-defined]
    except Exception as e:  # noqa: BLE001
        log.debug("list_agent_notes failed: %s", e)
        rows = []
    with ui.expansion(
        f"Agent notes — {len(rows)} recorded", icon="sticky_note_2", value=bool(rows)
    ).classes("w-full bb-card"):
        ui.label(
            "Durable memory shared with your email agents: recorded "
            "actions and context that explain mail patterns (kept even after "
            "chat history is gone)."
        ).style("font-size: 12px; color: var(--text-secondary)")
        if not rows:
            ui.label("No notes yet — agents record them via the bridge.").style(
                "color: var(--text-secondary)"
            )
            return
        for r in rows:
            with ui.element("div").classes("bb-row w-full").style("cursor: default"):
                with ui.row().classes("w-full items-start no-wrap").style("gap: 10px"):
                    with ui.column().classes("col").style("gap: 3px; min-width: 0"):
                        with ui.row().classes("items-center").style("gap: 6px"):
                            theme.badge(r["kind"], _NOTE_KINDS.get(r["kind"], ""))
                            theme.badge(r["site_id"], "accent")
                            ui.label(r["title"]).style("font-weight: 700")
                        ui.label(r["body"]).style(
                            "font-size: 12.5px; color: var(--text-secondary); "
                            "white-space: pre-wrap; overflow-wrap: anywhere"
                        )
                        ui.label(
                            f"{r['author']} · {(r['created_at'] or '')[:19].replace('T', ' ')}"
                        ).style("font-size: 11px; color: var(--text-tertiary)")


#: How far back a change can be undone from here.
CHANGES_DAYS = 7
CHANGES_SHOWN = 40


def recent_changes(store: object, limit: int = CHANGES_SHOWN) -> list[dict]:
    """What was done to mail lately, by you or an agent, newest first."""
    import json

    from ...triage.actions import ACTIONS

    out = []
    for r in store.conn.execute(  # type: ignore[attr-defined]
        "SELECT id, action, message_ids, created_at, undone_at, actor FROM ui_actions "
        "WHERE datetime(created_at)>=datetime('now', ?) AND (after_json IS NOT NULL OR actor LIKE 'agent:%') "
        "ORDER BY id DESC LIMIT ?",  # without after_json nobody can tell what was decided since
        (f"-{CHANGES_DAYS} days", int(limit)),
    ).fetchall():
        ids = [int(i) for i in json.loads(r["message_ids"] or "[]")]
        first = store.get_message(ids[0]) if ids else None  # type: ignore[attr-defined]
        action = str(r["action"])
        out.append({
            "id": int(r["id"]), "undone": bool(r["undone_at"]), "actor": str(r["actor"] or "user"),
            "what": ACTIONS[action][0] if action in ACTIONS else action.replace("_", " ").capitalize(),
            "mail": theme.clean_subject(first["subject"]) if first is not None else "(erased)",
            "more": max(0, len(ids) - 1), "when": str(r["created_at"] or "")})
    return out


def undo_change(store: object, settings: object, action_id: int, actor: str) -> int:
    """Undo one of them: an agent's goes through the agents' own undo, so its log agrees."""
    if not actor.startswith("agent:"):
        from ...triage.actions import undo

        return undo(store, action_id)
    from ...agents.owner import owner_undo

    row = store.conn.execute(  # type: ignore[attr-defined]
        "SELECT id FROM agent_actions WHERE undo_ref=?", (f"ui_action:{int(action_id)}",)).fetchone()
    if row is None:
        raise LookupError("the agent's record of this is gone")
    return int(owner_undo(store, settings, int(row["id"])).get("restored") or 0)


def _changes(store: object, settings: object) -> None:
    """Undo that outlives the 12-second bar."""
    from datetime import datetime

    @ui.refreshable
    def listing() -> None:
        rows = recent_changes(store)
        with ui.expansion(f"Changes to your mail, last {CHANGES_DAYS} days ({len(rows)})", icon="undo",
                          value=True).classes("w-full bb-card").props("data-testid=changes"):
            if not rows:
                ui.label("Nothing was changed.").style("color: var(--text-secondary)")
            for r in rows:
                with ui.row().classes("w-full items-center no-wrap bb-split").style("gap: 10px"):
                    theme.badge(r["what"], "accent")
                    ui.label(r["mail"] + (f" and {r['more']} more" if r["more"] else "")).classes("col").style(
                        "font-size: 13px; min-width: 0; overflow-wrap: anywhere")
                    who = {"user": "you", "mailforge": "MailForge"}.get(r["actor"], r["actor"].removeprefix("agent:"))
                    when = datetime.fromisoformat(r["when"]).astimezone().strftime("%d %b %H:%M")
                    ui.label(f"{who}, {when}").style("font-size: 12px; color: var(--text-tertiary)")
                    if r["undone"]:
                        ui.label("undone").style("font-size: 12px; color: var(--text-tertiary)")
                    else:
                        ui.button("Undo", on_click=lambda x=r: _undo(x)).props("flat dense no-caps")

    def _undo(r: dict) -> None:
        try:
            undo_change(store, settings, r["id"], r["actor"])
        except Exception as e:  # noqa: BLE001 - refused with a reason a person can read
            ui.notify(f"Not undone: {e}", type="warning", timeout=8000)
            return
        ui.notify("Undone.", type="positive")
        listing.refresh()

    listing()


def reset_stale_filters(actors: list[str], events: list[str]) -> None:
    """Fall back to "all" for a remembered filter no longer among the options."""
    if _view.get("actor") not in actors:
        _view["actor"] = "all"
    if _view.get("event") not in events:
        _view["event"] = "all"


def render(store: object, settings: object = None) -> None:
    """Render the activity page body."""
    _changes(store, settings)
    _verify_banner(store)
    _agent_notes(store)

    try:
        rows = store.recent_audit(_LIMIT)  # type: ignore[attr-defined]
    except Exception:
        rows = []
    actors = ["all"] + sorted({r["actor"] for r in rows if r["actor"]})
    events = ["all"] + sorted({r["event"] for r in rows if r["event"]})
    # The choice outlives the rows it was made from: once a value drops out of
    # the last _LIMIT events, ui.select would raise (a 500 on every load).
    reset_stale_filters(actors, events)

    with ui.row().classes("w-full items-center").style("gap: 10px"):
        ui.select(
            actors, value=_view["actor"], label="Actor",
            on_change=lambda e: (_view.update(actor=e.value), _event_list.refresh()),
        ).props("dense outlined").classes("w-40")
        ui.select(
            events, value=_view["event"], label="Event",
            on_change=lambda e: (_view.update(event=e.value), _event_list.refresh()),
        ).props("dense outlined").classes("w-40")
        ui.space()
        ui.label(f"showing the last {_LIMIT} events").style(
            "font-size: 12px; color: var(--text-tertiary)"
        )

    _event_list(store)
