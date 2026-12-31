"""Shared UI theme + app shell — see docs/STYLE-GUIDE.md (the canonical guide).

Colours come from the shared theme folder static/ui-theme/ (a copy of
ThemeForge, written by its refresh command — never edited here; docs/UI.md). This module writes only layout
and component styles, and those read contract tokens alone, so they follow
whichever theme is picked. A labeled
navigation drawer (with the theme picker at its foot), flat cards with 1px
borders, system font fallbacks (the UI must work fully offline).

Pages wrap their content in :func:`shell`:

    with theme.shell("inbox", title="Inbox", bridge=bridge):
        ...page content...

which applies the palette, builds the icon sidebar + header (with a live
LM Studio health dot when a bridge is provided), and yields a centered
content column. Security shell (auth gating, Host guard) stays in app.py —
this module is presentation only.
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from nicegui import background_tasks, ui

from . import pwa

log = logging.getLogger(__name__)

# (key, label, material icon, route) — order = the DEFAULT sidebar order; the owner's
# own order (ui/nav_order.py) wins. Eight entries: the Inbox page holds the New /
# Later / Done views; the old menu items (Dashboard, New, Later, Done, AI Review, Compose,
# Outbox) are redirects or buttons on those pages (ui/old_routes.py, nav_order.LEGACY_KEYS).
NAV: list[tuple[str, str, str, str]] = [
    ("inbox", "Inbox", "inbox", "/mail?filter=now"),
    ("drafts", "Drafts", "edit_note", "/drafts"),
    ("saved", "Saved", "bookmark", "/mail?filter=archived"),
    ("sent", "Sent", "send", "/sent"),
    ("folders", "Folders", "folder", "/folders"),
    ("contacts", "Contacts", "contacts", "/contacts"),
    ("spam", "Spam and held", "gpp_maybe", "/spam"),
    ("taxes", "Taxes", "receipt_long", "/taxes"),
    ("settings", "Settings", "settings", "/settings"),
]

#: Page keys that highlight a menu entry other than their own.
ACTIVE_ALIASES: dict[str, str] = {
    "new": "inbox", "later": "inbox", "done": "inbox", "mail": "inbox", "dashboard": "inbox",
    "compose": "inbox", "outbox": "sent",
}

# The themes come from the shared folder static/ui-theme/: a copy of ThemeForge,
# written by its refresh command and never edited here (docs/UI.md). It is
# served at THEME_URL with no-cache, so a refreshed folder is live on the next page load. MailForge's
# own settings for it (the picker's themes, the default, the storage key) live
# in ONE place, the forgeui.json manifest: THEME_SETTINGS reads them and writes
# them onto the runtime's <script> tag; a theme added there needs a restart.
THEME_DIR = Path(__file__).resolve().parent / "static" / "ui-theme"
THEME_URL = "/mf-theme"
#: The manifest as installed: a byte copy of the repository-root forgeui.json that
#: travels with the package (the wheel, the container image and the frozen build have
#: no repository root). tests/unit/test_forgeui_vendor.py fails if the two differ.
MANIFEST_PATH = Path(__file__).resolve().parent / "forgeui.json"
_MANIFEST: dict[str, Any] = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
THEME_SETTINGS: dict[str, Any] = dict(_MANIFEST["settings"])
#: App-owned stylesheets the manifest lists under extra_files (loaded after the adapter).
THEME_EXTRA_CSS: tuple[str, ...] = tuple(t for t in _MANIFEST.get("extra_files", {}) if t.endswith(".css"))


def theme_version() -> str:
    """The VERSION line of the theme folder this build carries ('' if missing)."""
    try:
        return (THEME_DIR / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _theme_head() -> str:
    """Head tags for the theme folder: runtime first (blocking, so the theme is
    painted before anything else), then the base layer, the Quasar adapter,
    MailForge's own CSS, and the tokens + Quasar mapping last so they win ties."""
    v = THEME_SETTINGS
    extra = "".join(f'<link rel="stylesheet" href="{THEME_URL}/{rel}">\n' for rel in THEME_EXTRA_CSS)
    optional = "".join(
        f' data-{key.replace("_", "-")}="{v[key]}"' for key in ("default_dark", "default_light") if v.get(key)
    )
    return (
        f'<script src="{THEME_URL}/ui-theme.js"'
        f' data-themes="{",".join(v["themes"])}"'
        f' data-default="{v["default"]}"'
        f' data-storage-key="{v["storage_key"]}"{optional}></script>\n'
        f'<script src="{THEME_URL}/adapters/quasar.js"></script>\n'
        f'<link rel="stylesheet" href="{THEME_URL}/ui-theme-base.css">\n'
        f'<link rel="stylesheet" href="{THEME_URL}/ui-components.css">\n'  # the save bar, settings parts
        f"<style>{_CSS}</style>\n"
        f'<link rel="stylesheet" href="{THEME_URL}/ui-theme.css">\n'
        f'<link rel="stylesheet" href="{THEME_URL}/adapters/quasar.css">\n'
        f"{extra}"
    )


