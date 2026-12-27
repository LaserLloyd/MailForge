"""The order of the navigation menu: default, saved choice, landing page.

The owner arranges the menu (drag on a desktop, Move up / Move down buttons
anywhere, as the bot list in the DisPatch chat app does). The order is a JSON
list of item keys kept in the app database (``triage_meta``), so every device and
every restart sees the same menu. The app opens on the FIRST item of that order.

Rules, all in :func:`resolve_order`: an item an older version had maps to its successor
(:data:`LEGACY_KEYS`), any other unknown key is ignored, a repeated key counts once, an item the saved list does not
know (a newer version added it) goes right after the nearest item that precedes it in the
default order and is present (first, when none is), and an
unreadable value falls back to the default. The menu can never end up empty.
"""

from __future__ import annotations

import json
from typing import Any

META_KEY = "nav_order"

#: Menu items a version before 0.10.0.dev2 had, and what they became in a saved order:
#: the new key that takes their place, or None when the item is gone (its page is a
#: button on the Inbox, or a redirect). The first of several old items that map to the
#: same new one sets its place.
LEGACY_KEYS: dict[str, str | None] = {
    "dashboard": "inbox", "new": "inbox", "later": "inbox", "done": "inbox",
    "outbox": "sent", "drafts": None, "compose": None,
}


def default_keys(nav: list[tuple[str, str, str, str]]) -> list[str]:
    return [entry[0] for entry in nav]


def resolve_order(saved: str | list[str] | None, nav: list[tuple[str, str, str, str]]) -> list[str]:
    """The full, valid key order for ``nav`` given a saved value (or ``None``)."""
    default = default_keys(nav)
    if isinstance(saved, str):
        try:
            saved = json.loads(saved)
        except ValueError:
            saved = None
    if not isinstance(saved, list):
        return default
    known = set(default)
    out: list[str] = []
    for key in saved:
        if isinstance(key, str) and key not in known:
            key = LEGACY_KEYS.get(key)  # an item an older version had: its successor, or nothing
        if isinstance(key, str) and key in known and key not in out:
            out.append(key)
    for i, key in enumerate(default):  # in default order, so new neighbours chain
        if key not in out:
            before = next((k for k in reversed(default[:i]) if k in out), None)
            out.insert(out.index(before) + 1 if before is not None else 0, key)
    return out


def load_order(store: Any, nav: list[tuple[str, str, str, str]]) -> list[str]:
    try:
        raw = store.triage_meta(META_KEY) if store is not None else None
    except Exception:  # noqa: BLE001 - a menu must render even if the database hiccups
        raw = None
    return resolve_order(raw, nav)


def save_order(store: Any, keys: list[str]) -> None:
    if store is not None:
        store.set_triage_meta(META_KEY, json.dumps(list(keys)))


def reset_order(store: Any) -> None:
    """Back to the default order (an empty value reads as "not set")."""
    if store is not None:
        store.set_triage_meta(META_KEY, "")


def move(keys: list[str], key: str, step: int) -> list[str]:
    """``key`` one place up (``-1``) or down (``+1``); the ends stay put."""
    out = list(keys)
    if key not in out:
        return out
    i = out.index(key)
    j = i + step
    if 0 <= j < len(out):
        out[i], out[j] = out[j], out[i]
    return out


def move_to(keys: list[str], key: str, target: str) -> list[str]:
    """Drop ``key`` onto ``target``: it takes the target's place, the rest shift."""
    out = list(keys)
    if key not in out or target not in out or key == target:
        return out
    out.remove(key)
    out.insert(out.index(target) + (1 if keys.index(key) < keys.index(target) else 0), key)
    return out


def landing_route(store: Any, nav: list[tuple[str, str, str, str]]) -> str:
    """Where the app opens: the route of the first item in the owner's order."""
    first = load_order(store, nav)[0]
    return next(route for key, _l, _i, route in nav if key == first)
