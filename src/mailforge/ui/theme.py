"""Shared UI theme + app shell — see docs/STYLE-GUIDE.md (the canonical guide).

Colours come from the shared theme folder static/ui-theme/ (the ForgeUI
bundle: every theme the picker offers; generated files, re-vendored whole by
`python -m forgeui vendor` — never edited here). This module writes only layout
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
# own order (ui/nav_order.py) wins. Six entries (S9b): the Inbox page holds the New /
# Later / Done views; the old menu items (Dashboard, New, Later, Done, AI Review, Compose,
# Outbox) are redirects or buttons on those pages (ui/old_routes.py, nav_order.LEGACY_KEYS).
NAV: list[tuple[str, str, str, str]] = [
    ("inbox", "Inbox", "inbox", "/mail?filter=now"),
    ("saved", "Saved", "bookmark", "/mail?filter=archived"),
    ("sent", "Sent", "send", "/sent"),
    ("spam", "Spam & held", "gpp_maybe", "/spam"),
    ("taxes", "Taxes", "receipt_long", "/taxes"),
    ("settings", "Settings", "settings", "/settings"),
]

#: Page keys that highlight a menu entry other than their own.
ACTIVE_ALIASES: dict[str, str] = {
    "new": "inbox", "later": "inbox", "done": "inbox", "mail": "inbox", "dashboard": "inbox",
    "drafts": "inbox", "compose": "inbox", "outbox": "sent",
}

# The themes come from the shared drop-in folder static/ui-theme/: the ForgeUI
# (ThemeForge) bundle, written whole by `python -m forgeui vendor` and never
# edited here (docs/STYLE-GUIDE.md "Themes"). It is served at THEME_URL with
# no-cache, so a re-vendored folder is live on the next page load. MailForge's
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
.nicegui-content { padding: 18px 22px; }
.bb-menu-btn, .bb-back-row { display: none; }
.bb-header-note { white-space: nowrap; }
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
  border: 1px solid transparent;
  color: var(--text-secondary);
  transition: all 0.12s ease;
  justify-content: flex-start;
  padding: 0 12px;
}
.bb-nav-btn:hover { background: var(--surface-3); color: var(--text-primary); }
.bb-nav-drop { outline: 2px dashed var(--accent); outline-offset: -2px; }
.bb-nav-arrange-btn { font-size: 12px; opacity: .8; }
.bb-nav-btn--active {
  background: var(--accent-subtle);
  border-color: var(--accent);
  color: var(--text-link);
  box-shadow: 0 0 10px color-mix(in srgb, var(--accent) 35%, transparent);
}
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
.bb-main-column { min-width: 0; container: page / inline-size; }
.bb-mail-workspace {
  display: grid;
  grid-template-columns: minmax(300px, 380px) minmax(0, 1fr);
  min-height: calc(100vh - 160px);
  overflow: hidden;
}
.bb-mail-list {
  border-right: 1px solid var(--border);
  overflow-y: auto;
  max-height: calc(100vh - 160px);
}
/* rows must scroll, never flex-compress into unreadable slivers */
.bb-mail-list > * { flex: 0 0 auto; }
.bb-mail-pane {
  min-width: 0; container: pane / inline-size;
  overflow-y: auto;
  max-height: calc(100vh - 160px);
  padding: 16px 20px 96px; /* room for the sticky action bar */
}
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
.bb-bubble--user {
  background: var(--bubble-user-bg);
  color: var(--bubble-user-text);
  border-color: var(--bubble-user-border);
  border-bottom-right-radius: 4px;
}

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
.bb-stat .bb-stat-l { font-size: 11.5px; color: var(--text-secondary); text-transform: uppercase; letter-spacing: 0.06em; }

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
  font-size: 10.5px; color: var(--text-secondary);
  text-transform: uppercase; letter-spacing: 0.05em;
  white-space: normal; overflow-wrap: break-word; line-height: 1.25;
}
/* an empty metric still navigates, but must not compete for attention */
.bb-metric--zero { opacity: 0.66; }
.bb-metric--zero .bb-metric-n { color: var(--text-tertiary); }

/* health dot */
.bb-dot { width: 11px; height: 11px; border-radius: 50%; background: var(--text-tertiary); }
.bb-dot--up   { background: var(--success); box-shadow: 0 0 7px color-mix(in srgb, var(--success) 70%, transparent); }
.bb-dot--down { background: var(--danger);  box-shadow: 0 0 7px color-mix(in srgb, var(--danger) 70%, transparent); }
.bb-dot--warn { background: var(--warning); box-shadow: 0 0 7px color-mix(in srgb, var(--warning) 70%, transparent); }
.bb-dot--busy { background: var(--accent-hover); animation: bb-pulse 1s ease-in-out infinite; }
@keyframes bb-pulse { 0%,100% { opacity: 1; } 50% { opacity: 0.35; } }

/* dashboard bulk-action strip: quiet until something is ticked */
.bb-bulkbar { transition: border-color 0.12s ease; }
.bb-bulkbar--active { border-color: var(--accent) !important; }

/* mail-sync chip (header): dot + "checked N s ago" + refresh */
.bb-sync {
  display: inline-flex; align-items: center; gap: 7px;
  padding: 2px 4px 2px 9px; border-radius: 999px;
  border: 1px solid var(--border-strong); background: var(--surface-2);
}
.bb-sync .bb-sync-text {
  font-size: 11.5px; color: var(--text-secondary); white-space: nowrap;
  max-width: 260px; overflow: hidden; text-overflow: ellipsis;
}
.bb-sync--error .bb-sync-text { color: var(--danger-text); font-weight: 600; }
.bb-sync--warn  .bb-sync-text { color: var(--warning-text); font-weight: 600; }
.bb-sync--new { cursor: pointer; border-color: var(--accent); }
.bb-sync--new .bb-sync-text { color: var(--text-link); font-weight: 700; }

/* quasar component re-skin */
.q-field--outlined .q-field__control {
  background: var(--surface-sunken);
  border-radius: var(--radius-md);
}
.q-field--outlined .q-field__control:before { border-color: var(--border-strong); }
.q-textarea .q-field__native, .q-field__native, .q-field__input { color: var(--text-primary); }
.q-table { background: var(--surface-2); border-radius: var(--radius-md); }
.q-table th { color: var(--text-secondary); }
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
  .bb-header-note { display: none; }
  .q-header.bb-header { gap: 4px; }
  .q-btn { min-height: 40px; }
  .q-btn.q-btn--round { min-width: 40px; }
  .bb-sync-btn { margin: -8px 0; }
  .q-checkbox { min-height: 40px; }
  .q-btn-group .q-btn { padding: 0 14px; font-size: 13px; }
  .q-field--outlined .q-field__control { min-height: 40px; }
  .bb-toolbar { flex-wrap: wrap !important; }
  .bb-nav-btn { min-height: 44px; }
  .q-drawer { max-width: 86vw; }
}
@media (max-width: 760px) {
  .nicegui-content { padding: 12px !important; }
  .bb-sync:not(.bb-sync--error):not(.bb-sync--warn):not(.bb-sync--new) .bb-sync-text { display: none; }
  .bb-sync .bb-sync-text { max-width: 38vw; }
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
/* single-pane mail: one thing on screen at a time */
@container page (max-width: 779px) {
  .bb-mail-workspace { display: block; min-height: 0; }
  .bb-mail-list, .bb-mail-pane { max-height: none; border-right: 0; }
  .bb-mail-pane { padding: 12px 14px 20px; }
  .bb-mail-workspace.has-selection .bb-mail-list { display: none; }
  .bb-mail-workspace:not(.has-selection) .bb-mail-pane { display: none; }
  .bb-back-row { display: flex; }
  /* a message is open full-screen: the list's filters and bulk bar wait behind Back */
  .bb-main-column:has(.bb-mail-workspace.has-selection) :is(.bb-mail-filters, .bb-bulkbar-inbox) { display: none; }
}
/* the bulk-action strip: hide the keyboard hint, keep actions in tidy rows */
@container page (max-width: 779px) {
  .bb-bulkbar-inbox .bb-header-note { display: none; }
  .bb-bulkbar-inbox .q-space { display: none; }
  .bb-bulkbar-inbox .q-btn { flex: 1 1 auto; }
}
/* reader pieces, sized by the pane (or the page, on the full-page reader) */
@container (max-width: 599px) {
  .bb-reader-head { flex-wrap: wrap !important; }
  .bb-reader-head > .col { flex: 1 1 100% !important; order: -1; }
  .bb-sticky-actions { gap: 6px; padding: 8px; }
  .bb-sticky-actions > .q-btn { flex: 1 1 calc(50% - 6px); min-width: 0; }
  .bb-sticky-actions > .q-btn .q-btn__content { white-space: normal; text-align: center; }
}
/* rows that are "text left, status/actions right" stack when the container is narrow */
@container (max-width: 599px) {
  .bb-split, .bb-kv, .bb-notice { flex-wrap: wrap !important; }
  .bb-split > .col, .bb-notice > .col { flex: 1 1 100% !important; min-width: 0; }
  .bb-split > .col:first-child { flex-basis: 100% !important; }
  .bb-kv > :first-child { min-width: 0 !important; width: 100%; }
  .bb-split > .bb-clip-1, .bb-split > .col.bb-mono { flex: 1 1 100% !important; }
  .bb-notice > .q-btn { flex: 1 1 calc(50% - 8px); }
  .bb-notice > .col { order: 1; }
  .bb-notice > .q-btn { order: 2; }
}
/* long addresses / subjects wrap instead of pushing the page wide */
.bb-main-column, .bb-main-column .q-card, .bb-row, .bb-mail-pane { overflow-wrap: anywhere; }
.bb-main-column .q-btn, .bb-main-column .q-badge, .bb-badge { overflow-wrap: normal; }

/* triage: view tabs, tag chips, rows with one-tap actions, selection/undo bars */
.mf-tabs { gap: 6px; flex-wrap: nowrap; overflow-x: auto; scrollbar-width: thin; padding-bottom: 2px; }
.mf-tab.q-btn { border: 1px solid var(--border); border-radius: 999px; background: var(--surface-2);
  color: var(--text-secondary); font-weight: 650; min-height: 32px; padding: 0 12px; flex-shrink: 0; }
.mf-tab--on.q-btn { background: var(--accent-subtle); border-color: var(--accent); color: var(--text-link); }
.mf-count { margin-left: 6px; font-size: 11px; font-weight: 700; color: var(--text-tertiary); }
.mf-tab--on .mf-count { color: var(--text-link); }
.mf-chip { display: inline-flex; align-items: center; gap: 3px; padding: 1px 8px; border-radius: 999px;
  font-size: 11px; font-weight: 650; border: 1px solid var(--border); background: var(--surface-3);
  color: var(--text-secondary); white-space: nowrap; }
.mf-chip--money { background: var(--success-subtle); border-color: var(--success-border); color: var(--success-text); }
.mf-chip--due { background: var(--warning-subtle); border-color: var(--warning-border); color: var(--warning-text); }
.mf-chip--spam { background: var(--danger-subtle); border-color: var(--danger-border); color: var(--danger-text); }
.mf-chip--agent { background: var(--info-subtle); border-color: var(--info-border); color: var(--info-text); }
.mf-chip--place { border-style: dashed; color: var(--text-primary); font-weight: 750; }
.mf-needs { font-weight: 800; }
.mf-needs--reply { background: var(--accent-subtle); border-color: var(--accent); color: var(--text-link); }
.mf-needs--pay { background: var(--warning-subtle); border-color: var(--warning-border); color: var(--warning-text); }
.mf-needs--file { background: var(--success-subtle); border-color: var(--success-border); color: var(--success-text); }
.mf-needs--junk { background: var(--surface-3); color: var(--text-tertiary); }
a.mf-chip--draft { text-decoration: none; background: var(--info-subtle); border-color: var(--info-border);
  color: var(--info-text); }
a.mf-chip--draft:hover { border-color: var(--accent); }
.mf-line { font-size: 12.5px; color: var(--text-secondary); display: -webkit-box; -webkit-line-clamp: 2;
  -webkit-box-orient: vertical; overflow: hidden; overflow-wrap: anywhere; }
.mf-needsbar { gap: 6px; flex-wrap: wrap; align-items: center; }
.mf-capnote { font-size: 11.5px; color: var(--text-tertiary); }
.mf-acct { display: inline-flex; align-items: center; gap: 3px; font-size: 11px; color: var(--text-tertiary);
  border: 1px dashed var(--border-strong); border-radius: var(--radius-sm); padding: 0 6px; white-space: nowrap; }
.mf-dot { width: 9px; height: 9px; border-radius: 50%; background: var(--accent); flex-shrink: 0; margin-top: 6px; }
.mf-dot--off { background: transparent; }
.mf-preview { font-size: 12px; color: var(--text-tertiary); display: -webkit-box; -webkit-line-clamp: 1;
  -webkit-box-orient: vertical; overflow: hidden; overflow-wrap: anywhere; }
.mf-preview mark, .mf-snip mark { background: var(--warning-subtle); color: var(--text-primary); border-radius: 3px; padding: 0 1px; }
.mf-actions { gap: 6px; flex-wrap: wrap; margin-top: 4px; }
.mf-act.q-btn { min-height: 28px; padding: 0 10px; font-size: 12px; font-weight: 650; border-radius: var(--radius-sm); }
.mf-day { font-size: 11.5px; font-weight: 800; letter-spacing: .02em; color: var(--text-tertiary);
  text-transform: uppercase; padding: 8px 4px 0; }
.mf-selbar { position: sticky; top: 0; z-index: 5; gap: 6px; padding: 8px 10px; flex-wrap: wrap;
  background: var(--surface-1); border: 1px solid var(--accent); border-radius: var(--radius-md); }
.mf-undo { position: fixed; left: 50%; bottom: 18px; transform: translateX(-50%); z-index: 3000;
  background: var(--surface-1); border: 1px solid var(--border-strong); border-radius: var(--radius-md);
  padding: 8px 10px 8px 14px; gap: 10px; width: max-content; max-width: 94vw; flex-wrap: nowrap; }
.mf-legend { font-size: 11.5px; color: var(--text-tertiary); }
.mf-frame { width: 100%; height: min(72vh, 900px); border: 1px solid var(--border); border-radius: var(--radius-md);
  background: var(--surface-2); }
.mf-empty { color: var(--text-secondary); text-align: center; }
.mf-phone-only { display: none !important; }
.mf-time { font-size: 11.5px; color: var(--text-tertiary); flex-shrink: 0; font-variant-numeric: tabular-nums; }

/* why a mail is on Today: a word, and a tone only when it is late */
.mf-why { font-size: 11.5px; font-weight: 700; color: var(--text-link); white-space: nowrap; flex-shrink: 0; }
.mf-why--late { color: var(--danger-text); }
.mf-chip--back { background: var(--info-subtle); border-color: var(--info-border); color: var(--info-text); }
.mf-day--needs { color: var(--text-link); font-size: 12.5px; }
.mf-clear { padding: 10px 6px; color: var(--text-secondary); }
.mf-fold { gap: 2px; padding: 6px 6px 6px 14px; border: 1px dashed var(--border-strong);
  border-radius: var(--radius-md); font-size: 13px; color: var(--text-secondary); flex-wrap: nowrap !important; }
.mf-waiting { border-style: dashed; }
.mf-trouble { padding: 10px 14px; border: 1px solid var(--warning-border); background: var(--warning-subtle);
  color: var(--warning-text); border-radius: var(--radius-md); }
.mf-sender { display: flex; align-items: center; gap: 12px; padding: 12px 14px; flex-wrap: wrap; }
.mf-sender > .col { flex: 1 1 260px; }

/* rows: the mail speaks, the actions stay quiet. One line of plain words; with a mouse
   they appear on the row under the pointer (or holding the focus). */
.bb-mail-list > .bb-row { position: relative; padding: 9px 12px; border-color: transparent;
  background: transparent; content-visibility: auto; contain-intrinsic-size: auto 92px; }
.bb-mail-list > .bb-row:hover { background: var(--surface-3); }
.bb-mail-list > .bb-row.bb-row--selected { background: var(--accent-subtle); border-color: var(--accent); }
.bb-mail-list { gap: 2px !important; }
.bb-row .mf-line { -webkit-line-clamp: 1; }
.bb-row .mf-act.q-btn { color: var(--text-secondary); padding: 0 8px; }
.bb-row .mf-act.q-btn:hover { background: var(--surface-sunken); color: var(--text-primary); }
.bb-row .mf-act.q-btn[data-act=delete]:hover, .bb-row .mf-act.q-btn[data-act=spam]:hover { color: var(--danger-text); }
.bb-row .mf-actions { gap: 0; flex-wrap: nowrap; margin-left: -8px; }
@media (hover: hover) and (pointer: fine) and (min-width: 761px) {
  .bb-mail-list > .bb-row .mf-actions:not(.mf-actions--stay) { position: absolute; right: 8px; bottom: 6px;
    margin: 0; padding: 2px; border-radius: var(--radius-sm); background: var(--surface-3);
    border: 1px solid var(--border-strong); opacity: 0; pointer-events: none; }
  .bb-mail-list > .bb-row:hover .mf-actions, .bb-mail-list > .bb-row:focus-within .mf-actions {
    opacity: 1; pointer-events: auto; }
}
.mf-reader-actions .mf-act.q-btn { min-height: 34px; }
/* outline buttons write in the text tones, readable on light and dark alike */
.mf-act.q-btn--outline { color: var(--text-link); }
.mf-act.q-btn--outline:is([data-act=delete], [data-act=spam], [data-act=leave]) { color: var(--danger-text); }
.mf-act.q-btn--outline:is([data-act=notspam], [data-act=restore], [data-act=file]) { color: var(--success-text); }
.mf-key { display: inline-block; min-width: 26px; padding: 2px 7px; text-align: center; font-family: var(--font-mono);
  font-size: 12.5px; border: 1px solid var(--border-strong); border-bottom-width: 2px; border-radius: var(--radius-sm); }
.q-btn:focus-visible, .bb-row:focus-visible, .mf-tab:focus-visible, a:focus-visible {
  outline: 2px solid var(--focus-ring, var(--accent)); outline-offset: 2px; }

@media (max-width: 1099px) {
  .mf-tab.q-btn, .mf-act.q-btn, .mf-reader-actions .mf-act.q-btn { min-height: 40px; }
  /* a tap on the sender opens the mail, like the rest of the row (the reader copies it) */
  .bb-mail-list .bb-copy-addr { pointer-events: none; }
}
@media (max-width: 760px) {
  .mf-wide-only { display: none !important; }
  .mf-frame { height: 70vh; }
  .q-header.bb-header { min-height: 52px; padding-top: 4px; padding-bottom: 4px; }
  /* search, compose and the mailbox share two short lines */
  .bb-mail-filters { gap: 8px; }
  .bb-mail-filters > .bb-toolbar-grow.q-input { width: auto !important; flex: 1 1 calc(100% - 60px) !important;
    min-width: 0 !important; order: -2; }
  .bb-mail-filters > .mf-compose { order: -1; width: 44px; padding: 0; }
  .bb-mail-filters > .mf-compose .q-btn__content { font-size: 0; }
  .bb-mail-filters > .mf-compose .q-icon { margin: 0; font-size: 22px; }
  .bb-mail-filters > .mf-search-go { display: none; }
  .mf-selectline { min-height: 40px; }
  .bb-mail-list { padding: 4px !important; }
  .bb-mail-list > .bb-row { padding: 9px 8px 2px; }
  .bb-row .mf-act.q-btn { min-height: 40px; padding: 0 10px; font-size: 13px; }
  .bb-row .mf-actions { margin-top: 0; }
  .mf-fold .mf-act.q-btn { min-height: 44px; padding: 0 8px; }
  .mf-undo { bottom: calc(76px + env(safe-area-inset-bottom)); }
}
/* one thing at a time: an open mail gets the screen, its actions the bottom edge */
@container page (max-width: 779px) {
  .bb-main-column:has(.bb-mail-workspace.has-selection) .mf-listchrome { display: none; }
  .bb-mail-workspace.has-selection { overflow: visible; border: 0; background: transparent; }
  .has-selection .bb-mail-pane { overflow: visible; padding: 4px 2px 0; }
  .has-selection .bb-mail-pane { position: relative; }
  .has-selection .mf-step { position: absolute; top: 4px; right: 2px; }
  /* the mail comes first; its label and tags follow it */
  .has-selection .mf-needsbar, .has-selection .mf-tagsrow { order: 50; }
  .has-selection .mf-phone-only { display: inline-flex !important; }
  .has-selection .mf-reader-actions { order: 99; position: sticky; bottom: 0; z-index: 6; flex-wrap: nowrap;
    justify-content: space-between; gap: 0 !important; margin: 0; overflow-x: auto; scrollbar-width: none;
    padding: 4px 2px calc(4px + env(safe-area-inset-bottom)); background: var(--surface-1);
    border-top: 1px solid var(--border-strong); }
  .has-selection .mf-reader-actions .mf-act.q-btn { flex: 1 0 58px; min-height: 52px; padding: 2px 4px;
    font-size: 11.5px; background: transparent !important; color: var(--text-secondary) !important; }
  .has-selection .mf-reader-actions .mf-act.q-btn:before { border: 0 !important; }
  .has-selection .mf-reader-actions .mf-act.q-btn .q-btn__content { flex-direction: column; gap: 2px; flex-wrap: nowrap; }
  .has-selection .mf-reader-actions .mf-act.q-btn .q-icon { margin: 0; font-size: 21px; }
  .has-selection .mf-reader-actions .mf-act.q-btn[data-act=done] { color: var(--text-link) !important; }
  .has-selection .mf-reader-actions .mf-act.q-btn[data-act=delete],
  .has-selection .mf-reader-actions .mf-act.q-btn[data-act=spam] { color: var(--danger-text) !important; }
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
    label = "DEFERRED" if state == "DEFERRED_NO_LLM" else (state or "?")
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
    return badge("QUARANTINED", "error")


def screening_badge(status: Any) -> ui.html | None:
    value = str(status or "").upper()
    labels = {
        "CONTENT": ("CONTENT", "success"),
        "POTENTIAL_SPAM": ("POTENTIAL SPAM", "warning"),
        "POTENTIAL_ISSUE": ("POTENTIAL ISSUE", "error"),
        "SPAM": ("SPAM", "error"),
        "FILED": ("FILED", "accent"),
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


def _health_dot(bridge: object | None, store: object | None = None) -> None:
    """Compact live AI/retrieval health status for the app header."""
    dot = ui.element("div").classes("bb-dot")
    with dot:
        tip = ui.tooltip("checking the AI…")
    # Quiet note beside the dot, shown only while the chosen model is not answering.
    note = ui.label("AI unavailable, using rules").classes("text-caption bb-ai-note").props("id=ai-unavailable")
    note.style("color: var(--text-secondary)")
    note.set_visibility(False)
    retrieval = "references: vector search ready" if getattr(store, "vec_enabled", False) else (
        "references: text-only until sqlite-vec is installed"
    )
    if bridge is None:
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
                tip.set_text(f"No AI is chosen: rules sort your mail; {retrieval}")
                return
            dot.classes(add="bb-dot--up" if not failing else "bb-dot--warn")
            model = getattr(bridge, "active_model", None) or getattr(bridge, "model_id", "configured model")
            tip.set_text(
                f"AI online ({model}); {retrieval}"
                if not failing else f"AI unavailable, using rules. Mail still works; {retrieval}"
            )
            note.set_visibility(failing)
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
    chip = ui.element("div").classes("bb-sync")
    with chip:
        dot = ui.element("div").classes(f"bb-dot {kind}")
        label = ui.label(text).classes("bb-sync-text")
        tooltip = ui.tooltip(tip).style("white-space: pre-line; max-width: 420px")
        btn = ui.button(icon="refresh").props("flat round dense size=sm").classes("bb-sync-btn")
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
            text = f"{n} new message{'s' if n != 1 else ''} — click to show"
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
        before = registry.seqs()
        if not before:
            ui.notify("No mailbox listener is running — nothing to refresh.", type="warning")
            return
        new_before = sum(a.new_total for a in registry.snapshot())
        btn.props("loading")
        _paint()
        try:
            registry.request_refresh()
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
        ui.label("Outbox: " + ", ".join(parts)).classes("bb-sync-text")
        ui.tooltip(
            "Messages staged for your approval, and any send whose result was "
            "never recorded. Click to open Sent."
        ).style("white-space: pre-line; max-width: 380px")
    chip.on("click", lambda: ui.navigate.to("/sent"))


def _sign_out() -> None:
    from .app import sign_out_current_browser

    sign_out_current_browser()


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
                .props("flat no-caps dense draggable=true")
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
        ).props('flat no-caps dense aria-label="Arrange the menu: reorder items"').classes(
            "bb-nav-btn bb-nav-arrange-btn"
        )

    _menu()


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

    drawer = ui.left_drawer(value=None, fixed=True).props(":breakpoint=1100 :width=210")
    with drawer:
        with ui.column().classes("w-full q-pa-sm").style("gap: 10px"):
            with ui.row().classes("items-center no-wrap q-px-sm").style("gap: 10px"):
                with ui.element("div").classes("bb-logo"):
                    # the master mark, same file as the favicon and app icons
                    ui.html('<img src="/pwa/mailforge.svg" alt="" width="42" height="42">')
                ui.label("MailForge").classes("bb-brand-name")
            ui.element("div").style(
                "height:1px;width:100%;background:var(--border-strong)"
            )
            _nav_menu(active, store)
            ui.element("div").style(
                "height:1px;width:100%;background:var(--border-strong);margin-top:6px"
            )
            with ui.element("div").classes("w-full q-px-sm"):
                theme_picker()
            ui.button("Sign out", icon="logout", on_click=_sign_out).props(
                "flat no-caps dense"
            ).classes("bb-nav-btn")

    with ui.header(elevated=False).classes("bb-header items-center q-px-md q-py-sm"):
        ui.button(icon="menu", on_click=drawer.toggle).props("flat round dense").classes(
            "bb-menu-btn"
        )
        ui.label(title).classes("text-h6").style("font-weight:700")
        ui.space()
        ui.label("human approval: nothing sends without you").classes(
            "text-caption bb-header-note"
        ).style("color: var(--text-secondary)")
        _outbox_widget(store)
        _sync_widget(store)
        _health_dot(bridge, store)

    with ui.column().classes("w-full mx-auto bb-main-column").style(
        f"max-width: {max(760, int(max_width))}px; gap: 14px"
    ):
        yield
