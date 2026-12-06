"""The reader's History line: what agents changed on this mail, who, when, and Undo.

Undo here is the owner's undo (:func:`mailforge.agents.owner.owner_undo`): it is refused when the
mail changed since the agent's action, and a failure is shown, never reported as done.
"""

from __future__ import annotations

import logging
from typing import Any

from nicegui import ui

from ..agents import owner as agate
from ..agents import store as astore

log = logging.getLogger(__name__)


def _ago(iso: str | None) -> str:
    from .pages.settings.agents import ago

    return ago(iso)


def render_history(store: Any, settings: Any, message_id: int) -> None:
    try:
        if not astore.message_history(store, message_id, limit=1):
            return
    except Exception as e:  # noqa: BLE001 - the reader must open without agents
        log.warning("agent history lookup failed: %s", e)
        return

    @ui.refreshable
    def history() -> None:
        rows = astore.message_history(store, message_id)
        with ui.column().classes("w-full mf-history").props('data-testid="agent-history"').style(
                "gap: 4px; padding: 8px 10px; border: 1px solid var(--border); "
                "border-radius: 8px; background: var(--surface-2)"):
            ui.label("History").style("font-size: 11.5px; font-weight: 700; color: var(--text-secondary)")
            note = ui.label("").style("font-size: 12px; color: var(--danger-text)")
            for r in rows:
                with ui.row().classes("w-full items-center no-wrap mf-history-line").style("gap: 8px"):
                    state = " (undone)" if r["undone"] else ""
                    ui.label(f"{r['what']} by {r['agent']}, {_ago(r['ts'])}{state}").classes("col").style(
                        "font-size: 12.5px; min-width: 0")
                    if r["undoable"]:
                        def undo(_e: Any = None, aid: int = r["id"]) -> None:
                            try:
                                agate.owner_undo(store, settings, aid)
                            except Exception as e:  # noqa: BLE001
                                note.set_text(f"Not undone: {' '.join(str(e).split())[:200]}")
                                return
                            ui.navigate.reload()

                        ui.button("Undo", icon="undo", on_click=undo).props("flat no-caps dense").classes("mf-act")

    history()
