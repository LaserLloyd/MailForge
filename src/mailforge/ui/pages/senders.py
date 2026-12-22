"""Newsletters: one line per sender, with Unsubscribe and "clear them all" (undoable)."""

from __future__ import annotations

from typing import Any

from nicegui import ui

from ...triage import actions as A
from ...triage import senders as S
from .. import freshness, theme
from .. import triage_view as TV
from .mail import _short_time, unsubscribe_action


def unsubscribe_dialog(store: Any, target: str, addr: str = "") -> None:
    """Ask, then open the sender's page in a new tab, or a mail in Compose for the person to
    send. MailForge itself contacts nobody."""
    kind, url = unsubscribe_action(target)
    if not kind:
        ui.notify("This sender's mail names no way to unsubscribe. Spam or a filter is the way.", type="info")
        return

    def _asked() -> None:
        if addr:
            S.note_asked(store, addr)

    if kind == "compose":
        _asked()
        ui.navigate.to(url)
        return
    with ui.dialog() as dlg, ui.card().classes("bb-card").style("width: min(520px, 94vw); padding: 18px; gap: 8px"):
        ui.label("Open the sender's unsubscribe page?").style("font-size: 16px; font-weight: 800")
        ui.label(f"It opens in a new tab: {url}").style(
            "font-size: 12.5px; color: var(--text-secondary); overflow-wrap: anywhere")
        ui.label("Only use it for senders you recognise; for spam, Spam is safer.").style(
            "font-size: 12px; color: var(--text-tertiary)")
        with ui.row().classes("w-full justify-end"):
            ui.button("Cancel", on_click=dlg.close).props("flat no-caps")
            ui.button("Open", icon="open_in_new", on_click=lambda: (
                _asked(), dlg.close(), ui.navigate.to(url, new_tab=True))).props("unelevated no-caps color=primary")
    dlg.on("hide", dlg.delete)
    dlg.open()


def render(store: Any, *, account: str = "") -> None:
    with ui.row().classes("w-full items-center no-wrap").style("gap: 8px"):
        ui.button(icon="arrow_back", on_click=lambda: ui.navigate.to("/")).props(
            'flat round dense aria-label="Back to the inbox"')
        ui.label(f"Newsletters and ads of the last {S.DAYS} days, busiest sender first. Unsubscribe opens the "
                 "sender's page or prepares a mail; you do the rest. Clear marks a sender's mail Done.").style(
            "font-size: 13px; color: var(--text-secondary)")

    @ui.refreshable
    def _list() -> None:
        rows = S.bulk_senders(store, account or None)
        if not rows:
            with ui.column().classes("w-full items-center q-pa-xl mf-empty"):
                ui.icon("mark_email_read", size="38px").style("color: var(--text-tertiary)")
                ui.label("No newsletters in the last three months.")
            return
        for s in rows:
            card = ui.element("div").classes("bb-card w-full mf-sender")
            card._props["data-sender"] = s.addr  # untrusted: never through .props(), which parses it
            with card:
                with ui.column().classes("col").style("gap: 2px; min-width: 0"):
                    ui.label(s.name).classes("bb-clip-1").style("font-weight: 700")
                    ui.label(s.addr).classes("bb-clip-1").style("font-size: 12px; color: var(--text-tertiary)")
                    bits = [f"{s.count} mails", f"last {_short_time(s.last_at)}"]
                    if s.waiting:
                        bits.append(f"{s.waiting} in your inbox")
                    ui.label(" · ".join(bits)).style("font-size: 12.5px; color: var(--text-secondary)")
                    if s.asked_at:
                        late = f"; {s.since} more came since" if s.since else ""
                        ui.label(f"You asked to unsubscribe {_short_time(s.asked_at)}{late}.").style(
                            f"font-size: 12.5px; color: {theme.tone_text('warning' if s.since else 'success')}")
                with ui.row().classes("mf-sender-actions").style("gap: 6px"):
                    if s.waiting:
                        ui.button(f"Clear {s.waiting}", icon="check", on_click=lambda x=s: _clear(x)).props(
                            "outline no-caps dense color=primary").classes("mf-act")
                    if s.unsubscribe:
                        ui.button("Unsubscribe", icon="unsubscribe", on_click=lambda x=s: unsubscribe_dialog(
                            store, x.unsubscribe, x.addr)).props("outline no-caps dense color=primary").classes("mf-act")
                    ui.button("See mail", on_click=lambda x=s: ui.navigate.to(
                        "/mail?" + TV.urlencode({"q": f"from:{x.addr}", "sort": "newest"}))).props(
                        "flat no-caps dense").classes("mf-act")

    def _clear(s: S.Sender) -> None:
        ids = S.mail_of(store, s.addr, account=account or None)
        if not ids:
            ui.notify("Nothing left to clear.")
            return
        res = A.apply(store, "done", ids)
        _list.refresh()
        bar.show(res.message, res.action_id)
        watch.mark()

    def _undo(action_id: int) -> None:
        try:
            n = A.undo(store, action_id)
        except Exception as e:  # noqa: BLE001
            ui.notify(f"Undo failed: {e}", type="negative")
            return
        _list.refresh()
        ui.notify(f"Undone ({n} message(s) put back).", type="positive")
        watch.mark()

    _list()
    bar = TV.UndoBar(_undo)
    watch = freshness.watch(lambda: S.bulk_senders(store, account or None), _list.refresh)
