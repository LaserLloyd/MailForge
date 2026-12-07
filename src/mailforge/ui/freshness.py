"""Lists that re-check themselves when the person comes back to them.

A NiceGUI page is drawn once on the server. A list left open in another tab, a
second window or the DisPatch Emails frame keeps showing what was true when it
was drawn: a mail deleted, saved or marked Done somewhere else stays listed
there, with its old counts, until a manual reload. That is the "I deleted it
and it is still in the inbox" defect.

:func:`watch` closes it: when the page becomes visible or its window gets the
focus again (switching tabs or windows, clicking into the frame), the browser
asks the server to compare what the page shows with what is stored now, and the
page redraws its list only when they differ. A page restored from the browser's
back-forward cache is reloaded outright. Nothing polls: the check runs only on
a return, so an open page costs nothing while it sits there.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from nicegui import ui

log = logging.getLogger(__name__)

EVENT = "mf_return"

#: Fired at most once a second: switching back to a window fires both
#: ``visibilitychange`` and ``focus``.
RETURN_JS = """<script>
(function () {
  if (window.__mfReturnWatch) return;
  window.__mfReturnWatch = true;
  var last = 0;
  function fire() {
    var now = Date.now();
    if (now - last < 1000 || typeof window.emitEvent !== "function") return;
    last = now;
    window.emitEvent("%s");
  }
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible") fire();
  });
  window.addEventListener("focus", fire);
  window.addEventListener("pageshow", function (e) {
    if (e.persisted) window.location.reload();
  });
})();
</script>""" % EVENT


class Watch:
    """What the page last showed (a digest) and how to redraw it."""

    def __init__(self, digest: Callable[[], Any], refresh: Callable[[], None]) -> None:
        self._digest = digest
        self._refresh = refresh
        self.shown = self._safe_digest()
        self.refreshes = 0

    def _safe_digest(self) -> Any:
        try:
            return self._digest()
        except Exception:  # noqa: BLE001 - a failed check must never break the page
            log.exception("freshness digest failed")
            return None

    def mark(self) -> None:
        """The page itself just redrew what changed: remember the new state."""
        self.shown = self._safe_digest()

    def check(self, _event: Any = None) -> bool:
        """Redraw when the stored state differs from what the page shows.
        Returns True when it redrew."""
        now = self._safe_digest()
        if now is None or now == self.shown:
            return False
        self.shown = now
        self.refreshes += 1
        try:
            self._refresh()
        except Exception:  # noqa: BLE001
            log.exception("freshness refresh failed")
        return True


def watch(digest: Callable[[], Any], refresh: Callable[[], None]) -> Watch:
    """Re-check this page on every return; see the module docstring.

    ``digest()`` returns a comparable value for what the page shows (row ids and
    their states, counts); ``refresh()`` redraws it. Call :meth:`Watch.mark`
    after the page redrew itself following one of its own actions."""
    w = Watch(digest, refresh)
    ui.add_head_html(RETURN_JS)
    ui.on(EVENT, w.check)
    return w