# MailForge's layout and component styles. Colours come ONLY from the theme
# folder's contract tokens (surface-*, text-*, accent*, border*, status
# *-text/-subtle/-border ...), so every theme drives them; never put a literal
# colour here.
_CSS = """
body, .q-page, .nicegui-content {
  background: var(--surface-0) !important;
  color: var(--text-primary);
  font-family: var(--font-sans);
}
html, body, .q-page-container, .nicegui-content { max-width: 100vw; }
.nicegui-content { padding: 16px 24px; }
.bb-menu-btn, .bb-back-row { display: none; }
.bb-header-note { white-space: nowrap; color: var(--text-secondary); font-size: 12.5px; }
.bb-drawer-note { display: none; color: var(--text-tertiary); padding: 8px 12px; }
.bb-page-title { font-size: 18px; font-weight: 700; letter-spacing: -0.01em; }
.q-header.bb-header { min-height: 56px; padding: 0 24px !important; gap: 10px; }
.bb-nav-rule { height: 1px; width: 100%; background: var(--border); margin: 6px 0; }
.bb-toolbar { gap: 12px; }
.bb-ai-drawer {
  background: var(--surface-1) !important;
  border-left: 1px solid var(--border);
}
.bb-chat-scroll { height: calc(100vh - 260px); overflow-y: auto; }
.bb-chat-message {
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 10px 12px;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.bb-chat-message--user { background: var(--bubble-user-bg); color: var(--bubble-user-text); }
.bb-chat-message--assistant { background: var(--bubble-assistant-bg); color: var(--bubble-assistant-text); }

/* theme picker (drawer foot) */
.bb-theme-picker {
  display: flex; align-items: center; gap: 8px;
  font-size: 12px; color: var(--text-secondary);
}
.bb-theme-picker select {
  flex: 1; min-width: 0;
  background: var(--surface-sunken); color: var(--text-primary);
  border: 1px solid var(--border-strong); border-radius: var(--radius-sm);
  padding: 4px 6px; font: inherit;
}

/* scrollbars */
::-webkit-scrollbar { width: 7px; height: 7px; }
::-webkit-scrollbar-track { background: transparent; }
::-webkit-scrollbar-thumb { background: var(--border-strong); border-radius: 4px; }
::-webkit-scrollbar-thumb:hover { background: var(--text-tertiary); }

/* header + sidebar chrome */
.q-header.bb-header {
  background: var(--surface-1) !important;
  border-bottom: 1px solid var(--border);
}
.q-drawer {
  background: var(--surface-1) !important;
  border-right: 1px solid var(--border);
}
.bb-nav-btn {
  width: 100%; min-height: 42px;
  border-radius: var(--radius-md);
  color: var(--text-secondary);
  justify-content: flex-start;
  padding: 0 12px;
  position: relative;
}
.bb-nav-btn:hover { background: var(--surface-3); color: var(--text-primary); }
.bb-nav-drop { outline: 2px dashed var(--accent); outline-offset: -2px; }
.bb-nav-arrange-btn { font-size: 12.5px; color: var(--text-tertiary); }
.bb-nav-btn--active, .bb-nav-btn--active:hover { background: var(--accent-subtle); color: var(--text-primary); }
.bb-nav-btn--active .q-icon { color: var(--text-link); }
.bb-nav-btn--active::after { content: ""; position: absolute; left: 0; top: 10px; bottom: 10px; width: 3px;
  border-radius: 3px; background: var(--accent); }
.bb-logo {
  width: 42px; height: 42px;
  flex: 0 0 42px;
  display: flex; align-items: center; justify-content: center;
  user-select: none;
}
.bb-logo img { width: 42px; height: 42px; display: block; }
.bb-brand-name { font-weight: 800; letter-spacing: -0.02em; }
.bb-nav-btn .q-icon { margin-right: 8px; }
.bb-nav-btn .q-btn__content { width: 100%; justify-content: flex-start; }
.bb-main-column > * { max-width: var(--mf-page, none); }
.bb-main-column { min-width: 0; container: page / inline-size; }
.bb-row--selected { border-color: var(--accent); background: var(--accent-subtle); }
.bb-reader-window {
  background: var(--surface-0) !important;
  color: var(--text-primary);
  padding: 0 !important;
}
.bb-reader-window-header {
  position: sticky; top: 0; z-index: 2;
  background: var(--surface-1);
  border-bottom: 1px solid var(--border);
}
.bb-reader-window-content { max-width: 920px; margin: 0 auto; }
.bb-markdown { overflow-wrap: anywhere; line-height: 1.62; }
.bb-markdown h1, .bb-markdown h2, .bb-markdown h3 { margin: 1em 0 .45em; }
/* email headings stay email-sized (resets removed the browser scale) */
.bb-markdown h1 { font-size: 1.45rem; font-weight: 800; }
.bb-markdown h2 { font-size: 1.25rem; font-weight: 700; }
.bb-markdown h3 { font-size: 1.1rem;  font-weight: 700; }
.bb-markdown ul { list-style: disc; padding-left: 1.5em; margin: .5em 0; }
.bb-markdown ol { list-style: decimal; padding-left: 1.5em; margin: .5em 0; }
.bb-markdown blockquote {
  border-left: 3px solid var(--border-strong);
  padding-left: 12px; margin: .6em 0;
  color: var(--text-secondary);
}
.bb-markdown p { margin: .6em 0; }
.bb-markdown table { border-collapse: collapse; max-width: 100%; overflow-x: auto; }
.bb-markdown th, .bb-markdown td { border: 1px solid var(--border); padding: 7px 9px; }
.bb-sticky-actions {
  position: sticky; bottom: 8px; z-index: 2;
  background: color-mix(in srgb, var(--surface-1) 96%, transparent);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 9px 12px;
}

/* cards */
.bb-card {
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  box-shadow: none;
  color: var(--text-primary);
  min-width: 0;
}
.bb-card .q-card__section { padding: 14px 16px; }

/* list rows (inbox) */
.bb-row {
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 12px 16px;
  cursor: pointer;
  overflow: hidden;
  transition: background 0.12s ease, border-color 0.12s ease;
}
.bb-row:hover { background: var(--surface-3); border-color: var(--border-strong); }
.bb-row .col, .bb-row .q-column { min-width: 0; }
.bb-row .q-label { max-width: 100%; }

/* subjects: NEVER single-line-ellipsized — wrap up to 2 lines in lists
   (full subject in a tooltip), unlimited wrap in readers. */
.bb-subject {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  overflow-wrap: anywhere;
  white-space: normal;
  line-height: 1.35;
}
.bb-subject--full { white-space: normal; overflow-wrap: anywhere; }
.bb-copy-addr { cursor: pointer; }
.bb-copy-addr:hover { text-decoration: underline dotted; }
.bb-clip-1 {
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}

/* chat-style bubbles (detail page) */
.bb-bubble {
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 12px 15px;
  max-width: 100%;
}
.bb-bubble--bot { background: var(--bubble-assistant-bg); color: var(--bubble-assistant-text); border-bottom-left-radius: 4px; }
/* the reply being written: one panel, the text on the same ground as every other field */
.mf-editor { gap: 0; padding: 0; overflow: hidden; }
.mf-editor__head { width: 100%; padding: 12px 16px; gap: 6px; border-bottom: 1px solid var(--border); font-size: 13.5px; }
.mf-editor__line { gap: 6px 8px; color: var(--text-secondary); }
.mf-editor__text { width: 100%; padding: 4px 16px 12px; }
.mf-editor__text .q-field__native { min-height: 160px !important; font-size: 14.5px; line-height: 1.6; padding: 10px 0; }
.mf-editor__text .q-field__control { background: transparent !important; }
.mf-editor .mf-inset { margin: 0 16px 12px; width: calc(100% - 32px); }
.mf-editor__foot { width: 100%; padding: 10px 16px; border-top: 1px solid var(--border); background: var(--surface-2); gap: 8px; }

/* badges */
.bb-badge {
  display: inline-flex; align-items: center;
  padding: 2px 9px;
  border-radius: 999px;
  font-size: 11.5px; font-weight: 600;
  letter-spacing: 0.02em;
  border: 1px solid var(--border-strong);
  background: var(--surface-3);
  color: var(--text-secondary);
  white-space: nowrap;
}
.bb-badge--accent  { background: var(--accent-subtle); border-color: var(--accent); color: var(--text-link); }
/* Outline and text buttons put these colours on the page itself, so they need the text shade:
   the fill shade is 1.5:1 on Paper. Filled buttons keep the fill. */
.q-btn--outline, .q-btn--flat {
  --q-positive: var(--success-text) !important; --q-negative: var(--danger-text) !important;
  --q-warning: var(--warning-text) !important;
}
.bb-badge--success { background: var(--success-subtle); border-color: var(--success-border); color: var(--success-text); }
.bb-badge--error   { background: var(--danger-subtle); border-color: var(--danger-border); color: var(--danger-text); }
.bb-badge--warning { background: var(--warning-subtle); border-color: var(--warning-border); color: var(--warning-text); }

/* stat chips */
.bb-stat {
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 10px 18px;
  min-width: 110px;
}
.bb-stat .bb-stat-n { font-size: 22px; font-weight: 700; line-height: 1.1; }
.bb-stat .bb-stat-l { font-size: 12.5px; color: var(--text-secondary); }

/* per-inbox tiles (dashboard) — header + grid of clickable metrics */
.bb-inbox-tile { flex: 1 1 320px; min-width: 0; padding: 14px; gap: 11px; }
.bb-metric-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(78px, 1fr));
  gap: 7px;
  width: 100%;
}
.bb-metric {
  background: var(--surface-1);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  padding: 8px 10px;
  min-width: 0;
  cursor: pointer;
  transition: background 0.12s ease, border-color 0.12s ease;
}
.bb-metric:hover { background: var(--surface-3); border-color: var(--accent); }
.bb-metric .bb-metric-n { font-size: 19px; font-weight: 700; line-height: 1.15; }
/* labels wrap to a second line rather than ellipsizing: "Needs r…" tells the
   reader nothing, and these six labels are the whole point of the tile. */
.bb-metric .bb-metric-l {
  font-size: 12px; color: var(--text-secondary);
  white-space: normal; overflow-wrap: break-word; line-height: 1.25;
}
/* an empty metric still navigates, but must not compete for attention */
.bb-metric--zero { opacity: 0.66; }
.bb-metric--zero .bb-metric-n { color: var(--text-tertiary); }

/* health dot */
.bb-dot { width: 9px; height: 9px; flex: 0 0 9px; border-radius: 50%; background: var(--text-tertiary); }
.bb-dot--up   { background: var(--success); }
.bb-dot--down { background: var(--danger); }
.bb-dot--warn { background: var(--warning); }
.bb-dot--busy { background: var(--accent-hover); animation: bb-pulse 1s ease-in-out infinite; }
@keyframes bb-pulse { 0%,100% { opacity: 1; } 50% { opacity: 0.35; } }

/* dashboard bulk-action strip: quiet until something is ticked */
.bb-bulkbar { transition: border-color 0.12s ease; }
.bb-bulkbar--active { border-color: var(--accent) !important; }

/* status in the header: a dot and its words; a tap says the rest */
.bb-status { display: inline-flex; align-items: center; gap: 2px; }
.bb-sync {
  display: inline-flex; align-items: center; gap: 8px; min-height: 32px;
  padding: 0 10px; border-radius: var(--radius-md); cursor: pointer;
}
.bb-sync:hover { background: var(--surface-3); }
.bb-sync:focus-visible { outline: 2px solid var(--focus-ring, var(--accent)); outline-offset: 2px; }
.bb-sync-btn { color: var(--text-secondary); }
.bb-sync-btn .q-icon { font-size: 20px; }
.bb-sync .bb-sync-text {
  font-size: 12.5px; color: var(--text-secondary); white-space: nowrap;
  max-width: 260px; overflow: hidden; text-overflow: ellipsis;
}
.bb-sync--error { background: var(--danger-subtle); }
.bb-sync--error .bb-sync-text { color: var(--danger-text); font-weight: 600; }
.bb-sync--warn { background: var(--warning-subtle); }
.bb-sync--warn  .bb-sync-text { color: var(--warning-text); font-weight: 600; }
.bb-sync--new { background: var(--accent-subtle); }
.bb-sync--new .bb-sync-text { color: var(--text-link); font-weight: 700; }

/* quasar component re-skin */
.q-field--outlined .q-field__control {
  background: var(--surface-sunken);
  border-radius: var(--radius-md);
}
.q-field--outlined .q-field__control:before { border-color: var(--border-strong); }
.q-textarea .q-field__native, .q-field__native, .q-field__input { color: var(--text-primary); }
.q-table { background: var(--surface-2); border-radius: var(--radius-md); }
.q-table th { color: var(--text-secondary); text-transform: none; letter-spacing: 0; font-size: 12.5px; }
.q-tab { text-transform: none; font-weight: 600; }
.q-btn { text-transform: none; border-radius: var(--radius-md); font-weight: 600; }
.q-expansion-item, .q-expansion-item__container { border-radius: var(--radius-md); }
code, pre, .q-code, .bb-mono { font-family: var(--font-mono); }
.nicegui-markdown pre, .nicegui-code, .q-card pre {
  background: var(--code-bg) !important;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
}
a { color: var(--text-link); }

/* ---- responsive layout -------------------------------------------------
   Navigation: the sidebar is a drawer below 1100 px (hamburger in the
   header); the page gets the full width.  Mail: list + reading pane sit
   side by side only while the page column is >= 780 px wide (list <= 380,
   pane >= ~420); narrower, the list and the open message take turns, with a
   Back control.  Reader pieces wrap by the width of THEIR container (the
   pane), so they behave the same on a phone and in a squeezed pane. */
@media (max-width: 1099px) {
  /* clip, not hidden: hidden would make each of these a scroll box and sticky bars inside
     them would never stick */
  html { overflow-x: hidden !important; }
  body, .q-page-container, .nicegui-content { overflow-x: clip !important; }
  .bb-menu-btn { display: inline-flex; }
  .q-header.bb-header { gap: 6px; padding: 0 12px !important; }
  .bb-sync { min-height: 44px; }
  .bb-sync-btn { min-width: 44px; min-height: 44px; }
  .q-btn { min-height: 44px; }
  .q-btn.q-btn--round { min-width: 44px; }
  .q-checkbox { min-height: 44px; }
  .q-btn-group .q-btn { padding: 0 14px; font-size: 13px; }
  .q-field--outlined .q-field__control { min-height: 44px; }
  .bb-toolbar { flex-wrap: wrap !important; }
  .bb-nav-btn { min-height: 44px; }
  .q-drawer { max-width: 86vw; }
}
@media (max-width: 760px) {
  .nicegui-content { padding: 12px !important; }
  .bb-sync:not(.bb-sync--error):not(.bb-sync--warn):not(.bb-sync--new) .bb-sync-text { display: none; }
  .bb-sync .bb-sync-text { max-width: 38vw; }
  .bb-header-note { display: none; }
  .bb-drawer-note { display: block; }
  .bb-toolbar { align-items: stretch !important; }
  .bb-toolbar .bb-toolbar-grow { width: 100% !important; max-width: none !important; }
  .bb-toolbar .bb-toolbar-grow.col { flex: 1 1 100% !important; }
  .bb-toolbar .q-tabs { width: 100% !important; max-width: 100% !important; overflow: hidden; }
  .bb-toolbar .q-tabs__content {
    justify-content: flex-start !important;
    overflow-x: auto !important;
  }
  .bb-stat { min-width: 0; flex: 1 1 120px; }
  .bb-row { padding: 11px 12px; }
  .bb-ai-drawer { width: min(94vw, 440px) !important; }
}
/* reader pieces, sized by the pane (or the page, on the full-page reader) */
@container (max-width: 599px) {
  .bb-sticky-actions { gap: 6px; padding: 8px; }
  .bb-sticky-actions > .q-btn { flex: 1 1 calc(50% - 6px); min-width: 0; }
  .bb-sticky-actions > .q-btn .q-btn__content { white-space: normal; text-align: center; }
}
/* rows that are "text left, status/actions right" stack when the container is narrow */
@container (max-width: 599px) {
  .bb-split, .bb-kv, .bb-notice { flex-wrap: wrap !important; }
  .bb-split > .col { flex: 1 1 100% !important; min-width: 0; }
  .bb-notice > .col { flex: 1 1 calc(100% - 40px) !important; min-width: 0; }
  .bb-notice > .q-icon { align-self: flex-start; }
  .bb-split > .col:first-child { flex-basis: 100% !important; }
  .bb-kv > :first-child { min-width: 0 !important; width: 100%; }
  .bb-split > .bb-clip-1, .bb-split > .col.bb-mono { flex: 1 1 100% !important; }
  .bb-notice > .q-btn { flex: 1 1 auto; }
  .bb-notice > .q-btn .q-btn__content { flex-wrap: nowrap; }
  .bb-notice > .col { order: 1; }
  .bb-notice > .q-btn { order: 2; }
}
/* long addresses / subjects wrap instead of pushing the page wide */
.bb-main-column, .bb-main-column .q-card, .bb-row, .bb-mail-pane { overflow-wrap: anywhere; }
.bb-main-column .q-btn, .bb-main-column .q-badge, .bb-badge { overflow-wrap: normal; }

/* ---- the mail page: one row of controls, the list, the open mail ------------------ */
.bb-main-column:has(.bb-mail-workspace) { gap: 12px !important; }
.mf-topbar { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.mf-topbar__views { flex: 0 1 auto; min-width: 0; display: flex; flex-wrap: wrap; align-items: center; }
.mf-topbar__views > .mf-active { flex: 1 1 100%; }
.mf-search { flex: 1 1 260px; min-width: 200px; }
.mf-search .q-field__prepend, .mf-search .q-field__append { padding: 0; }
.mf-search .q-btn { color: var(--text-tertiary); }
.mf-boxpick { flex: 0 1 200px; min-width: 150px; }
.mf-viewbar { gap: 4px; flex-wrap: nowrap; min-width: 0; }
.mf-tabs { gap: 2px; flex-wrap: nowrap; overflow-x: auto; scrollbar-width: none; min-width: 0; }
.mf-tabs__break { display: none; }
.mf-tabs::-webkit-scrollbar { display: none; }
.mf-tab.q-btn { border: 1px solid transparent; border-radius: var(--radius-md); background: transparent;
  color: var(--text-secondary); font-weight: 600; min-height: 38px; padding: 0 12px; flex-shrink: 0; }
.mf-tab.q-btn:hover { background: var(--surface-2); color: var(--text-primary); }
.mf-tab--on.q-btn, .mf-tab--on.q-btn:hover { background: var(--accent-subtle); color: var(--text-link); }
.mf-count { margin-left: 6px; font-size: 12px; font-weight: 600; color: var(--text-tertiary);
  font-variant-numeric: tabular-nums; }
.mf-tab--on .mf-count { color: inherit; }
.mf-filter.q-btn { border-color: var(--border-strong); margin-left: 4px; }
.mf-filter .q-icon { font-size: 18px; margin-right: 6px; }
.mf-active { gap: 6px; margin-top: 8px; }
.mf-active .mf-tab.q-btn { min-height: 32px; padding: 0 8px 0 12px; font-size: 13px; }
.mf-capnote { font-size: 12px; color: var(--text-tertiary); }

/* menus and the Filter panel */
@media (hover: none) { .q-tooltip { display: none; } }
.q-menu { background: var(--surface-2); color: var(--text-primary); border: 1px solid var(--border-strong);
  border-radius: var(--radius-md); }
.mf-menu { min-width: 220px; padding: 6px; }
.mf-panel__body { padding: 16px; gap: 18px; }
.mf-panel__group { gap: 8px; }
.mf-panel__title { font-size: 13px; font-weight: 650; color: var(--text-primary); }
.mf-panel__chips { gap: 6px; }
.mf-panel__chips .mf-tab.q-btn { min-height: 34px; padding: 0 11px; font-size: 13px; background: var(--surface-1);
  border-color: var(--border); }
.mf-panel__chips .mf-tab.q-btn:hover { border-color: var(--border-strong); background: var(--surface-3); }
.mf-panel__chips .mf-tab--on.q-btn { background: var(--accent-subtle); border-color: var(--accent); }
.mf-menu__title { padding: 6px 10px 4px; }
.mf-menu__foot { padding: 8px 10px 4px; max-width: 320px; }
.mf-menu__tags { gap: 6px; padding: 2px 10px 8px; max-width: 320px; }
.mf-menu__tags .q-item.mf-chip { min-height: 30px; padding: 0 11px; font-size: 12.5px; }
.mf-menu .q-item:not(.mf-chip) { min-height: 40px; border-radius: var(--radius-sm); }
.mf-entry.q-item { display: flex; align-items: center; gap: 12px; padding: 6px 10px; }
.mf-entry > .q-item__section { display: flex; flex-direction: row; flex-wrap: nowrap; align-items: center;
  gap: 12px; width: 100%; }
.mf-entry .q-icon { color: var(--text-secondary); min-width: 20px; }
.mf-entry__text { gap: 0; flex: 1 1 auto; min-width: 0; font-size: 14px; }
.mf-entry--danger, .mf-entry--danger .q-icon { color: var(--danger-text); }
.mf-entry--on { background: var(--accent-subtle); color: var(--text-link); }
.mf-entry--on .q-icon { color: inherit; }

/* chips: small facts on a row, each with its words */
.mf-chip { display: inline-flex; align-items: center; gap: 3px; padding: 1px 8px; border-radius: 999px;
  font-size: 11.5px; font-weight: 600; border: 1px solid var(--border); background: var(--surface-3);
  color: var(--text-secondary); white-space: nowrap; }
.mf-chip--money { background: var(--success-subtle); border-color: var(--success-border); color: var(--success-text); }
.mf-chip--due { background: var(--warning-subtle); border-color: var(--warning-border); color: var(--warning-text); }
.mf-chip--spam { background: var(--danger-subtle); border-color: var(--danger-border); color: var(--danger-text); }
.mf-chip--agent, .mf-chip--back { background: var(--info-subtle); border-color: var(--info-border); color: var(--info-text); }
.mf-chip--place { border-style: dashed; color: var(--text-primary); font-weight: 700; }
.mf-needs--reply { background: var(--accent-subtle); border-color: var(--accent); color: var(--text-link); }
.mf-needs--pay { background: var(--warning-subtle); border-color: var(--warning-border); color: var(--warning-text); }
.mf-needs--file { background: var(--success-subtle); border-color: var(--success-border); color: var(--success-text); }
.mf-needs--fyi { background: var(--surface-3); border-color: var(--border-strong); color: var(--text-secondary); }
.mf-needs--junk { background: var(--surface-3); border-color: var(--border); color: var(--text-secondary); }
a.mf-chip--draft { text-decoration: none; background: var(--info-subtle); border-color: var(--info-border);
  color: var(--info-text); }
a.mf-chip--draft:hover { border-color: var(--accent); }
.mf-acct { display: inline-flex; align-items: center; gap: 3px; font-size: 11.5px; color: var(--text-tertiary);
  border: 1px dashed var(--border-strong); border-radius: var(--radius-sm); padding: 0 6px; white-space: nowrap; }
.mf-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--accent); flex-shrink: 0; margin-top: 7px; }
.mf-dot--off { background: transparent; }
.mf-line { font-size: 12.5px; color: var(--text-secondary); display: -webkit-box; -webkit-line-clamp: 2;
  -webkit-box-orient: vertical; overflow: hidden; overflow-wrap: anywhere; }
.mf-preview { font-size: 12.5px; color: var(--text-tertiary); display: -webkit-box; -webkit-line-clamp: 1;
  -webkit-box-orient: vertical; overflow: hidden; overflow-wrap: anywhere; }
.mf-preview mark, .mf-snip mark { background: var(--warning-subtle); color: var(--text-primary); border-radius: 3px; padding: 0 1px; }
.mf-actions { gap: 6px; flex-wrap: wrap; }
.mf-act.q-btn { min-height: 32px; padding: 0 10px; font-size: 13px; font-weight: 600; border-radius: var(--radius-sm); }
.mf-act.q-btn .q-icon { font-size: 18px; }
.mf-act.q-btn .on-left { margin-right: 6px; }
.mf-day { font-size: 13px; font-weight: 650; color: var(--text-tertiary); padding: 12px 10px 4px; }
.mf-day--needs { color: var(--text-primary); }
.mf-talk + .mf-talk { border-top: 1px solid var(--border); }
.mf-talk > .q-expansion-item__container > .q-item { min-height: 48px; padding: 6px 4px; }
.mf-talk--here { background: var(--accent-subtle); border-radius: var(--radius-md); }
.mf-legend { font-size: 12px; color: var(--text-tertiary); }
.mf-empty { color: var(--text-secondary); text-align: center; }
.mf-empty--page { width: 100%; display: flex; flex-direction: column; align-items: center; gap: 6px;
  padding: 64px 20px; }
.mf-empty--page > .q-icon { font-size: 34px; color: var(--text-tertiary); margin-bottom: 4px; }
.mf-empty__title { font-size: 16px; font-weight: 650; color: var(--text-primary); }

/* the other pages: a quiet line, one row of controls, plain lists */
.mf-note { font-size: 13px; line-height: 1.5; color: var(--text-secondary); max-width: 76ch; }
.mf-h { font-size: 16px; font-weight: 700; color: var(--text-primary); }
.mf-bar { width: 100%; display: flex; flex-wrap: wrap; align-items: center; gap: 8px 10px; }
.mf-bar__end { margin-left: auto; display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.mf-counts { display: flex; flex-wrap: wrap; gap: 4px 14px; font-size: 13px; color: var(--text-tertiary); }
.mf-inset { background: var(--surface-1); border: 1px solid var(--border); border-radius: var(--radius-md); }
.mf-inset .q-item, .mf-fold-list > .q-expansion-item__container > .q-item { min-height: 48px; }
.mf-fold-list > .q-expansion-item__container > .q-item { font-weight: 650; }
.mf-fold-list .nicegui-expansion-content { padding: 0; gap: 0; border-top: 1px solid var(--border); }
.q-uploader { width: 100%; background: var(--surface-1); border: 1px dashed var(--border-strong) !important;
  border-radius: var(--radius-md); box-shadow: none; }
.q-uploader__header { background: transparent !important; }
.q-uploader__header, .q-uploader__header .q-icon, .q-uploader__title, .q-uploader__subtitle { color: var(--text-primary) !important; }
.q-tab-panel.q-pa-none { padding: 0 !important; }
.mf-body textarea { min-height: clamp(200px, 38dvh, 420px) !important; }
.q-uploader__list { min-height: 0; padding: 0; }
.mf-list { width: 100%; display: flex; flex-direction: column; overflow: hidden; }
.mf-list > .bb-row { border: 0; border-radius: 0; background: transparent; padding: 11px 16px; }
.mf-list > .bb-row + .bb-row { border-top: 1px solid var(--border); }
.mf-list > .bb-row:hover { background: var(--surface-3); }
.mf-list > .bb-row--still, .mf-list > .bb-row--still:hover { cursor: default; background: transparent; }
/* the editors: address suggestions under their field, and the autosave line */
.mf-addr { position: relative; }
.mf-addr__list { position: absolute; left: 0; right: 0; top: 100%; z-index: 30; max-height: 280px; overflow-y: auto;
  background: var(--surface-2); border: 1px solid var(--border-strong); border-radius: var(--radius-md); }
.mf-addr__option { display: flex; flex-direction: column; justify-content: center; min-height: 44px;
  padding: 6px 12px; cursor: pointer; overflow-wrap: anywhere; }
.mf-addr__option:hover, .mf-addr__option[aria-selected="true"] { background: var(--surface-3); }
.mf-save { min-width: 0; }
.mf-save__status { font-size: 12.5px; overflow-wrap: anywhere; }
@media (max-width: 700px) { .mf-alllink { display: inline-flex; align-items: center; min-height: 44px; } }
.mf-boxhead { padding: 14px 16px 12px; gap: 4px; }
.mf-bulk { gap: 4px 8px; padding: 6px 16px; min-height: 48px; border-top: 1px solid var(--border);
  border-bottom: 1px solid var(--border); }
.mf-bulk--on { background: var(--accent-subtle); }
.mf-bulk .q-btn { min-height: 34px; }
.mf-preview--full { font-size: 13px; line-height: 1.55; color: var(--text-secondary); white-space: pre-wrap;
  overflow-wrap: anywhere; border-left: 2px solid var(--border-strong); padding-left: 12px; margin-top: 6px; }
.mf-money { font-size: 14px; font-weight: 650; flex-shrink: 0; text-align: right;
  font-variant-numeric: tabular-nums; }
.mf-total { font-size: 24px; font-weight: 700; letter-spacing: -0.01em; font-variant-numeric: tabular-nums; }
.mf-cards { width: 100%; display: grid; gap: 12px; grid-template-columns: repeat(auto-fill, minmax(min(100%, 320px), 1fr)); }
.mf-phone-only { display: none !important; }
.mf-phone-block { display: none; }
.mf-time { font-size: 12px; color: var(--text-tertiary); flex-shrink: 0; font-variant-numeric: tabular-nums; }
.mf-undo { position: fixed; left: 50%; bottom: 18px; transform: translateX(-50%); z-index: 3000;
  background: var(--surface-3); border: 1px solid var(--border-strong); border-radius: var(--radius-md);
  padding: 8px 10px 8px 14px; gap: 10px; width: max-content; max-width: 94vw; flex-wrap: nowrap; }
.mf-frame { width: 100%; height: min(72vh, 900px); border: 1px solid var(--border); border-radius: var(--radius-md);
  background: var(--surface-2); }

/* why a mail is on Today: a word, and a tone only when it is late */
.mf-why { font-size: 12px; font-weight: 600; color: var(--text-link); white-space: nowrap; flex-shrink: 0; }
.mf-why--late { color: var(--danger-text); }
.mf-clear { padding: 10px 6px; color: var(--text-secondary); }
.mf-fold { gap: 2px; padding: 6px 6px 6px 14px; border: 1px dashed var(--border-strong);
  border-radius: var(--radius-md); font-size: 13px; color: var(--text-secondary); flex-wrap: nowrap !important; }
.mf-waiting { border-style: dashed; }
.mf-trouble { padding: 10px 14px; border: 1px solid var(--warning-border); background: var(--warning-subtle);
  color: var(--warning-text); border-radius: var(--radius-md); }
.mf-sender { display: flex; align-items: center; gap: 12px; padding: 12px 14px; flex-wrap: wrap; }
.mf-sender > .col { flex: 1 1 260px; }

/* Folders: the server's folders beside one folder's mails (or the opened mail) */
.mf-folders { display: grid; grid-template-columns: minmax(200px, 260px) minmax(0, 1fr); gap: 0 !important;
  padding: 0; overflow: hidden; align-items: stretch; }
.mf-folders__tree { display: flex; flex-direction: column; padding: 8px; gap: 1px; min-width: 0;
  border-right: 1px solid var(--border); }
.mf-folders__main { display: flex; flex-direction: column; min-width: 0; padding-bottom: 8px; }
.mf-folder, .mf-frow { text-decoration: none !important; color: var(--text-primary) !important; }
.mf-folder { display: flex; align-items: center; gap: 8px; min-height: 36px; padding-right: 10px;
  border-radius: var(--radius-sm); font-size: 13.5px; color: var(--text-secondary) !important; }
a.mf-folder:hover { background: var(--surface-3); }
.mf-folder--on, a.mf-folder--on:hover { background: var(--accent-subtle); color: var(--text-primary) !important; }
.mf-folder--still { color: var(--text-tertiary) !important; }
.mf-folder--unread { color: var(--text-primary) !important; font-weight: 650; }
.mf-folder__name { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mf-folder__unread { font-size: 11.5px; font-weight: 700; padding: 0 7px; border-radius: 999px;
  background: var(--accent-subtle); border: 1px solid var(--accent); color: var(--text-link); }
.mf-folder__total { font-size: 11.5px; font-weight: 400; color: var(--text-tertiary); min-width: 2ch;
  text-align: right; }
.mf-folders__head { gap: 8px 12px; padding: 10px 14px; border-bottom: 1px solid var(--border); }
.mf-folders__title { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mf-folders__head .mf-search { flex: 0 1 320px; min-width: 200px; }
.mf-folders__back.q-btn { display: none; }
.mf-folders__up.q-btn { align-self: flex-start; margin: 8px 8px 0; color: var(--text-secondary); }
.mf-folders__pad { padding: 8px 18px 16px; }
@container page (min-width: 780px) { .mf-folders__tree .mf-folders__next { display: none; } }
.mf-folders__busy { padding: 32px 12px; gap: 10px; }
.mf-folders__count { gap: 4px 10px; padding: 6px 16px; font-size: 13px; color: var(--text-secondary);
  border-bottom: 1px solid var(--border); }
.mf-folders__pager { padding: 10px 14px 4px; border-top: 1px solid var(--border); }
.mf-folders__file { gap: 8px; flex-wrap: nowrap; }
.mf-frow { display: flex; gap: 10px; width: 100%; min-width: 0; padding: 9px 16px; }
.mf-frow + .mf-frow { border-top: 1px solid var(--border); }
.mf-frow:hover { background: var(--surface-3); }
.mf-frow:focus-visible, .mf-folder:focus-visible { outline: 2px solid var(--focus-ring, var(--accent));
  outline-offset: -2px; }
.mf-frow__text { flex: 1 1 auto; min-width: 0; }
.mf-frow__line { display: flex; align-items: center; gap: 10px; }
.mf-frow__who, .mf-frow__subject { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis;
  white-space: nowrap; }
.mf-frow__who { font-size: 13.5px; }
.mf-frow__subject { font-size: 13px; color: var(--text-secondary); }
.mf-frow__date { font-size: 11.5px; color: var(--text-tertiary); white-space: nowrap; }
.mf-frow__clip { color: var(--text-tertiary); }
.mf-frow--unread .mf-frow__who, .mf-frow--unread .mf-frow__subject { font-weight: 700; color: var(--text-primary); }
@container page (max-width: 779px) {
  .mf-folders { grid-template-columns: minmax(0, 1fr); }
  .mf-folders__tree { border-right: 0; }
  .mf-folders.has-folder > .mf-folders__tree, .mf-folders:not(.has-folder) > .mf-folders__main { display: none; }
  .mf-folders__back.q-btn { display: inline-flex; }
  .mf-folder { min-height: 44px; }
  .mf-folders__head .mf-search { flex: 1 1 100%; }
  .mf-folders__pad { padding: 6px 12px 14px; }
}

/* the list and the open mail fill the window: each scrolls by itself, the page does not */
.bb-mail-workspace { display: grid; grid-template-columns: minmax(300px, 400px) minmax(0, 1fr);
  height: max(420px, calc(100dvh - 140px)); overflow: hidden; }
.mf-listcol { display: flex; flex-direction: column; min-width: 0; min-height: 0;
  border-right: 1px solid var(--border); }
.bb-mail-list { flex: 1 1 auto; min-height: 0; overflow-y: auto; gap: 1px !important; padding: 0 8px 12px;
  flex-wrap: nowrap; }
/* rows must scroll, never flex-compress into unreadable slivers */
.bb-mail-list > * { flex: 0 0 auto; }
.mf-listhead, .mf-selbar { flex: 0 0 auto; gap: 4px; min-height: 48px; padding: 4px 10px 4px 14px; flex-wrap: nowrap;
  border-bottom: 1px solid var(--border); font-size: 13px; }
.mf-listhead .q-checkbox__label { color: var(--text-secondary); }
.mf-listmore { color: var(--text-secondary); }
.mf-spampick.q-btn { color: var(--danger-text); }
.mf-selbar { background: var(--accent-subtle); }
.mf-selbar__n { font-weight: 650; margin-right: 6px; white-space: nowrap; }
.mf-selbar .mf-act.q-btn { color: var(--text-link); }
.mf-selbar .mf-act.q-btn[data-act=delete] { color: var(--danger-text); }

/* rows: the mail speaks, the actions stay quiet. With a mouse they appear on the row under
   the pointer (or holding the focus); a phone shows the first one and More. */
.bb-mail-list > .bb-row { position: relative; padding: 9px 10px; border-color: transparent;
  background: transparent; content-visibility: auto; contain-intrinsic-size: auto 88px; }
.bb-mail-list > .bb-row:hover { background: var(--surface-3); }
.bb-mail-list > .bb-row.bb-row--selected { background: var(--accent-subtle); border-color: var(--accent); }
.bb-row .mf-line { -webkit-line-clamp: 1; }
.bb-row .mf-act.q-btn { color: var(--text-secondary); padding: 0 8px; }
.bb-row .mf-act.q-btn:hover { background: var(--surface-sunken); color: var(--text-primary); }
.bb-row .mf-act.q-btn[data-act=delete]:hover, .bb-row .mf-act.q-btn[data-act=spam]:hover { color: var(--danger-text); }
.bb-row .mf-actions { gap: 0; flex-wrap: nowrap; margin-left: -8px; }
@media (hover: hover) and (pointer: fine) and (min-width: 761px) {
  .bb-mail-list > .bb-row .mf-actions:not(.mf-actions--stay) { position: absolute; right: 6px; bottom: 5px;
    margin: 0; padding: 2px; border-radius: var(--radius-sm); background: var(--surface-3);
    border: 1px solid var(--border-strong); opacity: 0; pointer-events: none; }
  .bb-mail-list > .bb-row .mf-actions:not(.mf-actions--stay) .mf-act.q-btn { min-height: 28px; font-size: 12.5px; }
  .bb-mail-list > .bb-row:hover .mf-actions, .bb-mail-list > .bb-row:focus-within .mf-actions {
    opacity: 1; pointer-events: auto; }
}

/* the open mail */
/* positioned: the hidden file picker inside stays in this scroller, else the whole page scrolls and the
   top of the pane goes under the header */
.bb-mail-pane { position: relative; min-width: 0; container: pane / inline-size; overflow-y: auto; padding: 18px 24px 32px; gap: 12px;
  flex-wrap: nowrap; }
.bb-mail-pane > * { flex: 0 0 auto; }
.bb-mail-pane--page { overflow: visible; padding: 0 0 32px; }
.bb-reader-head { flex-wrap: nowrap; }
.mf-step .q-btn, .bb-reader-head > .q-btn { color: var(--text-secondary); }
.mf-who { gap: 2px 8px !important; font-size: 13px; color: var(--text-tertiary); overflow-wrap: anywhere; }
.mf-who__time { font-size: 13px; color: var(--text-tertiary); }
.mf-reader-actions { position: sticky; top: -18px; z-index: 4; gap: 8px; padding: 10px 0;
  background: var(--surface-2); }
.bb-mail-pane--page .mf-reader-actions { top: 56px; background: var(--surface-0); }
.mf-reader-actions .mf-act.q-btn { min-height: 38px; padding: 0 14px; font-size: 13.5px; border-radius: var(--radius-md); }
/* AI draft stands beside Reply where there is room, else it leads the More menu (which the
   browser draws outside the pane, so the window's width decides, not the pane's) */
.mf-tight.q-item { display: none; }
@media (max-width: 1149px) { .mf-roomy.q-btn { display: none; } .mf-tight.q-item { display: flex; } }
.mf-quiet { gap: 6px 10px; margin-top: -6px; }
.mf-quiet > *, .mf-needsbar, .mf-tagsrow { display: contents; }
.mf-pickchip.q-btn { min-height: 30px; padding: 0 6px 0 12px; border: 1px solid var(--border); border-radius: 999px;
  font-size: 12.5px; }
.mf-chip--edit { padding: 2px 4px 2px 11px; font-size: 12.5px; min-height: 30px; }
.mf-chip__x.q-btn { min-width: 22px; min-height: 22px; color: inherit; }
.mf-addtag.q-btn { min-height: 30px; padding: 0 10px 0 6px; font-size: 12.5px; color: var(--text-secondary); }
.mf-text { gap: 10px; font-size: 14.5px; line-height: 1.6; padding: 4px 0; }
.mf-text__mode { margin-bottom: -4px; }

/* outline buttons write in the text tones, readable on light and dark alike */
.mf-act.q-btn--outline { color: var(--text-link); }
.mf-act.q-btn--outline:before { border-color: var(--border-strong); }
.mf-act.q-btn--outline:is([data-act=delete], [data-act=spam], [data-act=leave]) { color: var(--danger-text); }
.mf-act.q-btn--outline:is([data-act=notspam], [data-act=restore], [data-act=file]) { color: var(--success-text); }
.mf-key { display: inline-block; min-width: 24px; padding: 1px 6px; text-align: center; font-family: var(--font-mono);
  font-size: 12px; color: var(--text-secondary); border: 1px solid var(--border-strong); border-radius: var(--radius-sm); }
.q-btn:focus-visible, .bb-row:focus-visible, .mf-tab:focus-visible, a:focus-visible, .q-item:focus-visible {
  outline: 2px solid var(--focus-ring, var(--accent)); outline-offset: 2px; }

@media (max-width: 1099px) {
  .mf-tab.q-btn, .mf-act.q-btn, .mf-reader-actions .mf-act.q-btn, .mf-active .mf-tab.q-btn,
  .mf-panel__chips .mf-tab.q-btn, .mf-pickchip.q-btn, .mf-addtag.q-btn { min-height: 44px; }
  .mf-chip--edit { min-height: 44px; padding-left: 14px; }
  .mf-chip__x.q-btn { min-width: 44px; min-height: 42px; margin: 0 -4px 0 -6px; }
  .bb-sync { min-width: 44px; justify-content: center; }
  .q-drawer select { min-height: 44px; }
  .mf-menu .q-item:not(.mf-chip) { min-height: 48px; }
  .mf-menu__tags .q-item.mf-chip { min-height: 44px; padding: 0 14px; }
  .mf-search .q-field__control { min-height: 44px; }
  .mf-key { display: none; }
  /* a tap on the sender opens the mail, like the rest of the row (the reader copies it) */
  .bb-mail-list .bb-copy-addr { pointer-events: none; }
}
/* the window is too narrow for everything on one line: search first, then the views */
@container page (max-width: 899px) {
  .mf-topbar .mf-search { order: -2; flex: 1 1 calc(100% - 160px); }
  .mf-topbar .mf-compose { order: -1; }
  .mf-topbar__views { flex: 1 1 100%; }
  .mf-viewbar { width: 100%; }
  .mf-tabs { flex: 1 1 auto; }
}
@media (max-width: 760px) {
  .mf-wide-only { display: none !important; }
  .mf-phone-block { display: flex; }
  .mf-frame { height: 70vh; }
  .mf-topbar { gap: 6px 8px; }
  .mf-topbar .mf-search { flex: 1 1 calc(100% - 60px); min-width: 0; }
  .mf-compose { width: 48px; min-height: 44px; padding: 0; }
  .mf-compose .q-btn__content { font-size: 0; }
  .mf-compose .q-icon { margin: 0; font-size: 22px; }
  .mf-tab.q-btn { padding: 0 10px; }
  .mf-tab .mf-count { margin-left: 5px; }
  .mf-tabs .mf-tab.q-btn { padding: 0 9px; }
  .mf-tabs { flex-wrap: wrap; overflow: visible; }  /* Drafts and Sent on a second line, never out of sight */
  .mf-tabs__break { display: block; flex: 0 0 100%; }
  .mf-viewbar { align-items: flex-start; }
  .mf-filter.q-btn { width: 44px; padding: 0; margin-left: 2px; }
  .mf-filter .q-btn__content { font-size: 0; }
  .mf-filter .q-icon { margin: 0; font-size: 21px; }
  .mf-listhead, .mf-selbar { padding: 0 4px 0 12px; }
  .bb-mail-list { padding: 0 4px 8px; }
  .bb-mail-list > .bb-row { padding: 10px 8px; }
  /* one action and More, at the end of the row, beside the words and never over them */
  .bb-row .mf-actions:not(.mf-actions--stay) { position: absolute; right: 4px; bottom: 4px; margin: 0; }
  .bb-row .mf-actions:not(.mf-actions--stay) .mf-act:not(.mf-lead):not(.mf-more) { display: none; }
  .bb-row .mf-act.q-btn { min-height: 44px; padding: 0 10px; font-size: 13.5px; }
  .bb-row .mf-lead.q-btn { color: var(--text-link); }
  .bb-row .mf-more.q-btn { min-width: 44px; padding: 0; }
  .bb-row:has(.mf-lead) :is(.bb-subject, .mf-line, .mf-preview, .mf-rowchips) { padding-right: 104px; }
  .bb-row:has(.mf-lead) { min-height: 76px; }
  .mf-fold .mf-act.q-btn { min-height: 44px; padding: 0 8px; }
  .mf-undo { bottom: calc(76px + env(safe-area-inset-bottom)); }
}
/* a setting changed in a dialog: the dialog is drawn outside the settings page */
.q-dialog .ui-setting { padding-inline: 0; }
.q-dialog .set-result { color: var(--text-secondary); font-size: 13px; }
.q-dialog .set-result:empty { display: none; }
.q-dialog .set-result[data-state="error"] { color: var(--danger-text); font-weight: 600; }
.q-dialog .set-result[data-state="saved"] { color: var(--success-text); }
/* The save bar of an editor: at the top of what scrolls, under the header (and under the mail's
   actions where those are at the top). */
.mf-editorbar.ui-savebar { top: calc(56px + var(--space-2) + env(safe-area-inset-top)); margin: 0;
  width: 100%; box-sizing: border-box; }
.mf-editorbar.ui-savebar.hidden { display: none; }
.bb-mail-pane .mf-editorbar.ui-savebar { top: 44px; }
.bb-mail-pane--page .mf-editorbar.ui-savebar { top: calc(56px + 58px + var(--space-2)); }
/* one thing at a time: an open mail gets the screen, its actions the bottom edge */
@container page (max-width: 779px) {
  .bb-mail-workspace { display: block; height: auto; overflow: visible; }
  .mf-listcol { border-right: 0; }
  .bb-mail-list { overflow: visible; }
  .bb-mail-workspace.has-selection .mf-listcol { display: none; }
  .bb-mail-workspace:not(.has-selection) .bb-mail-pane { display: none; }
  .bb-back-row { display: flex; }
  .bb-main-column:has(.bb-mail-workspace.has-selection) .mf-listchrome { display: none; }
  .bb-mail-workspace.has-selection { border: 0; background: transparent; }
  .bb-mail-pane { overflow: visible; padding: 0; position: relative; gap: 10px;
    min-height: calc(100dvh - 80px); }
  .has-selection .mf-step { position: absolute; top: 0; right: 0; }
  .bb-mail-pane .mf-editorbar.ui-savebar, .bb-mail-pane--page .mf-editorbar.ui-savebar {
    top: calc(56px + var(--space-2) + env(safe-area-inset-top)); }
  /* the mail comes first; its label and tags follow it */
  .bb-mail-pane .mf-quiet { order: 50; margin-top: 0; }
  .bb-mail-pane .mf-reader-actions { order: 99; position: sticky; top: auto; bottom: 0; z-index: 6; flex-wrap: nowrap;
    gap: 0 !important; margin: auto -12px -12px; width: calc(100% + 24px); padding: 4px 8px calc(4px + env(safe-area-inset-bottom));
    background: var(--surface-1); border-top: 1px solid var(--border-strong); }
  .mf-reader-actions .mf-act.q-btn { flex: 1 1 0; min-width: 0; min-height: 54px !important; padding: 2px 4px;
    font-size: 12px; background: transparent !important; color: var(--text-secondary) !important; }
  .mf-reader-actions .mf-act.q-btn:before { border: 0 !important; }
  .mf-reader-actions .mf-act.q-btn .q-btn__content { flex-direction: column; gap: 3px; flex-wrap: nowrap; }
  .mf-reader-actions .mf-act.q-btn .q-icon { margin: 0; font-size: 22px; }
  .mf-reader-actions .mf-act.q-btn[data-act=done] { color: var(--text-link) !important; }
  .mf-reader-actions .mf-act.q-btn:is([data-act=notspam], [data-act=restore]) { color: var(--success-text) !important; }
}

/* Files on a draft, and the preview panel beside the page. */
.mf-files__chips { display: flex; flex-wrap: wrap; gap: 6px; width: 100%; }
.mf-file { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 8px; max-width: 100%;
  min-width: 0; padding: 2px 8px; border: 1px solid var(--border); border-radius: 8px;
  background: var(--surface-2); }
.mf-file--held { border-color: var(--warning-text); padding: 8px 10px 0; row-gap: 0; }
.mf-editor .mf-files { margin-top: 14px; }
.mf-file__actions { display: flex; align-items: center; margin-left: auto; }
.mf-file__name { cursor: pointer; max-width: min(240px, 60vw); overflow: hidden;
  white-space: nowrap; text-overflow: ellipsis; font-weight: 600; font-size: 13px; }
.mf-file__name:hover { text-decoration: underline; }
.mf-file__meta { font-size: 12px; color: var(--text-tertiary); }
.mf-file__warn { color: var(--warning-text); font-weight: 700; }
/* kept in the page (the "Add files" button opens its picker), never seen */
.mf-files__uploader { position: absolute; width: 1px; height: 1px; overflow: hidden;
  visibility: hidden; pointer-events: none; }
.mf-dropping { outline: 2px dashed var(--accent); outline-offset: -4px; }
.mf-panel { position: fixed; inset: 0; z-index: 2100; display: flex; flex-direction: column;
  background: var(--surface-0); }
.mf-panel__head { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 8px 12px;
  border-bottom: 1px solid var(--border); }
.mf-panel__title { flex: 1 1 160px; min-width: 0; }
.mf-panel__name { font-weight: 700; overflow-wrap: anywhere; }
.mf-panel__frame { flex: 1 1 auto; width: 100%; border: 0; }
.mf-panel__none { padding: 32px 16px; text-align: center; width: 100%; }
@media (min-width: 1100px) {
  .mf-panel { inset: var(--mf-header-h, 56px) 0 0 auto; width: 45%; z-index: 1999;
    border-left: 1px solid var(--border); }
  body:has(.mf-panel) .q-page-container { padding-right: 45% !important; }
}
"""

