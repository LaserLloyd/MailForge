"""Contacts: the owner's address book. To, Cc and Bcc complete from it first."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from nicegui import ui

from .. import theme


def edit_dialog(store: Any, *, contact: Any = None, email: str = "", name: str = "", on_saved: Any = None) -> None:
    """Add a contact, or change ``contact``."""
    with ui.dialog() as dialog, ui.card().classes("bb-card").style("width: min(440px, 94vw); gap: 12px"):
        ui.label("Change contact" if contact is not None else "New contact").classes("mf-h")
        name_in = ui.input("Name", value=contact["name"] if contact is not None else name).props(
            "outlined dense autofocus data-testid=contact-name").classes("w-full")
        mail_in = ui.input("Email", value=contact["email"] if contact is not None else email).props(
            "outlined dense type=email data-testid=contact-email").classes("w-full")
        note_in = ui.textarea("Note", value=contact["note"] if contact is not None else "").props(
            "outlined dense autogrow").classes("w-full")
        problem = ui.label("").style("color: var(--danger-text); font-size: 13px").props("role=alert")
        problem.set_visibility(False)

        def _save() -> None:
            try:
                store.save_contact(mail_in.value, name_in.value, note_in.value,
                                   contact_id=contact["id"] if contact is not None else None)
            except ValueError as e:
                problem.set_text(str(e))
                problem.set_visibility(True)
                return
            dialog.close()
            ui.notify("Contact saved.", type="positive")
            if on_saved is not None:
                on_saved()

        for field in (name_in, mail_in):
            field.on("keydown.enter", _save)
        with ui.row().classes("w-full justify-end").style("gap: 8px"):
            ui.button("Cancel", on_click=dialog.close).props("flat no-caps")
            ui.button("Save", on_click=_save).props("unelevated no-caps color=primary data-testid=contact-save")
    dialog.on("hide", dialog.delete)
    dialog.open()


def render(store: Any) -> None:
    state = {"q": ""}
    with ui.element("div").classes("w-full mf-topbar"):
        ui.button("New contact", icon="person_add", on_click=lambda: edit_dialog(store, on_saved=_list.refresh)).props(
            "unelevated no-caps color=primary data-testid=contact-new")
        search = ui.input(placeholder="Search contacts", on_change=lambda e: (
            state.update(q=str(e.value or "")), _list.refresh())).props(
            'dense outlined clearable debounce=200 aria-label="Search contacts"').classes("mf-search")
        with search.add_slot("prepend"):
            ui.icon("search")

    def _remove(contact: Any) -> None:
        gone = store.delete_contact(contact["id"])
        _list.refresh()
        if gone is None:
            return

        def _undo() -> None:
            store.save_contact(gone["email"], gone["name"], gone["note"])
            bar.dismiss()
            _list.refresh()

        bar = ui.notification(f"Removed {gone['name'] or gone['email']}.", timeout=10, close_button="Close")
        with bar:
            ui.button("Undo", on_click=_undo).props("flat dense no-caps")

    @ui.refreshable
    def _list() -> None:
        rows = store.list_contacts(state["q"])
        if not rows and state["q"]:
            theme.empty("search_off", "No contact matches", "Try fewer words.")
            return
        if not rows:
            with theme.empty("contacts", "No contacts yet",
                             "Add people here, or from the More menu of a mail they sent you. Their names and "
                             "addresses then come up first when you write To, Cc or Bcc."):
                ui.button("New contact", icon="person_add",
                          on_click=lambda: edit_dialog(store, on_saved=_list.refresh)).props(
                    "unelevated no-caps color=primary")
            return
        with ui.element("div").classes("bb-card mf-list w-full"):
            for c in rows:
                _row(c)

    def _row(c: Any) -> None:
        with ui.element("div").classes("bb-row bb-row--still w-full").props("data-testid=contact-row"):
            with ui.row().classes("w-full items-center no-wrap").style("gap: 8px"):
                with ui.column().classes("col").style("gap: 2px; min-width: 0"):
                    ui.label(c["name"] or c["email"]).classes("bb-clip-1").style("font-weight: 650")
                    if c["name"]:
                        theme.copyable_address(c["email"], style="font-size: 13px; color: var(--text-secondary)")
                    if c["note"]:
                        ui.label(c["note"]).classes("mf-legend").style("white-space: pre-wrap")
                write = ui.button("Write", icon="edit", on_click=lambda: ui.navigate.to(
                    "/compose?" + urlencode({"to": c["email"]}))).props("outline dense no-caps color=primary")
                write._props["aria-label"] = f"Write to {c['name'] or c['email']}"
                with ui.button(icon="more_vert").props(
                        'flat round dense color=none aria-label="More for this contact" aria-haspopup="true"'):
                    with ui.menu():
                        ui.menu_item("Change", on_click=lambda: edit_dialog(store, contact=c, on_saved=_list.refresh))
                        ui.menu_item("Mail from them", on_click=lambda: ui.navigate.to(
                            "/mail?" + urlencode({"q": f"from:{c['email']}"})))
                        ui.menu_item("Mail to them", on_click=lambda: ui.navigate.to(
                            "/sent?" + urlencode({"q": c["email"]})))
                        ui.menu_item("Remove", on_click=lambda: _remove(c))

    _list()
