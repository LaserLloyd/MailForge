"""Autosave for both editors: the compose page and the reply under a mail.

About a second after the last change the editor's own ``write`` puts the text in the
working copy (``Store.autosave_draft``). Writes run on the event loop, so there is one at
a time. Nothing here sends, and nothing here touches a draft's saved text.

``rev`` is the draft's ``edit_rev``: every write of the owner names the number it started
from. When another window wrote first the store refuses, autosave stops and the person
chooses. A failed write is said in words; the text stays in the field.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from datetime import datetime
from typing import Any, Callable

from nicegui import ui

from ..db.draft_work_store import DraftConflict
from . import settings_kit as kit

log = logging.getLogger(__name__)

DELAY_S = 1.0
#: Autosaves that found the database busy before the person is told.
_BUSY_TRIES = 10
_TICK_S = 0.25
_clock: Callable[[], float] = time.monotonic

#: One per page. The browser asks before leaving only when the last save failed, or when
#: something was typed while the connection was down and no save has been confirmed since.
#: ``.mf-autosave`` marks the editors whose typing counts.
_BROWSER = """(() => {
  if (!window.mfLeave) {
    window.mfLeave = {failed: false, unsent: false};
    document.addEventListener('input', (e) => {
      if (e.target.closest && e.target.closest('.mf-autosave') && !(window.socket && window.socket.connected))
        window.mfLeave.unsent = true;
    }, true);
    window.addEventListener('beforeunload', (e) => {
      if (window.mfLeave.failed || window.mfLeave.unsent) { e.preventDefault(); e.returnValue = ''; }
    });
  }
  window.mfLeave.failed = false;
  window.mfLeave.unsent = false;
})()"""


def _flags_js(failed: bool) -> str:
    value = "true" if failed else "false"
    return f"if (window.mfLeave) {{ window.mfLeave.failed = {value}; window.mfLeave.unsent = false; }}"


class Autosave:
    """``write()`` saves what the editor shows, naming ``self.rev``, and returns the new
    number. ``on_load`` shows the other window's version, ``on_keep`` keeps this text as
    a new draft."""

    def __init__(
        self,
        write: Callable[[], int],
        *,
        rev: int = 0,
        on_load: Callable[[], Any],
        on_keep: Callable[[], Any],
    ) -> None:
        self.write = write
        self.rev = int(rev)
        self.on_load = on_load
        self.on_keep = on_keep
        self.dirty = False
        self.held = False
        self.stopped = False
        self.failed = ""
        self.conflict = ""
        self._changed_at = 0.0
        self._busy = 0
        self._client: Any = None
        self._els: dict[str, Any] = {}

    # ------------------------------------------------------------------ page
    def render(self) -> None:
        """The status line with "Try again", and the box for a conflict. Also flushes
        when the page's connection goes."""
        self._client = ui.context.client
        with ui.column().classes("mf-save").style("gap: 4px"):
            with ui.row().classes("items-center").style("gap: 8px"):
                status = ui.label("").classes("mf-save__status").props(
                    "role=status data-testid=save-status")
                retry = ui.button("Try again", on_click=self.save_now).props(
                    "flat dense no-caps color=primary data-testid=save-retry")
                retry.set_visibility(False)
            box = ui.column().classes("mf-save__conflict").style("gap: 6px").props(
                "role=alert data-testid=save-conflict")
            with box:
                words = ui.label("").style("color: var(--danger-text); font-weight: 700")
                with ui.row().classes("items-center").style("gap: 8px"):
                    load = ui.button("Load the other version", on_click=self.on_load).props(
                        "outline dense no-caps color=primary data-testid=save-load-other")
                    ui.button("Keep mine as a new draft", on_click=self.on_keep).props(
                        "outline dense no-caps color=primary data-testid=save-keep-mine")
            box.set_visibility(False)
        timer = ui.timer(_TICK_S, self._tick, active=False)
        self._els = {"status": status, "retry": retry, "box": box, "words": words,
                     "load": load, "timer": timer}
        self._client.on_disconnect(self.flush)
        ui.run_javascript(_BROWSER)

    def _el(self, name: str) -> Any:
        element = self._els.get(name)
        return None if element is None or element.is_deleted else element

    def _js(self, script: str) -> None:
        if self._client is None:
            return
        try:
            self._client.run_javascript(script)
        except Exception as e:  # noqa: BLE001 - the page is gone
            log.debug("autosave: page is gone: %s", e)

    def _timer(self, on: bool) -> None:
        timer = self._el("timer")
        if timer is not None:
            timer.activate() if on else timer.deactivate()

    def _say(self, text: str, *, bad: bool = False) -> None:
        status, retry = self._el("status"), self._el("retry")
        if status is not None:
            status.set_text(text)
            status.style(
                "color: var(--danger-text); font-weight: 700" if bad
                else "color: var(--text-tertiary); font-weight: 400")
        if retry is not None:
            retry.set_visibility(bad)

    def _show_conflict(self) -> None:
        box = self._el("box")
        if box is None:
            return
        box.set_visibility(bool(self.conflict))
        if not self.conflict:
            return
        changed = self.conflict == "changed"
        self._el("words").set_text(
            "This draft was changed in another window." if changed
            else "This draft was already sent or deleted.")
        self._el("load").set_visibility(changed)

    # ------------------------------------------------------------------ changes
    def touch(self) -> None:
        """The person changed something."""
        if self.stopped:
            return
        self.dirty = True
        self._changed_at = _clock()
        if not self.conflict:
            self._timer(True)

    def _tick(self) -> None:
        if not self.dirty or self.held or self.stopped or self.conflict:
            self._timer(False)
        elif _clock() - self._changed_at >= DELAY_S:
            self._timer(False)
            self.save_now(patient=True)

    def save_now(self, _event: Any = None, *, patient: bool = False) -> bool:
        """Write now if anything is unsaved; True when nothing is left unsaved.
        ``patient``: a busy database is tried again a second later before it is a failure."""
        if self.stopped or not self.dirty:
            return True
        if self.conflict:
            return False
        try:
            rev = self.write()
        except DraftConflict as e:
            self.set_conflict(e.reason)
            return False
        except Exception as e:  # noqa: BLE001
            if patient and self._busy < _BUSY_TRIES and isinstance(e, sqlite3.OperationalError) \
                    and "locked" in str(e):
                self._busy += 1
                self._changed_at = _clock()
                self._timer(True)
                return False
            log.warning("autosave failed: %s", type(e).__name__)
            self.failed = str(e).strip().rstrip(".") or type(e).__name__
            self._say(
                f"Not saved: {self.failed}. Your text is still here. Try again, "
                "or copy it before you leave.", bad=True)
            self._js(_flags_js(True))
            return False
        self.saved(rev)
        return True

    def saved(self, rev: int) -> None:
        """A write went through (autosave, Save draft or the save before a send)."""
        self.rev = int(rev)
        self.dirty = False
        self._busy = 0
        self.failed = self.conflict = ""
        self._say(f"Saved {datetime.now().strftime('%H:%M')}")
        self._show_conflict()
        self._js(_flags_js(False))

    def set_conflict(self, reason: str) -> None:
        self.conflict = reason
        self.dirty = True
        self._timer(False)
        self._say("Not saved.", bad=True)
        retry = self._el("retry")
        if retry is not None:
            retry.set_visibility(False)  # trying again would be refused again
        self._show_conflict()
        self._js(_flags_js(True))

    def why_not(self) -> str:
        """Why the text cannot be saved, for a page that has to refuse to leave."""
        if self.conflict:
            return "This draft was changed, sent or deleted somewhere else. Choose what to keep."
        return f"Your text could not be saved: {self.failed or 'unknown reason'}."

    # ------------------------------------------------------------------ control
    def flush(self) -> bool:
        """For leaving. While the Send dialog is open nothing is written: the send saves."""
        if self.held:
            return not self.dirty
        return self.save_now()

    def hold(self) -> None:
        self.held = True
        self._timer(False)

    def release(self) -> None:
        self.held = False
        if self.dirty and not self.stopped and not self.conflict:
            self._timer(True)

    def stop(self) -> None:
        """After a send or a discard: never write again."""
        self.stopped = True
        self.dirty = False
        self.failed = self.conflict = ""
        self._timer(False)
        self._say("")
        self._show_conflict()
        self._js(_flags_js(False))

    def resume(self, rev: int = 0) -> None:
        """Start again on another draft (or on a clean form)."""
        self.stopped = self.held = self.dirty = False
        self.failed = self.conflict = ""
        self.rev = int(rev)
        self._say("")
        self._show_conflict()