def apply() -> None:
    """Load the theme folder and MailForge's styles into the current page.

    Quasar's dark mode and brand colours are NOT set here: the theme's Quasar
    adapter keeps both in step with whichever theme the user picked."""
    ui.add_head_html(_theme_head())
    ui.add_head_html(pwa.head_tags())


def theme_picker() -> None:
    """A theme <select> the runtime fills and keeps in sync (UITheme.mountPicker).

    The element is created by Vue after the runtime's own DOMContentLoaded
    scan has run, so it is mounted explicitly once it exists."""
    with ui.element("label").classes("bb-theme-picker"):
        ui.label("Theme")
        ui.element("select").props('data-ui-theme-picker aria-label="Theme"')
    ui.timer(
        0.05,
        lambda: ui.run_javascript(
            "window.UITheme && document.querySelectorAll('select[data-ui-theme-picker]')"
            ".forEach(function (s) { if (!s.options.length) window.UITheme.mountPicker(s); });"
        ),
        once=True,
    )


# Status tones, named the way pages pass them ("warning", "error", ...), resolved
# to the contract token for each use. Text uses the *-text tier (readable on
# every theme's surfaces, light ones included); a border or edge uses *-border.
_TONE_TEXT = {
    "warning": "--warning-text", "error": "--danger-text", "danger": "--danger-text",
    "success": "--success-text", "info": "--info-text",
    "accent": "--text-link", "accent-hover": "--text-link",
    "text-muted": "--text-tertiary", "muted": "--text-tertiary",
}
_TONE_BORDER = {
    "warning": "--warning-border", "error": "--danger-border", "danger": "--danger-border",
    "success": "--success-border", "info": "--info-border",
    "accent": "--accent", "accent-hover": "--accent",
}


