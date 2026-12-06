"""Addresses the menu used to have, and where they lead now (S9b).

The menu went from 13 entries to 6 (theme.NAV). Bookmarks, links in other tools and
DisPatch's Emails tab still use the old addresses, so each one redirects, query string
and all (a one-shot ``?token=`` launch link keeps working through the hop).

====================  ==========================================================
old address           now
====================  ==========================================================
/dashboard            /  (the Inbox; mailbox switcher with counts in its header)
/drafts               /mail?ready=1  (the Inbox filtered to "Draft ready")
/detail/<id>          the mail's reader with the draft open (``/mail/<m>?draft=open``),
                      or ``/compose?draft_id=<id>`` for a draft with no source mail
/outbox               /sent  (same ``view`` and ``page``)
/outbox/<kind>/<id>   /sent/<kind>/<id>
====================  ==========================================================

``/mail?filter=new|later|done|archived``, ``/spam``, ``/taxes``, ``/compose`` and
``/settings/...`` are not old: they keep their addresses. ``/detail/<id>`` needs the
store, so it is a page behind the sign-in gate (:func:`draft_target`).
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qsl, quote, urlencode


def _with_query(path: str, query: str, **extra: str) -> str:
    pairs = [(k, v) for k, v in parse_qsl(query or "", keep_blank_values=True) if k not in extra]
    pairs += list(extra.items())
    return path + ("?" + urlencode(pairs) if pairs else "")


def redirect_target(path: str, query: str = "") -> str | None:
    """Where a store-free old address now lives, or None when ``path`` is not one."""
    path = path.rstrip("/") or "/"
    if path == "/dashboard":
        return _with_query("/", query)
    if path == "/drafts":
        return _with_query("/mail", query, ready="1")
    if path == "/outbox":
        return _with_query("/sent", query)
    if path.startswith("/outbox/") and len(path) > len("/outbox/"):
        return _with_query("/sent/" + path[len("/outbox/"):], query)
    return None


def draft_target(store: Any, draft_id: int) -> str:
    """Where the old ``/detail/<id>`` page lives now. An unknown draft opens the Inbox."""
    try:
        row = store.get_draft(int(draft_id))
    except Exception:  # noqa: BLE001 - a bookmark must never crash
        row = None
    if row is None:
        return "/"
    mid = row["message_id"]
    if mid:
        return f"/mail/{int(mid)}?draft=open"
    return "/compose?" + urlencode({"draft_id": int(draft_id)})


OLD_PATHS = ("/dashboard", "/drafts", "/outbox")
__all__ = ["redirect_target", "draft_target", "OLD_PATHS", "quote"]
