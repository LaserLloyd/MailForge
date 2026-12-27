"""A To, Cc or Bcc field that completes the address being typed.

The list is a plain listbox under the field, not a Quasar menu: a menu takes the focus
away from the input, and typing must go on while suggestions are shown. Suggestions come
from ``Store.suggest_recipients`` (never from mail that only came in).
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable, Iterable

from nicegui import ui

from . import presend

log = logging.getLogger(__name__)

#: Runs in the browser: only while the list has options are the keys taken from the
#: field, so Enter and Tab do what they always do otherwise.
_KEYS_JS = """(e) => {
  const box = e.target.closest('.mf-addr');
  if (!box || !box.querySelector('[role=option]')) return;
  if (!['ArrowDown', 'ArrowUp', 'Enter', 'Tab', 'Escape'].includes(e.key) || (e.key === 'Tab' && e.shiftKey)) return;
  if (['Enter', 'Tab'].includes(e.key) && !box.querySelector('[aria-selected=true]')) return;
  e.preventDefault();
  e.stopPropagation();
  emit(e.key);
}"""
_PART = re.compile(r"[,;]")
_COMPLETE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s.]{2,}")


def split_last(value: str) -> tuple[str, str]:
    """``(what stays, the part being typed)`` of a comma-separated field."""
    cut = max((m.end() for m in _PART.finditer(value or "")), default=0)
    return (value or "")[:cut], (value or "")[cut:].strip()


class AddressField:
    """``field.input`` is the ``ui.input``; ``on_change(value)`` runs on every change."""

    def __init__(
        self,
        store: Any,
        label: str,
        *,
        value: str,
        testid: str,
        on_change: Callable[[str], None],
        others: Callable[[], Iterable[str]],
    ) -> None:
        self.store = store
        self.others = others
        self.items: list[tuple[str, str]] = []
        self.at = 0
        self._on_change = on_change
        with ui.element("div").classes("mf-addr w-full") as self.box:
            self.input = ui.input(
                label, value=value, on_change=lambda e: self._changed(e.value or "")
            ).props(f"outlined dense autocomplete=off data-testid={testid}").classes("w-full")
            self.list = ui.element("div").classes("mf-addr__list").props(
                f"role=listbox data-testid=addr-suggest aria-label=\"Suggestions for {label}\"")
        self.list.set_visibility(False)
        self.input.on("keydown", self._key, js_handler=_KEYS_JS)
        self.input.on("blur", lambda _e: self.close())
        # keeps the focus in the field while a suggestion is clicked or tapped
        self.list.on("mousedown", js_handler="(e) => e.preventDefault()")

    @property
    def value(self) -> str:
        return str(self.input.value or "")

    def _changed(self, value: str) -> None:
        self._on_change(value)
        self._suggest(value)

    def _suggest(self, value: str) -> None:
        kept, typed = split_last(value)
        items: list[tuple[str, str]] = []
        if typed:
            used = [a for text in (kept, *self.others()) for a in presend.split_recipients(text)]
            try:
                items = self.store.suggest_recipients(typed, exclude=used)
            except Exception as e:  # noqa: BLE001 - completion is a help, never a blocker
                log.warning("address suggestions failed: %s", type(e).__name__)
        if typed.lower() in [a.lower() for a, _n in items]:
            items = []  # typed in full: nothing left to complete
        # An address that is already complete is never swapped by Tab or Enter alone.
        self.items, self.at = items, -1 if _COMPLETE.fullmatch(typed) else 0
        self._draw()

    def _draw(self) -> None:
        self.list.clear()
        with self.list:
            for i, (address, name) in enumerate(self.items):
                on = "true" if i == self.at else "false"
                row = ui.element("div").classes("mf-addr__option").props(
                    f"role=option aria-selected={on} data-testid=addr-option").mark("addr-option")
                with row:
                    ui.label(address).classes("mf-addr__address")
                    if name:
                        ui.label(name).classes("mf-legend")
                row.on("click", lambda _e, n=i: self.pick(n))
        self.list.set_visibility(bool(self.items))

    def pick(self, index: int) -> None:
        if not 0 <= index < len(self.items):
            return
        kept, _typed = split_last(self.value)
        address = self.items[index][0]
        self.close()
        self.input.value = (kept.rstrip() + " " if kept.strip() else "") + address + ", "

    def close(self) -> None:
        if self.items:
            self.items = []
            self._draw()

    def _key(self, event: Any) -> None:
        key = event.args if isinstance(event.args, str) else ""
        if not self.items:
            return
        if key in ("Enter", "Tab"):
            self.pick(self.at)
        elif key == "Escape":
            self.close()
        elif key in ("ArrowDown", "ArrowUp"):
            step = 1 if key == "ArrowDown" else -1
            self.at = (max(self.at, 0) + step if self.at >= 0 or step < 0 else 0) % len(self.items)
            self._draw()