#: The widest a page's column gets, the same on every page so that nothing jumps sideways.
PAGE_WIDTH = 1500


def tone_text(tone: str) -> str:
    """CSS colour for text (or an icon) in a status tone."""
    return f"var({_TONE_TEXT.get(tone, '--text-secondary')})"


def tone_border(tone: str) -> str:
    """CSS colour for a border or edge in a status tone."""
    return f"var({_TONE_BORDER.get(tone, '--border-strong')})"


def badge(text: str, kind: str = "") -> ui.html:
    """A small pill badge. kind in {'', 'accent', 'success', 'error', 'warning'}."""
    cls = f"bb-badge bb-badge--{kind}" if kind else "bb-badge"
    from html import escape

    return ui.html(f'<span class="{cls}">{escape(str(text))}</span>')


def note(text: str) -> ui.label:
    """The quiet line under a page's or a card's title that says what it is for."""
    return ui.label(text).classes("mf-note")


def empty(icon: str, title: str, text: str = "") -> ui.element:
    """What a page shows when it has nothing: one icon, one line, one sentence."""
    box = ui.element("div").classes("mf-empty mf-empty--page")
    with box:
        ui.icon(icon)
        ui.label(title).classes("mf-empty__title")
        if text:
            ui.label(text).classes("mf-note")
    return box


