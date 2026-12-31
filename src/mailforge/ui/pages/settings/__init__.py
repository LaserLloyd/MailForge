"""Settings, on the shared Settings standard (see ``ui/settings_kit.py``).

Nine sections, one module each. ``/settings`` shows the section list (and, on a wide
screen, the Mailboxes pane beside it); ``/settings/<section>`` shows one pane;
``/settings/<section>/<sub>[/<arg>]`` shows a sub-page (Models, Templates, Knowledge,
Activity), the pages that used to sit in the main menu.

The old addresses (``/models``, ``/templates``, ``/references``, ``/knowledge/<site>``,
``/activity``) and the sections that became one (``/settings/triage``, ``/settings/filing``)
redirect to their new place: :data:`REDIRECTS` / :func:`redirect_target`.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from types import ModuleType
from urllib.parse import quote

from nicegui import ui

from ... import settings_kit as kit
from . import about, agents, ai, appearance, drafting, inbox, keys, mailboxes, privacy
from ._ctx import Ctx

log = logging.getLogger(__name__)

#: key -> module. Order = the order of the section list.
SECTIONS: dict[str, ModuleType] = {
    "mailboxes": mailboxes,
    "ai": ai,
    "drafting": drafting,
    "inbox": inbox,
    "agents": agents,
    "privacy": privacy,
    "keys": keys,
    "appearance": appearance,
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
#: Sections that are now part of Inbox. A link to one of their rows (#filing-auto) still finds it.
OLD_SECTIONS = ("/settings/triage", "/settings/filing")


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
    elif path in OLD_SECTIONS:
        new = "/settings/inbox"
    if new is None:
        return None
    return new + (("?" + query) if query else "")


# --------------------------------------------------------------------------- search
# (section, anchor, label, words people may type instead). Every anchor must exist on its
# pane: tests/unit/test_settings_search.py renders each section and checks.
INDEX: list[tuple[str, str, str, str]] = [
    ("mailboxes", "mailboxes-list", "Your mailboxes", "inbox email account signature remove change password"),
    ("mailboxes", "mailboxes-add", "Add a mailbox", "new account connect imap password app password"),
    ("mailboxes", "mailboxes-smtp", "Outgoing mail server", "smtp send relay host"),
    ("mailboxes", "smtp-host", "Outgoing mail server: address", "smtp host"),
    ("mailboxes", "smtp-port", "Outgoing mail server: port", "smtp"),
    ("mailboxes", "smtp-user", "Outgoing mail server: username", "smtp"),
    ("mailboxes", "smtp-starttls", "Encrypt the connection (STARTTLS)", "tls encryption smtp"),
    ("mailboxes", "mailboxes-sites", "Sites", "brand site list"),
    ("keys", "keys-list", "Passwords and keys", "credential password secret token api key replace test reset missing refused"),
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
    ("ai", "ai-timeout", "Wait for an answer (seconds)", "timeout time limit slow"),
    ("ai", "ai-context", "How much the AI keeps in mind (tokens)", "context length window memory"),
    ("ai", "ai-translate-held", "Also translate mail held for review", "translation held"),
    ("ai", "ai-translate-local", "Translate on the local server only", "translation private"),
    ("ai", "ai-translate-days", "Translate mail from the last (days)", "translation backfill"),
    ("ai", "ai-translate-chars", "Longest text translated", "translation length characters"),
    ("drafting", "drafting-tone", "Tone", "style voice writing"),
    ("drafting", "drafting-signature", "Shared signature", "sign-off footer"),
    ("drafting", "drafting-learned", "Learned notes", "what drafting has learned learning style edits forget sign-off greeting"),
    ("drafting", "drafting-templates", "Templates", "response saved replies canned"),
    ("drafting", "drafting-knowledge", "Knowledge", "handbook references documents"),
    ("drafting", "drafting-style-paths", "Style-guide files", "style guide documents"),
    ("drafting", "drafting-context-paths", "Context files", "documents background"),
    ("inbox", "triage-picks", "Buttons on each mail", "quick picks one tap later done spam delete file tags"),
    ("inbox", "triage-after-action", "After you deal with a mail", "next auto advance list done later save spam delete"),
    ("inbox", "filing-auto", "File receipts and payments automatically", "auto file folders move"),
    ("inbox", "filing-receipts", "Receipts folder", "folder"),
    ("inbox", "filing-payments", "Payments folder", "folder"),
    ("inbox", "filing-taxes", "Taxes", "tax year export receipts"),
    ("agents", "agents-list", "Your agents", "assistant program bot key seat api permissions"),
    ("agents", "agents-add", "Add an agent", "new connect key bot program assistant preset reader sorter drafter"),
    ("privacy", "privacy-delete-mode", "Deleted mail on the mail server", "delete trash expunge"),
    ("privacy", "privacy-trash-days", "Keep deleted mail for (days)", "retention trash delete"),
    ("privacy", "privacy-recipient-allow", "Allowed recipient domains", "allowlist send"),
    ("privacy", "privacy-recipient-block", "Blocked recipient domains", "blocklist send"),
    ("privacy", "privacy-link-allow", "Trusted link domains", "links allowlist"),
    ("privacy", "privacy-pin", "PIN or password", "sign in login lock"),
    ("privacy", "privacy-backups", "Backups", "snapshot copy restore database"),
    ("privacy", "privacy-activity", "Activity log", "audit history record"),
    ("privacy", "privacy-quarantine-gate", "Held mail", "quarantine gate injection hold screening"),
    ("privacy", "privacy-quarantine-threshold", "Strictness", "quarantine threshold score"),
    ("privacy", "privacy-attachments", "Attachment limits", "attachment size count"),
    ("privacy", "privacy-quarantined-now", "Held right now", "quarantine held count"),
    ("appearance", "appearance-picker", "Theme", "dark mode light colour night contrast"),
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


#: A link to one setting opens what it is folded into, brings it into view and puts the focus there.
_JUMP_JS = """
(function(){
  function go(){
    var h=decodeURIComponent(location.hash.slice(1)); if(!h) return;
    var e=document.getElementById(h); if(!e) return;
    var box=document.getElementById('mf-settings-search');
    if(box && box.value){ box.value=''; box.dispatchEvent(new Event('input')); }
    var d=e.closest('details'); while(d){ d.open=true; d=d.parentElement && d.parentElement.closest('details'); }
    var opener=e.querySelector('[data-jump-open]');
    if(opener && opener.offsetParent){ opener.click(); return; }
    e.scrollIntoView({block:'center'});
    var c=e.querySelector('input,select,textarea,button,a'); if(c) c.focus({preventScroll:true});
    e.classList.add('set-flash'); setTimeout(function(){ e.classList.remove('set-flash'); }, 2200);
  }
  setTimeout(go, 120);
  if(window.__mfJump) return; window.__mfJump=true;
  window.addEventListener('hashchange', go);
  window.addEventListener('beforeunload', function(ev){
    var u=window.mfUnsaved||{}; for(var k in u) if(u[k]){ ev.preventDefault(); ev.returnValue=''; return; }
  });
})();
"""

#: The search field from the keyboard: arrows walk the matches, Enter opens one, Escape ends the search, / starts it.
SEARCH_JS = """
(function(){
  var box=document.getElementById('mf-settings-search'), list=document.getElementById('mf-settings-results');
  if(!box || !list || box.__mf) return; box.__mf=true;
  var at=-1, waiting=false;
  function links(){ return Array.prototype.slice.call(list.querySelectorAll('a.mf-result')); }
  function mark(i){
    var ls=links(); at=ls.length ? (i+ls.length)%ls.length : -1;
    ls.forEach(function(a,n){ a.id='mf-hit-'+n; a.setAttribute('aria-selected', n===at ? 'true':'false'); });
    if(at>=0){ box.setAttribute('aria-activedescendant','mf-hit-'+at); ls[at].scrollIntoView({block:'nearest'}); }
    else box.removeAttribute('aria-activedescendant');
  }
  function clear(){ box.value=''; box.dispatchEvent(new Event('input')); waiting=false; box.focus(); }
  function open(){ // not while the list still shows the matches of what was typed before
    var ls=links(); if(!ls.length || list.getAttribute('data-for')!==box.value.trim()) return false; ls[at<0?0:at].click(); return true; }
  box.addEventListener('keydown', function(e){
    if(e.isComposing) return;
    if(e.key==='ArrowDown'){ e.preventDefault(); mark(at+1); }
    else if(e.key==='ArrowUp'){ e.preventDefault(); mark(at<0 ? -1 : at-1); }
    else if(e.key==='Enter'){ e.preventDefault(); if(box.value.trim() && !open()) waiting=true; }
    else if(e.key.length===1) waiting=false;
    if(e.key==='Escape' && box.value){ e.preventDefault(); e.stopPropagation(); clear(); }
  });
  document.getElementById('mf-settings-search-clear').addEventListener('click', clear);
  new MutationObserver(function(){
    at=-1; box.removeAttribute('aria-activedescendant');
    box.setAttribute('aria-expanded', links().length ? 'true':'false');
    if(waiting && open()) waiting=false;
  }).observe(list, {childList:true, subtree:true, attributes:true, attributeFilter:['data-for']});
  document.addEventListener('keydown', function(e){
    var t=e.target;
    if(e.key==='/' && !e.ctrlKey && !e.metaKey && !e.altKey && !(t.closest && t.closest('input,textarea,select,[contenteditable="true"]')) && box.offsetParent){
      e.preventDefault(); box.focus(); }
  });
})();
"""


# --------------------------------------------------------------------------- page
def render_page(section: str | None, sub: str, arg: str, query: dict[str, str],
                store: object, settings: object, bridge: object | None) -> None:
    """Render the settings shell body: section list (with search) and one pane."""
    ctx = Ctx(store=store, settings=settings, bridge=bridge)
    index = section is None
    key = section or DEFAULT_SECTION
    ui.add_head_html(f'<link rel="stylesheet" href="{css_href()}">')

    mod = SECTIONS.get(key)
    # The theme's own settings page: list first, then one section, on anything narrow. Which section
    # shows is a page of its own here, so its "ready" and "open" states are set by us, not its script.
    wrap = ui.element("div").classes("mf-settings-wrap ui-settings-page w-full")
    kit.props(wrap, id="mf-settings", data_ui_ready=True, data_open=not index, data_ui_closable=True)
    with wrap:
        kit.close_button("Close settings", _CLOSE_JS, id="mf-settings-close")
        _nav(key if not index else None)
        with ui.element("div").classes("ui-settings-page__main"):
            pane = ui.element("section").classes("mf-pane ui-settings-pane")
            kit.props(pane, data_current=True, aria_labelledby="mf-pane-title")
        with pane:
            if mod is None:
                kit.empty("There is no such settings page", "Pick a section from the list.")
                return
            if sub:
                _sub_page(ctx, key, mod, sub, arg, query, pane)
                return
            with ui.element("header").classes("ui-settings-pane__head"):
                if not index:
                    _back("/settings", "All settings", icon_only=True)
                kit.heading(mod.TITLE)
                kit.intro(mod.INTRO)
            ctx.bar = kit.SaveBar()
            mod.render(ctx)
    ui.timer(0.05, lambda: ui.run_javascript(_JUMP_JS + SEARCH_JS), once=True)


#: The page Settings was opened from (written by every other page, see ``theme.shell``), else the inbox.
_CLOSE_JS = "() => { location.href = sessionStorage.getItem('mf-settings-from') || '/mail'; }"


def _back(href: str, text: str, *, icon_only: bool = False) -> None:
    """The way back: beside the title on a phone (a section), or named above it (a page inside one)."""
    link = ui.link("" if icon_only else text, href)
    link.classes("ui-btn ui-btn--ghost ui-btn--icon ui-settings-pane__back" if icon_only else "mf-back")
    kit.props(link, aria_label=f"Back to {text}")
    with link:
        ui.icon("arrow_back" if icon_only else "chevron_left")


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
        ctx.bar = kit.SaveBar()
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
    side = ui.element("div").classes("mf-nav ui-settings-page__side")
    with side:
        kit.search_box("mf-settings-search", lambda text: on_input(text), results_id="mf-settings-results")
        results = ui.element("div").classes("mf-results")
        kit.props(results, role="listbox", aria_label="Matching settings", id="mf-settings-results")
        nothing = kit.tag("", "p", "ui-settings-page__none", role="status")

        def on_input(text: str) -> None:
            hits = search_settings(text)
            typed = bool(text.strip())
            results.clear()
            kit.props(results, data_for=text.strip())
            results.set_visibility(bool(hits))
            nothing.set_text(f"No setting matches \u201c{text.strip()[:60]}\u201d. Try another word." if typed and not hits else "")
            nothing.set_visibility(typed and not hits)
            nav.set_visibility(not typed)
            with results:
                for h in hits:
                    with ui.link("", h["href"]).classes("mf-result") as link:
                        kit.props(link, role="option", tabindex="-1")
                        kit.tag(h["label"], "span", "mf-result__name")
                        kit.tag(h["where"], "span", "mf-result__where")

        results.set_visibility(False)
        nothing.set_visibility(False)
        nav = ui.element("nav").classes("ui-nav mf-sections")
        kit.props(nav, aria_label="Settings sections")
        with nav:
            for key, mod in SECTIONS.items():
                with ui.link("", f"/settings/{key}").classes("ui-nav__item mf-section-link") as link:
                    if key == current or (current is None and key == DEFAULT_SECTION):
                        kit.props(link, aria_current="page")
                    ui.icon(mod.ICON)
                    with ui.element("span").classes("ui-settings-page__name"):
                        kit.tag(mod.TITLE, "span")
                        kit.tag(mod.HINT, "span", "ui-settings-page__hint")
