"""The signature under a mail, picked per message in both editors."""

from __future__ import annotations

from typing import Any, Callable

from nicegui import ui

from .. import signatures as S

SETTINGS_URL = "/settings/mailboxes"


def render(settings: Any, *, mailbox: Callable[[], str], body: Callable[[], str],
           on_pick: Callable[[str], None]) -> Callable[[], None]:
    """A button that names the signature in use and offers the others. ``on_pick`` gets the
    text with the picked one. Returns what names the signature of the text as it is now on the
    button; call it once the text field exists, and whenever the text changes."""
    with ui.button(icon="draw").props(
            'flat dense no-caps color=none aria-haspopup="true" data-testid=signature-menu').classes(
            "mf-sigpick") as button:
        menu = ui.menu().classes("mf-menu").props('anchor="bottom right" self="top right"')

    def _pick(name: str) -> None:
        on_pick(S.choose(settings, mailbox(), body(), name))
        _paint()

    def _paint() -> None:
        if button.is_deleted:
            return
        found, now = S.choices(settings, mailbox()), S.chosen(settings, mailbox(), body())
        button.set_text("Signature" if not found else "No signature" if now == S.NONE else f"Signature: {now}")

    def _fill() -> None:
        found, now = S.choices(settings, mailbox()), S.chosen(settings, mailbox(), body())
        menu.clear()
        with menu:
            if found:
                for name in [*found, S.NONE]:
                    label = "No signature" if name == S.NONE else name
                    with ui.menu_item(on_click=lambda n=name: _pick(n)).classes("mf-entry").props(
                            f'role=menuitemradio aria-checked={str(name == now).lower()}') as item:
                        item._props["data-signature"] = name
                        ui.icon("check" if name == now else "", size="18px").style("width: 18px; margin-right: 10px")
                        with ui.column().style("gap: 0; min-width: 0; max-width: 260px"):
                            ui.label(label)
                            if name in found:
                                ui.label(" · ".join(found[name].split("\n"))).classes("mf-legend bb-clip-1")
                ui.separator()
            else:
                ui.label("No signature yet.").classes("mf-note").style("padding: 10px 14px 4px")
            ui.menu_item("Change signatures" if found else "Write one",
                         on_click=lambda: ui.navigate.to(SETTINGS_URL)).props("data-testid=signature-settings")

    menu.on("before-show", _fill)
    return _paint