def state_badge(state: str) -> ui.html:
    """Color-coded draft-state pill."""
    kinds = {
        "PENDING": "accent",
        "APPROVED": "success",
        "SENT": "success",
        "REJECTED": "error",
        "BLOCKED": "error",
        "DEFERRED_NO_LLM": "warning",
        "DRAFT": "",
    }
    label = "Deferred" if state == "DEFERRED_NO_LLM" else (state or "?").capitalize()
    return badge(label, kinds.get(state or "", ""))


def risk_badge(risk: Any) -> ui.html | None:
    """Injection-risk pill: green <0.5, amber <0.85, red above. None hides it."""
    if risk is None or risk == "":
        return None
    try:
        v = float(risk)
    except (TypeError, ValueError):
        return None
    kind = "success" if v < 0.5 else ("warning" if v < 0.85 else "error")
    return badge(f"risk {v:.2f}", kind)


def quarantine_badge() -> ui.html:
    return badge("Quarantined", "error")


def screening_badge(status: Any) -> ui.html | None:
    value = str(status or "").upper()
    labels = {
        "CONTENT": ("Content", "success"),
        "POTENTIAL_SPAM": ("Potential spam", "warning"),
        "POTENTIAL_ISSUE": ("Potential issue", "error"),
        "SPAM": ("Spam", "error"),
        "FILED": ("Filed", "accent"),
    }
    item = labels.get(value)
    return badge(*item) if item else None


