"""One small "are you sure" dialog for actions that have no Undo."""

from __future__ import annotations

from typing import Any, Callable

from nicegui import ui


def ask_first(title: str, text: str, yes: str, on_yes: Callable[[], Any]) -> None:
    """Open a dialog that says what will happen; ``on_yes`` runs only on ``yes``."""
    with ui.dialog() as dialog, ui.card().classes("bb-card").style(
        "width: min(500px, 94vw); padding: 18px; gap: 8px"
    ).props("data-testid=ask-first"):
        ui.label(title).style("font-size: 17px; font-weight: 800")
        ui.label(text).style(
            "font-size: 12.5px; color: var(--text-secondary); overflow-wrap: anywhere"
        )

        def _go() -> None:
            dialog.close()
            on_yes()

        with ui.row().classes("w-full justify-end bb-toolbar"):
            ui.button("Cancel", on_click=dialog.close).props("flat no-caps")
            ui.button(yes, on_click=_go).props(
                "unelevated no-caps color=negative data-testid=ask-first-yes"
            )
    dialog.open()