class EditorPart(kit.Part):
    """An editor's text in the save bar: it waits while the text differs from what it was when
    the page opened or Save was last pressed. Autosave keeps its own copy meanwhile.

    ``read()`` gives the fields as they are, ``restore(values)`` puts them back (and saves),
    ``on_save()`` is the Save action; both give the reason when they could not."""

    asks_on_leave = False  # autosave has the text already

    def __init__(self, bar: kit.SaveBar, saver: Autosave, *, read: Callable[[], tuple[str, ...]],
                 restore: Callable[[tuple[str, ...]], str | None], on_save: Callable[[], str | None],
                 editable: Callable[[], bool] = lambda: True) -> None:
        self.bar, self.saver, self.read = bar, saver, read
        self._restore, self._save, self.editable = restore, on_save, editable
        self.baseline = read()
        bar.add("editor", self)

    def rebase(self) -> None:
        """What the editor shows now counts as saved."""
        self.baseline = self.read()
        self.bar.draw()

    def count(self) -> int:
        if self.saver.stopped or not self.editable():
            return 0
        return int([v.strip() for v in self.read()] != [v.strip() for v in self.baseline])

    def message(self) -> str:
        if self.saver.failed or self.saver.conflict:
            return "Changed. Not saved yet."
        return "Changed. A copy is saved by itself."

    async def save(self) -> str | None:
        reason = self._save()
        if reason is None:
            self.baseline = self.read()
        return reason

    def discard(self) -> str | None:
        return self._restore(self.baseline)