# --- Click-to-copy email addresses --------------------------------------------
# The address travels in a data attribute (NiceGUI serialises props as JSON), never
# inside the JS, so untrusted mail text cannot reach script. The handler is one
# constant string; it stops the click reaching the row underneath.
COPY_ADDRESS_JS = """(e) => {
  e.stopPropagation();
  const a = e.currentTarget.getAttribute('data-copy-addr') || '';
  const done = (ok) => { try { Quasar.Notify.create({message: ok ? 'Copied' : 'Copy failed',
    type: ok ? 'positive' : 'negative', timeout: 1400, position: 'bottom'}); } catch (_) {} };
  const legacy = () => { const t = document.createElement('textarea'); t.value = a;
    t.setAttribute('readonly', ''); t.style.cssText = 'position:fixed;opacity:0';
    document.body.appendChild(t); t.select(); let ok = false;
    try { ok = document.execCommand('copy'); } catch (_) {} t.remove(); return ok; };
  if (navigator.clipboard && window.isSecureContext !== false) {
    navigator.clipboard.writeText(a).then(() => done(true), () => done(legacy()));
  } else { done(legacy()); }
}"""


def bare_address(value: Any) -> str:
    """The plain ``user@host`` in ``value`` (``Name <a@b>`` or ``a@b``), else ''."""
    from email.utils import parseaddr

    addr = parseaddr(str(value or ""))[1].strip()
    return addr if addr.count("@") == 1 and " " not in addr else ""


