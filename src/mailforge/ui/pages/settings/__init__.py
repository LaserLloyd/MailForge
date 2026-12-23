"""Settings, on the shared Settings standard (see ``ui/settings_kit.py``).

Ten-ish sections, one module each. ``/settings`` shows the section list (and, on a wide
screen, the Mailboxes pane beside it); ``/settings/<section>`` shows one pane;
``/settings/<section>/<sub>[/<arg>]`` shows a sub-page (Models, Templates, Knowledge,
Activity), the pages that used to sit in the main menu.

The old addresses (``/models``, ``/templates``, ``/references``, ``/knowledge/<site>``,
``/activity``) redirect to their new place: :data:`REDIRECTS` / :func:`redirect_target`.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from types import ModuleType
from urllib.parse import quote

from nicegui import ui

from ... import settings_kit as kit
from . import about, agents, ai, appearance, drafting, filing, keys, mailboxes, privacy, triage
from ._ctx import Ctx

log = logging.getLogger(__name__)

#: key -> module. Order = the order of the section list.
SECTIONS: dict[str, ModuleType] = {
    "mailboxes": mailboxes,
    "keys": keys,
    "ai": ai,
    "drafting": drafting,
    "agents": agents,
    "triage": triage,
    "filing": filing,
    "appearance": appearance,
    "privacy": privacy,
    "about": about,
}
DEFAULT_SECTION = "mailboxes"

#: Sub-pages that used to be main-menu pages: (section, sub) -> heading.
SUBPAGES: dict[tuple[str, str], str] = {
    ("ai", "models"): "Models",
    ("drafting", "templates"): "Templates",
    ("drafting", "knowledge"): "Knowledge",
    ("privacy", "activity"): "Activity log",
    ("agents", "agent"): "Agent",
}

CSS_PATH = Path(__file__).resolve().parents[2] / "static" / "mf-settings.css"
CSS_URL = "/mf-settings.css"


def css_href() -> str:
    try:
        v = hashlib.sha256(CSS_PATH.read_bytes()).hexdigest()[:10]
    except OSError:
        v = "0"
    return f"{CSS_URL}?v={v}"


# --------------------------------------------------------------------------- old addresses
def redirect_target(path: str, query: str = "") -> str | None:
    """Where an old address now lives, or None when ``path`` is not an old address."""
    path = path.rstrip("/") or "/"
    new: str | None = None
    if path == "/models":
        new = "/settings/ai/models"
    elif path == "/templates":
        new = "/settings/drafting/templates"
    elif path == "/references":
        new = "/settings/drafting/knowledge"
    elif path.startswith("/knowledge/") and len(path) > len("/knowledge/"):
        new = "/settings/drafting/knowledge/" + quote(path[len("/knowledge/"):], safe="")
    elif path == "/activity":
        new = "/settings/privacy/activity"
    if new is None:
        return None
    return new + (("?" + query) if query else "")


# --------------------------------------------------------------------------- search
# (section, anchor, label, words people may type instead). Every anchor must exist on its
# pane: tests/unit/test_settings_search.py renders each section and checks.
INDEX: list[tuple[str, str, str, str]] = [
    ("mailboxes", "mailboxes-list", "Your mailboxes", "inbox email account signature remove"),
    ("mailboxes", "mailboxes-add", "Add a mailbox", "new account connect imap password app password"),
    ("mailboxes", "mailboxes-smtp", "Outgoing mail server", "smtp send relay"),
    ("mailboxes", "smtp-host", "Outgoing server (SMTP host)", "smtp"),
    ("mailboxes", "smtp-port", "Outgoing port", "smtp"),
    ("mailboxes", "smtp-user", "Outgoing username", "smtp"),
    ("mailboxes", "smtp-starttls", "Use STARTTLS", "tls encryption smtp"),
    ("mailboxes", "mailboxes-sites", "Sites", "brand site list"),
    ("keys", "keys-list", "Keys and passwords", "credential password secret token api key replace test reset missing refused"),
    ("ai", "ai-backend", "Where the AI runs", "level none local hosted platform provider server api key model openai anthropic"),
    ("ai", "ai-status", "Where your mail text goes", "privacy disclosure status band"),
    ("ai", "ai-features", "What the AI may do", "features switches"),
    ("ai", "ai-tag-model", "Ask a model about mail the rules are unsure of", "tagging ai tags"),
    ("ai", "ai-needs", "Work out what each mail needs from you", "needs label pay reply"),
    ("ai", "ai-summaries", "One-line summaries", "summary cost"),
    ("ai", "ai-hosted-unscreened", "Let a hosted service read all ordinary mail", "hosted privacy unscreened standard"),
    ("ai", "ai-auto-drafts", "Prepare reply drafts ahead of time", "drafts auto reply"),
    ("ai", "ai-learning", "Learn from the replies you edit", "learning style edits"),
    ("ai", "ai-translate", "Translate mail that is not in English", "translation language"),
    ("ai", "ai-models", "Models", "model list installed lm studio"),
    ("ai", "ai-fallback", "If the chosen model fails", "fallback local rules"),
    ("ai", "ai-timeout", "Wait for an answer (seconds)", "timeout slow"),
    ("ai", "ai-context", "Context length (tokens)", "context window"),
    ("ai", "ai-translate-held", "Also translate mail held for review", "translation held"),
    ("ai", "ai-translate-local", "Translate on the local server only", "translation private"),
    ("ai", "ai-translate-days", "Translate mail from the last (days)", "translation backfill"),
    ("ai", "ai-translate-chars", "Longest text translated", "translation length characters"),
    ("drafting", "drafting-tone", "Tone", "style voice writing"),
    ("drafting", "drafting-signature", "Shared signature", "sign-off footer"),
    ("drafting", "drafting-style-paths", "Style-guide files", "style guide documents"),
    ("drafting", "drafting-context-paths", "Context files", "documents background"),
    ("drafting", "drafting-learned", "What drafting has learned", "learning notes style edits forget sign-off greeting"),
    ("drafting", "drafting-templates", "Response templates", "saved replies canned"),
    ("drafting", "drafting-knowledge", "Knowledge", "handbook references documents"),
    ("agents", "agents-list", "Your agents", "assistant program bot key seat api permissions"),
    ("agents", "agents-add", "Add an agent", "new connect key bot program assistant preset reader sorter drafter"),
    ("triage", "triage-picks", "Quick picks", "buttons one tap later done spam delete file"),
    ("filing", "filing-auto", "File receipts and payments automatically", "auto file folders move"),
    ("filing", "filing-receipts", "Receipts folder", "folder"),
    ("filing", "filing-payments", "Payments folder", "folder"),
    ("appearance", "appearance-picker", "Theme", "dark mode light colour night contrast"),
    ("privacy", "privacy-quarantine-gate", "Quarantine gate", "quarantine injection hold screening"),
    ("privacy", "privacy-quarantine-threshold", "Strictness", "quarantine threshold score"),
    ("privacy", "privacy-attachments", "Attachment limits", "attachment size count"),
    ("privacy", "privacy-quarantined-now", "Held right now", "quarantine held count"),
    ("privacy", "privacy-recipient-allow", "Allowed recipient domains", "allowlist send"),
    ("privacy", "privacy-recipient-block", "Blocked recipient domains", "blocklist send"),
    ("privacy", "privacy-link-allow", "Trusted link domains", "links allowlist"),
    ("privacy", "privacy-delete-mode", "On the mail server", "delete trash expunge"),
    ("privacy", "privacy-trash-days", "Keep deleted mail for (days)", "retention trash delete"),
    ("privacy", "privacy-pin", "PIN or password", "sign in login lock"),
    ("privacy", "privacy-backups", "Backups", "snapshot copy restore database"),
    ("triage", "triage-after-action", "After you deal with a mail", "next auto advance list"),
    ("privacy", "privacy-activity", "Activity log", "audit history record"),
    ("about", "about-version", "Version", "release"),
    ("about", "about-health", "Health", "status healthz monitor"),
    ("about", "about-licence", "Licence", "license mit"),
]


def search_settings(query: str, limit: int = 8) -> list[dict[str, str]]:
    """Rows whose label or synonyms match every word typed; best match first."""
    words = [w for w in (query or "").lower().split() if w]
    if not words:
        return []
    scored: list[tuple[int, int, dict[str, str]]] = []
    for pos, (section, anchor, label, syn) in enumerate(INDEX):
        lab, hay = label.lower(), f"{label} {syn} {SECTIONS[section].TITLE}".lower()
        if not all(w in hay for w in words):
            continue
        score = 0 if all(w in lab for w in words) else (1 if any(lab.startswith(w) for w in words) else 2)
        scored.append((score, pos, {"section": section, "anchor": anchor, "label": label,
                                    "where": SECTIONS[section].TITLE,
                                    "href": f"/settings/{section}#{anchor}"}))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [t[2] for t in scored[:limit]]


_JUMP_JS = """
(function(){
  function go(){
    var h=decodeURIComponent(location.hash.slice(1)); if(!h) return;
    var e=document.getElementById(h); if(!e) return;
    var d=e.closest('details'); while(d){ d.open=true; d=d.parentElement && d.parentElement.closest('details'); }
    e.scrollIntoView({block:'center'});
    e.classList.add('set-flash'); setTimeout(function(){ e.classList.remove('set-flash'); }, 2200);
  }
  setTimeout(go, 120);
  if(!window.__mfJump){ window.__mfJump=true; window.addEventListener('hashchange', go); }
})();
"""


# --------------------------------------------------------------------------- page
def render_page(section: str | None, sub: str, arg: str, query: dict[str, str],
                store: object, settings: object, bridge: object | None) -> None:
    """Render the settings shell body: section list (with search) and one pane."""
    ctx = Ctx(store=store, settings=settings, bridge=bridge)
    index = section is None
    key = section or DEFAULT_SECTION
    from ... import theme

    ui.add_head_html(  # the theme's component layer (badges, buttons, empty states), then ours
        f'<link rel="stylesheet" href="{theme.THEME_URL}/ui-components.css">\n'
        f'<link rel="stylesheet" href="{css_href()}">')

    mod = SECTIONS.get(key)
    wrap = ui.element("div").classes("mf-settings-wrap w-full")
    kit.props(wrap, id="mf-settings")
    if index:
        wrap.classes("is-index")
    with wrap:
        _nav(key if not index else None)
        pane = ui.element("div").classes("mf-pane")
        with pane:
            if mod is None:
                kit.empty("There is no such settings page", "Pick a section from the list.")
                return
            if sub:
                _sub_page(ctx, key, mod, sub, arg, query, pane)
                return
            if not index:
                _back("/settings", "All settings")
            kit.heading(mod.TITLE)
            kit.intro(mod.INTRO)
            mod.render(ctx)
    ui.timer(0.05, lambda: ui.run_javascript(_JUMP_JS), once=True)


def _back(href: str, text: str) -> None:
    ui.link(text, href).classes("mf-back")


def _sub_page(ctx: Ctx, key: str, mod: ModuleType, sub: str, arg: str, query: dict[str, str],
              pane: ui.element) -> None:
    heading = SUBPAGES.get((key, sub))
    if heading is None:
        _back(f"/settings/{key}", mod.TITLE)
        kit.empty("There is no such settings page", "Go back and pick one from the list.")
        return
    if key == "agents":  # one agent's page: its heading is the agent's name; back goes to the list
        name = mod.sub_heading(ctx, sub, arg)
        if name is None:
            _back(f"/settings/{key}", mod.TITLE)
            kit.empty("There is no such agent", "Go back and pick one from the list.")
            return
        _back(f"/settings/{key}", mod.TITLE)
        kit.heading(name)
        mod.sub(ctx, sub, arg, query)
        return
    pane.classes("mf-pane--wide")
    _back(f"/settings/{key}" if not arg else f"/settings/{key}/{sub}", mod.TITLE if not arg else heading)
    kit.heading(heading)
    if (key, sub) == ("ai", "models"):
        from .. import models

        models.render(ctx.bridge)
    elif (key, sub) == ("privacy", "activity"):
        from .. import activity

        activity.render(ctx.store, ctx.settings)
    elif not drafting.sub(ctx, sub, arg, query):
        kit.empty("There is no such settings page")


def _nav(current: str | None) -> None:
    nav = ui.element("nav").classes("mf-nav")
    kit.props(nav, aria_label="Settings sections")
    with nav:
        kit.search_box("mf-settings-search", lambda text: on_input(text))
        results = ui.element("ul").classes("mf-results")
        kit.props(results, role="listbox", aria_label="Matching settings")

        def on_input(text: str) -> None:
            hits = search_settings(text)
            results.clear()
            results.set_visibility(bool(hits) or bool(text.strip()))
            with results:
                if not hits:
                    kit.none_item("No setting matches that.")
                for h in hits:
                    with ui.element("li"):
                        ui.link(f"{h['label']} ({h['where']})", h["href"]).classes("mf-result")

        results.set_visibility(False)
        with ui.element("ul").classes("mf-sections"):
            for key, mod in SECTIONS.items():
                with ui.element("li"):
                    link = ui.link(mod.TITLE, f"/settings/{key}").classes("mf-section-link")
                    if key == current:
                        kit.props(link, aria_current="page")
