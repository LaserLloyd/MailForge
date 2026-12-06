"""The reader's History line: what agents changed on this mail, who, when, and Undo.

Undo here is the owner's undo (:func:`mailforge.agents.owner.owner_undo`): it is refused when the
mail changed since the agent's action, and a failure is shown, never reported as done.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from nicegui import ui

from ..agents import owner as agate
from ..agents import store as astore

log = logging.getLogger(__name__)

#: Mail the owner just restored with Undo in the reader, and when. The page reloads after the
#: undo and opening the reader would move New to Later at once, undoing the undo: the next open
#: of each id (within a minute) leaves its state as the undo put it.
_RESTORED: dict[int, float] = {}
_RESTORED_TTL_S = 15.0


def note_restored(message_ids: list[int]) -> None:
    now = time.monotonic()
    for k in [k for k, t in _RESTORED.items() if now - t > _RESTORED_TTL_S]:
        _RESTORED.pop(k, None)
    for mid in message_ids:
        _RESTORED[int(mid)] = now


def just_restored(message_id: int) -> bool:
    """True for a mail restored by Undo a moment ago: opening it must not mark it read (which
    would move New to Later again). Checked, not consumed: the inbox and the reader both open it."""
    t = _RESTORED.get(int(message_id))
    return t is not None and time.monotonic() - t <= _RESTORED_TTL_S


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
                        def undo(_e: Any = None, aid: int = r["id"], mids: tuple[int, ...] = tuple(r["ids"])) -> None:
                            try:
                                agate.owner_undo(store, settings, aid)
                            except Exception as e:  # noqa: BLE001
                                note.set_text(f"Not undone: {' '.join(str(e).split())[:200]}")
                                return
                            note_restored(list(mids))
                            ui.navigate.reload()

                        ui.button("Undo", icon="undo", on_click=undo).props("flat no-caps dense").classes("mf-act")

    history()