def copyable_address(
    value: Any, text: str | None = None, *, style: str = "", classes: str = ""
) -> ui.label:
    """A label that copies the bare address to the clipboard when clicked."""
    addr = bare_address(value)
    shown = text if text is not None else (addr or str(value or ""))
    label = ui.label(shown)
    if classes:
        label.classes(classes)
    if style:
        label.style(style)
    if addr:
        label.classes("bb-copy-addr")
        label._props["data-copy-addr"] = addr
        label._props["title"] = "Click to copy"
        label._props["role"] = "button"
        label._props["tabindex"] = "0"
        label.on("click", js_handler=COPY_ADDRESS_JS)
        label.on("keydown.enter", js_handler=COPY_ADDRESS_JS)
    return label


def copyable_addresses(raw: Any, *, style: str = "", prefix: str = "") -> ui.row:
    """Every address in a comma-separated header, each one click-to-copy."""
    from email.utils import getaddresses

    row = ui.row().classes("items-center").style("gap: 4px; min-width: 0")
    with row:
        if prefix:
            ui.label(prefix).style(style)
        pairs = getaddresses([str(raw or "")])
        shown = False
        for i, (_name, addr) in enumerate(pairs):
            if not addr:
                continue
            shown = True
            copyable_address(addr, addr + ("," if i < len(pairs) - 1 else ""), style=style)
        if not shown and raw:
            ui.label(str(raw)).style(style)
    return row


def clean_subject(subject: Any) -> str:
    """Display-safe subject: unfold header line breaks, collapse whitespace."""
    s = " ".join(str(subject or "").split())
    return s or "(no subject)"


def subject_label(subject: Any, *, full: bool = False, style: str = "") -> ui.label:
    """Render an email subject that is never silently truncated.

    Lists get a 2-line clamp with the full subject in a tooltip; readers
    (``full=True``) wrap without limit. Always use this instead of a raw
    ``ui.label`` + nowrap/ellipsis for subjects (STYLE-GUIDE.md §Subjects).
    """
    text = clean_subject(subject)
    label = ui.label(text).classes("bb-subject--full" if full else "bb-subject")
    if style:
        label.style(style)
    if not full:
        with label:
            ui.tooltip(text)
    return label


def _status_chip(name: str) -> ui.element:
    """A small status in the header. A tap or Enter opens it and says the whole story, so
    a phone (no hover, no room for words) can read it too."""
    chip = ui.element("div").classes("bb-sync").props('role=button tabindex=0 aria-haspopup="true"')
    chip._props["aria-label"] = name
    return chip


def _status_words(text: str) -> ui.label:
    with ui.menu().classes("mf-panel").props('max-width="min(400px, 92vw)"') as menu:
        with ui.column().classes("mf-panel__body").style("gap: 10px"):
            label = ui.label(text).style("white-space: pre-line; font-size: 13px")
            ui.label(APPROVAL_NOTE).classes("mf-legend")
    menu.parent_slot.parent.on("keydown.enter", menu.toggle)
    return label


def _health_dot(bridge: object | None, store: object | None = None) -> None:
    """Live AI/retrieval status for the app header: a dot, always with words (a phone keeps
    them behind a tap, unless something is wrong)."""
    with _status_chip("AI status").classes("bb-ai") as chip:
        dot = ui.element("div").classes("bb-dot")
        words = ui.label("Checking the AI…").classes("bb-sync-text")
        # Said in full, on every screen size, only while the chosen model is not answering.
        note = ui.label("AI unavailable, using rules").classes("bb-sync-text").props("id=ai-unavailable")
        note.set_visibility(False)
        tip = _status_words("Checking the AI…")
    retrieval = "references: vector search ready" if getattr(store, "vec_enabled", False) else (
        "references: text-only until sqlite-vec is installed"
    )
    if bridge is None:
        words.set_text("No AI")
        tip.set_text(f"AI drafting unavailable; {retrieval}")
        return

    async def _probe() -> None:
        import asyncio

        from ..ai import health

        disabled = bool(getattr(bridge, "ai_disabled", False))
        remote_url = str(getattr(bridge, "ai_url", "") or "")
        try:
            if remote_url:  # hosted or platform: only a TCP connect, never a model call
                up = await asyncio.to_thread(health.tcp_reachable, remote_url)
            else:
                up = await asyncio.to_thread(lambda: bool(bridge.is_up()))  # type: ignore[attr-defined]
        except Exception as e:
            log.debug("health probe failed: %s", e)
            up = False
        failing = (not disabled) and (not up or health.unavailable())
        try:
            if disabled:
                dot.classes(add="bb-dot--idle")
                words.set_text("No AI")
                tip.set_text(f"No AI is chosen: rules sort your mail; {retrieval}")
                return
            dot.classes(add="bb-dot--up" if not failing else "bb-dot--warn")
            model = getattr(bridge, "active_model", None) or getattr(bridge, "model_id", "configured model")
            tip.set_text(
                f"AI online ({model}); {retrieval}"
                if not failing else f"AI unavailable, using rules. Mail still works; {retrieval}"
            )
            words.set_text("AI ready")
            words.set_visibility(not failing)
            note.set_visibility(failing)
            if failing:
                chip.classes(add="bb-sync--warn")
        except Exception:
            pass  # page torn down while the probe was in flight

    # A plain background task (not ui.timer): a timer parented to this slot
    # raises "parent slot has been deleted" if the user navigates away before
    # it fires — the task only touches elements inside the guarded block.
    background_tasks.create(_probe(), name="lmstudio-health-probe")


def _sync_widget(store: object | None = None) -> None:
    """Mail-sync status chip + Refresh button for the app header.

    Reads the listeners' live status from :mod:`mail.sync_state` every 2 s
    (no DB hit), so the user can always see *when* mail was last pulled and
    whether a mailbox is in trouble. Refresh pokes every listener to
    reconcile now, spins until they report back (or 25 s), then reloads the
    page if anything new arrived.
    """
    import asyncio

    from ..mail.problems import explain
    from ..mail.sync_state import human_age, registry

    def _describe() -> tuple[str, str, str]:
        """(dot class, chip text, tooltip)."""
        s = registry.summary()
        accounts = s["accounts"]
        if s["state"] == "none":
            return "bb-dot--down", "No mailboxes", "No IMAP account listener is running."
        lines = []
        for a in accounts:
            if a.last_error:
                p = explain(a.last_error)
                lines.append(f"{a.account}: {p.what}. {p.next} ({a.last_error})")
            elif a.state in {"starting", "connecting"}:
                lines.append(f"{a.account}: connecting…")
            else:
                new = f", {a.new_total} new this session" if a.new_total else ""
                lines.append(
                    f"{a.account}: {'checking' if a.state == 'checking' else 'live'}, "
                    f"checked {human_age(a.age())}{new}"
                )
        for a in accounts:
            if getattr(a, "seen_sync_error", None):
                lines.append(
                    f"{a.account}: read/unread changes not yet saved at the mail server "
                    f"({a.seen_sync_error}); retrying"
                )
        tip = "\n".join(lines) + "\n\nMail is pulled continuously (IMAP IDLE + a check every 30 s). " \
            "Refresh forces a check now."
        if s["checking"]:
            return "bb-dot--busy", "Checking mail…", tip
        if s["state"] == "error":
            first = s["errors"][0]
            return "bb-dot--down", f"No mail: {explain(first.last_error).what}", tip
        if s["state"] == "degraded":
            names = ", ".join(e.account for e in s["errors"])
            return "bb-dot--warn", f"Sync problem: {names}", tip
        if s["state"] == "starting":
            return "bb-dot", "Connecting to mail…", tip
        stuck = [a.account for a in accounts if getattr(a, "seen_sync_error", None)]
        if stuck:
            return "bb-dot--warn", f"Read state not synced: {', '.join(stuck)}", tip
        return "bb-dot--up", f"Mail checked {human_age(s['age'])}", tip

    kind, text, tip = _describe()
    # Mail that lands while this page is open is announced on the chip (the
    # list itself is a static render); clicking the chip then reloads.
    state = {"baseline": sum(a.new_total for a in registry.snapshot()), "has_new": 0}
    with ui.element("div").classes("bb-status"):
        chip = _status_chip("Mail status")
        with chip:
            dot = ui.element("div").classes(f"bb-dot {kind}")
            label = ui.label(text).classes("bb-sync-text")
            tooltip = _status_words(tip)
        btn = ui.button(icon="refresh").props(
            'flat round dense color=none aria-label="Check for new mail now"').classes("bb-sync-btn")
        btn.tooltip("Check for new mail now")

    def _chip_click() -> None:
        if state["has_new"]:
            ui.navigate.reload()

    chip.on("click", _chip_click)

    _dot_kinds = ("bb-dot--up", "bb-dot--down", "bb-dot--warn", "bb-dot--busy")

    def _paint() -> None:
        kind, text, tip = _describe()
        stuck_now = any(getattr(a, "seen_sync_error", None) for a in registry.snapshot())
        if stuck_now and not state.get("sync_warned"):
            state["sync_warned"] = True  # once per page, until it recovers
            ui.notify(
                "Read/unread changes couldn't be saved at the mail server yet; "
                "MailForge keeps them and retries.",
                type="warning", timeout=8000,
            )
        elif not stuck_now:
            state["sync_warned"] = False
        gained = sum(a.new_total for a in registry.snapshot()) - state["baseline"]
        state["has_new"] = max(0, gained)
        if state["has_new"] and kind == "bb-dot--up":
            n = state["has_new"]
            text = f"{n} new mail{'s' if n != 1 else ''}: show"
        dot.classes(remove=" ".join(_dot_kinds), add=kind)
        label.set_text(text)
        tooltip.set_text(tip)
        chip.classes(
            remove="bb-sync--error bb-sync--warn bb-sync--new",
            add=(
                "bb-sync--error" if kind == "bb-dot--down" and registry.summary()["state"] != "none"
                else "bb-sync--warn" if kind == "bb-dot--warn"
                else "bb-sync--new" if state["has_new"] else ""
            ),
        )

    async def _refresh() -> None:
        from ..mail.sent_sync import look_now

        before = registry.seqs()
        if not before:
            ui.notify("No mailbox listener is running — nothing to refresh.", type="warning")
            return
        new_before = sum(a.new_total for a in registry.snapshot())
        btn.props("loading")
        _paint()
        try:
            registry.request_refresh()
            look_now.set()
            done = await asyncio.to_thread(registry.wait_for_check, before, 25.0)
        finally:
            try:
                btn.props(remove="loading")
                _paint()
            except Exception:
                pass  # page torn down mid-refresh
        if getattr(btn, "is_deleted", False):
            return  # the user navigated away during the wait; no client to notify
        new_now = sum(a.new_total for a in registry.snapshot())
        gained = max(0, new_now - new_before)
        s = registry.summary()
        if not done:
            ui.notify(
                "Mail check is taking longer than expected — still running in the background.",
                type="warning", timeout=6000,
            )
        elif s["errors"]:
            names = ", ".join(f"{e.account} ({explain(e.last_error).what})" for e in s["errors"])
            ui.notify(f"Checked, but a mailbox has a problem: {names}", type="negative", timeout=9000)
        if gained:
            ui.notify(f"{gained} new message{'s' if gained != 1 else ''}.", type="positive")
            ui.navigate.reload()
        elif done and not s["errors"]:
            ui.notify("Mailboxes checked — no new mail.", type="info", timeout=2500)

    btn.on_click(_refresh)
    ui.timer(2.0, _paint)


def _outbox_widget(store: object | None = None) -> None:
    """Header chip: how many outgoing messages need a human, right now.

    A message staged for approval that nobody notices is the failure mode this
    exists to prevent, so the count sits beside the mail-sync chip on every
    page and is only drawn when it is non-zero. "Unresolved" covers a
    transmission whose result was never recorded — that must look like a
    problem, not like silence.
    """
    if store is None:
        return
    counts_fn = getattr(store, "outbox_counts", None)
    if not callable(counts_fn):
        return
    try:
        counts = counts_fn()
    except Exception as e:  # noqa: BLE001
        log.debug("outbox counts unavailable: %s", e)
        return
    staged = int(counts.get("staged", 0) or 0)
    unresolved = int(counts.get("unknown", 0) or 0) + int(counts.get("in_flight", 0) or 0)
    if not staged and not unresolved:
        return
    kind = "bb-dot--down" if unresolved else "bb-dot--warn"
    parts = []
    if staged:
        parts.append(f"{staged} awaiting approval")
    if unresolved:
        parts.append(f"{unresolved} unresolved")
    chip = ui.element("div").classes(
        "bb-sync " + ("bb-sync--error" if unresolved else "bb-sync--warn")
    ).style("cursor: pointer; padding-right: 9px")
    with chip:
        ui.element("div").classes(f"bb-dot {kind}")
        ui.label("Outgoing: " + ", ".join(parts)).classes("bb-sync-text")
        ui.tooltip(
            "Messages staged for your approval, and any send whose result was "
            "never recorded. Click to open Sent."
        ).style("white-space: pre-line; max-width: 380px")
    chip.on("click", lambda: ui.navigate.to("/sent"))


def _sign_out() -> None:
    from .app import sign_out_current_browser

    sign_out_current_browser()


#: On every page: in the header, or (no room on a phone) in the menu and behind the status.
APPROVAL_NOTE = "Human approval: nothing sends without you"


def _nav_menu(active: str, store: object | None) -> None:
    """The menu in the owner's order, with drag and the no-drag "Arrange" mode."""
    from . import nav_order as NO

    by_key = {e[0]: e for e in NAV}
    active = ACTIVE_ALIASES.get(active, active)
    state = {"arranging": False, "drag": None}

    @ui.refreshable
    def _menu() -> None:
        keys = NO.load_order(store, NAV)

        def _apply(new: list[str]) -> None:
            NO.save_order(store, new)
            _menu.refresh()

        if state["arranging"]:
            for i, key in enumerate(keys):
                _k, label, icon, _route = by_key[key]
                with ui.row().classes("w-full items-center no-wrap bb-nav-arrange").style(
                    "gap: 2px"
                ):
                    ui.icon(icon).style("color: var(--text-secondary)")
                    ui.label(label).classes("col").style("font-weight: 600")
                    up = ui.button(
                        icon="arrow_upward", on_click=lambda k=key: _apply(NO.move(keys, k, -1))
                    ).props(f'flat round dense aria-label="Move {label} up"')
                    down = ui.button(
                        icon="arrow_downward", on_click=lambda k=key: _apply(NO.move(keys, k, 1))
                    ).props(f'flat round dense aria-label="Move {label} down"')
                    if i == 0:
                        up.props("disable")
                    if i == len(keys) - 1:
                        down.props("disable")
            with ui.row().classes("w-full no-wrap").style("gap: 6px; margin-top: 4px"):
                ui.button(
                    "Reset order", icon="restart_alt",
                    on_click=lambda: (NO.reset_order(store), _menu.refresh()),
                ).props("flat no-caps dense")
                ui.button(
                    "Done", icon="check",
                    on_click=lambda: (state.update(arranging=False), _menu.refresh()),
                ).props("unelevated no-caps dense color=primary")
            return

        def _drop(target: str) -> None:
            dragged = state["drag"]
            state["drag"] = None
            if dragged:
                _apply(NO.move_to(keys, dragged, target))

        for key in keys:
            _k, label, icon, route = by_key[key]
            btn = (
                ui.button(label, icon=icon, on_click=lambda r=route: ui.navigate.to(r))
                .props("flat no-caps dense color=none draggable=true")
                .classes("bb-nav-btn")
            )
            if key == active:
                btn.classes(add="bb-nav-btn--active")
            btn.on("dragstart", lambda k=key: state.update(drag=k))
            btn.on("dragover.prevent", js_handler="(e) => e.currentTarget.classList.add('bb-nav-drop')")
            btn.on("dragleave", js_handler="(e) => e.currentTarget.classList.remove('bb-nav-drop')")
            btn.on("drop.prevent", lambda k=key: _drop(k))
        ui.button(
            "Arrange menu", icon="swap_vert",
            on_click=lambda: (state.update(arranging=True), _menu.refresh()),
        ).props('flat no-caps dense color=none aria-label="Arrange the menu: reorder items"').classes(
            "bb-nav-btn bb-nav-arrange-btn"
        )

    _menu()


_REMEMBER_JS = """<script>
(function(){
  function keep(){ if(!location.pathname.startsWith('/settings'))
    sessionStorage.setItem('mf-settings-from', location.pathname + location.search); }
  keep(); window.addEventListener('pagehide', keep);
})();
</script>"""


@contextmanager
def shell(
    active: str,
    title: str,
    bridge: object | None = None,
    store: object | None = None,
    max_width: int = 1280,
) -> Iterator[None]:
    """Page chrome: palette + icon sidebar + header; yields the content column."""
    apply()
    if active != "settings":  # Close on Settings goes back to the page it was opened from
        ui.add_head_html(_REMEMBER_JS)

    drawer = ui.left_drawer(value=None, fixed=True).props(":breakpoint=1100 :width=210")
    with drawer:
        with ui.column().classes("w-full q-pa-sm").style("gap: 10px"):
            with ui.row().classes("items-center no-wrap q-px-sm").style("gap: 10px"):
                with ui.element("div").classes("bb-logo"):
                    # the master mark, same file as the favicon and app icons
                    ui.html('<img src="/pwa/mailforge.svg" alt="" width="42" height="42">')
                ui.label("MailForge").classes("bb-brand-name")
            _nav_menu(active, store)
            ui.element("div").classes("bb-nav-rule")
            with ui.element("div").classes("w-full q-px-sm"):
                theme_picker()
            ui.button("Sign out", icon="logout", on_click=_sign_out).props(
                "flat no-caps dense color=none"
            ).classes("bb-nav-btn")
            ui.label(APPROVAL_NOTE).classes("text-caption bb-drawer-note")

    with ui.header(elevated=False).classes("bb-header items-center q-px-md q-py-sm"):
        ui.button(icon="menu", on_click=drawer.toggle).props(
            'flat round dense color=none aria-label="Menu"').classes(
            "bb-menu-btn"
        )
        ui.label(title).classes("bb-page-title").props("role=heading aria-level=1")
        ui.space()
        ui.label(APPROVAL_NOTE).classes("text-caption bb-header-note")
        _outbox_widget(store)
        _sync_widget(store)
        _health_dot(bridge, store)

    # Every page starts at the same left edge: the column has one width, and a page that
    # reads better narrow is narrowed inside it.
    with ui.column().classes("w-full mx-auto bb-main-column").style(
        f"max-width: {PAGE_WIDTH}px; --mf-page: {max(760, int(max_width))}px; gap: 14px"
    ):
        yield
