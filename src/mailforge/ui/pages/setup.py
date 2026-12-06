"""First run: ``/setup``, shown while no mailbox exists.

Four short steps: your mailbox, the AI level (default No AI), a sign-in PIN, done.
The mailbox is added by the same function Settings > Mailboxes uses
(:func:`mailforge.accounts.add_account`), after the password has been checked against
the server, so a wrong password saves nothing anywhere. The AI step is the Settings > AI
level picker, so there is one set of choices and one save path. Safe defaults are not
asked about: every send needs a person, no agent has a key, and no model is used until
one is chosen here or later in Settings.
"""

from __future__ import annotations

import ipaddress
import logging
import re
from typing import Any

from nicegui import run, ui

from ...paths import ui_host
from ..settings_kit import Form
from .. import presend
from .. import settings_kit as kit
from .settings import Ctx
from .settings import ai as ai_pane
from ...ai import choice as ch
from ...mail import providers_table as pt

log = logging.getLogger(__name__)

STEPS = ("mailbox", "ai", "pin", "done")
STEP_TITLES = {
    "mailbox": "Add your mailbox",
    "ai": "Choose how much AI to use",
    "pin": "Protect this window",
    "done": "You are set up",
}


# ----------------------------------------------------------------------- pure helpers
def needs_setup(settings: Any) -> bool:
    """True while no mailbox is configured: the app opens the wizard instead of an empty inbox."""
    return not list(getattr(settings, "imap_accounts", None) or [])


def is_loopback(host: str) -> bool:
    h = (host or "").strip().strip("[]").split("%", 1)[0]
    if h.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def pin_skip_refused(host: str | None = None) -> bool:
    """Skipping the sign-in is only allowed while the window is reachable from this computer
    alone. A UI bound to any other address (a container, a LAN) must have a PIN or password."""
    return not is_loopback(ui_host() if host is None else host)


def label_for(address: str, taken: set[str]) -> str:
    """A short, valid account label from the address (``alex@gmail.com`` -> ``alex``)."""  # scrub-check: allow (documentation example)
    base = re.sub(r"[^a-z0-9._-]", "", address.split("@", 1)[0].lower()).lstrip("._-")[:40] or "mail"
    label, n = base, 2
    while label in {t.lower() for t in taken}:
        label, n = f"{base}-{n}", n + 1
    return label


def safe_defaults(settings: Any) -> dict[str, Any]:
    """What a fresh install starts with, checked rather than assumed (the wizard never offers
    to change any of it)."""
    from ...ai.registry import effective_ai

    sec = settings.security
    return {
        "require_human_approval": bool(sec.require_human_approval),
        "autosend_allowed": bool(sec.autosend_allowed),
        "ai_level": effective_ai(settings).backend,
    }


def choose_no_ai(settings: Any) -> None:
    """Write ``[ai] backend = none`` so a fresh install is explicitly No AI (without an
    ``[ai]`` table the older ``[llm]`` keys would decide, and they point at a local server)."""
    snap = ch.snapshot(settings)
    cand = ch.candidate(settings, ch.Choice(level="none"))
    kit.persist(settings, lambda: ch.apply(settings, cand), lambda: ch.restore(settings, snap))


def add_first_mailbox(settings: Any, **fields: Any) -> Any:
    """:func:`add_account` for the wizard. No AI is written first, so a wizard left after this
    step (a closed tab, a restart) never reads mail with a model the person did not choose."""
    from ...accounts import add_account

    ch.set_no_ai_if_unset(settings)
    return add_account(settings, **fields)


def local_prefill(found: Any) -> tuple[str, str]:
    """What the Local model form starts with: the server that answered, else blank."""
    return (found.base_url, found.model) if found is not None else ("", "")


# ----------------------------------------------------------------------- page
def render(store: object, settings: Any, bridge: object | None, *, draft: dict[str, Any] | None = None) -> None:
    from .. import theme
    from . import settings as settings_pkg

    theme.apply()
    ui.add_head_html(
        f'<link rel="stylesheet" href="{theme.THEME_URL}/ui-components.css">\n'
        f'<link rel="stylesheet" href="{settings_pkg.css_href()}">')
    ctx = Ctx(store=store, settings=settings, bridge=bridge)
    state: dict[str, Any] = {"step": "mailbox", "draft": dict(draft or {}), "account": None, "sel": "none",
                             "gate": ch.Gate(), "prefill": None, "probe": None}
    outer = ui.element("div").style("width: 100%; max-width: 680px; margin: 0 auto; padding: 24px 16px")
    kit.props(outer, id="setup")
    with outer:
        with ui.row().classes("items-center no-wrap").style("gap: 10px"):
            ui.html('<img src="/pwa/mailforge.svg" alt="" width="36" height="36">')
            ui.label("MailForge").classes("text-h6").style("font-weight:700")
        # the settings styles are keyed on #mf-settings .mf-pane and its direct children
        wrap = ui.element("div").classes("mf-settings-wrap w-full")
        kit.props(wrap, id="mf-settings")
        wrap.style("display: block")  # the Settings window is a nav column + pane grid; the wizard has no nav
        with wrap:
            body = ui.element("div").classes("mf-pane")

    def go(step: str) -> None:
        state["step"] = step
        if step in ("pin", "done"):
            _start_collecting(state)  # the AI choice is made: now the first mail may be read
        body.clear()
        with body:
            _frame(ctx, state, go)

    with body:
        _frame(ctx, state, go)


def _start_collecting(state: dict[str, Any]) -> None:
    """Begin collecting the new mailbox in the running service (once). Not before the AI step is
    done, so mail is never handed to a model the person has not chosen. A service that is not
    running picks the mailbox up at its next start."""
    account = state.get("account")
    if account is None or state.get("collecting"):
        return
    state["collecting"] = True
    try:
        from ... import runtime

        runtime.start_listener_for(account)
    except Exception:  # noqa: BLE001
        log.exception("setup: could not start the listener")


def _frame(ctx: Ctx, state: dict[str, Any], go: Any) -> None:
    step = state["step"]
    n = STEPS.index(step) + 1
    kit.tag(f"Step {n} of {len(STEPS)}", "p", "dev-group-hint", id="setup-step").style("margin: var(--space-3) var(--space-4) 0")
    kit.heading(STEP_TITLES[step])
    {"mailbox": _mailbox, "ai": _ai, "pin": _pin, "done": _done}[step](ctx, state, go)


# ----------------------------------------------------------------------- 1. mailbox
def _mailbox(ctx: Ctx, state: dict[str, Any], go: Any) -> None:
    settings = ctx.settings
    draft = state["draft"]
    pid = draft.get("provider") or "imap"
    prov = pt.get(pid) or pt.get("imap")
    kit.intro("MailForge reads this mailbox and prepares replies. It never sends anything by itself: "
              "every message waits for your approval.")
    form = Form("setup")
    res_holder: dict[str, Any] = {}

    async def provider_changed(value: str) -> None:
        v = await form.values()
        state["draft"] = {"provider": value, "user": str(v.get("user") or "")}
        go("mailbox")

    with kit.section("Your mailbox", "Pick your provider; the server settings fill in.", id="setup-mailbox"):
        with kit.card():
            form.select("provider", "Provider", "", {p.id: p.label for p in pt.PROVIDERS}, pid,
                        on_change=provider_changed)
            if not prov.supported:
                kit.band("bad", prov.unsupported_note, id="setup-unsupported")
            else:
                form.text("user", "Email address", "", value=draft.get("user", ""),
                          placeholder="you@example.com")
                form.text("secret", "App password" if prov.id != "imap" else "Password or app password",
                          prov.password_hint or "Typed here, saved to the system keyring, never shown again.",
                          type_="password", stored_secret=False)
        if prov.supported:
            with kit.more("adv", "Server settings", "Filled in for your provider. Change them only if "
                          "your provider says so.", open=(prov.id == "imap"), id="setup-servers"):
                with kit.card():
                    form.text("host", "Incoming server (IMAP)", "", value=prov.imap_host or draft.get("host", ""))
                    form.text("port", "Incoming port", "", value=str(prov.imap_port), number=True)
                    form.text("smtp_host", "Outgoing server (SMTP)", "", value=prov.smtp_host or draft.get("smtp_host", ""))
                    form.text("smtp_port", "Outgoing port", "", value=str(prov.smtp_port), number=True)
                    form.switch("starttls", "Encrypt outgoing mail (STARTTLS)",
                                "Leave on unless your provider says otherwise.", prov.smtp_starttls)
            res_holder["res"] = res = kit.result(id="setup-result")
            with kit.actions():
                kit.button("Test", "secondary", on_click=lambda: _run(False), id="setup-test")
                kit.button("Add mailbox", "primary", on_click=lambda: _run(True), id="setup-add")
        kit.tag("Rather look around first? Run  mailforge demo  in a terminal for fictional mail.",
                "p", "dev-group-hint", id="setup-demo-hint").style("margin-top: var(--space-3)")

    def _fields(v: dict[str, Any]) -> dict[str, Any]:
        def num(key: str, default: int) -> int:
            try:
                return int(str(v.get(key) or default))
            except ValueError:
                return 0
        return {"username": str(v.get("user") or "").strip(), "imap_host": str(v.get("host") or "").strip(),
                "imap_port": num("port", 993), "smtp_host": str(v.get("smtp_host") or "").strip(),
                "smtp_port": num("smtp_port", 587), "starttls": bool(v.get("starttls", True))}

    async def _run(add: bool) -> None:
        from ...accounts import AccountError, check_credentials, validate_new_account

        res = res_holder["res"]
        v = await form.values()
        f = _fields(v)
        secret = str(v.get("secret") or "")
        client = ui.context.client
        site = next(iter(settings.sites), "")
        try:
            name = label_for(f["username"], {a.name for a in settings.imap_accounts})
            validate_new_account(settings, name=name, username=f["username"], site_id=site,
                                 imap_host=f["imap_host"], imap_port=f["imap_port"])
            if not secret:
                raise AccountError("Enter the password to check it.")
            if not f["smtp_host"]:
                raise AccountError("Enter the outgoing server.")
        except AccountError as e:
            kit.say(res, str(e), False)
            return
        kit.say(res, f"Checking the login for {f['username']}...", None)
        try:
            await run.io_bound(lambda: check_credentials(
                f["imap_host"], f["imap_port"], f["username"], secret,
                smtp_host=f["smtp_host"], smtp_port=f["smtp_port"], smtp_starttls=f["starttls"]))
        except AccountError as e:
            kit.say(res, f"{str(e).rstrip('.')}. Nothing was saved. Check the address and the app password.", False)
            return
        except Exception as e:  # noqa: BLE001
            log.exception("setup: credential check failed")
            kit.say(res, f"The check failed: {kit.reason_of(e)}. Nothing was saved.", False)
            return
        if not add:
            kit.say(res, f"The login for {f['username']} works. Press Add mailbox to save it.", True)
            return
        try:
            account = await run.io_bound(lambda: add_first_mailbox(
                settings, name=name, username=f["username"], site_id=site, imap_host=f["imap_host"],
                imap_port=f["imap_port"], imap_secret=secret, smtp_host=f["smtp_host"],
                smtp_port=f["smtp_port"], smtp_starttls=f["starttls"]))
        except AccountError as e:
            kit.say(res, f"{str(e).rstrip('.')}. Nothing was saved.", False)
            return
        except Exception as e:  # noqa: BLE001
            log.exception("setup: add mailbox failed")
            kit.say(res, f"Could not add the mailbox: {kit.reason_of(e)}. Nothing was saved.", False)
            return
        form.clear("secret")
        state["account"] = account
        from ...ai.probe import probe_local

        state["probe"] = await run.io_bound(probe_local)
        presend.safe_ui(client, lambda: go("ai"))


# ----------------------------------------------------------------------- 2. AI
def _ai(ctx: Ctx, state: dict[str, Any], go: Any) -> None:
    found = state.get("probe")
    kit.intro("MailForge works fully without an AI: rules sort your mail and nothing is sent to a model. "
              "You can add one now or any time in Settings.")
    if found is not None:
        from urllib.parse import urlsplit

        kit.band("info", f"A model server is running on this computer ({found.model} at "
                         f"{urlsplit(found.base_url).netloc}). Choose Local model to use it; "
                         "your mail text would stay on this computer.", id="setup-probe")
    state["prefill"] = local_prefill(found)
    state["after_save"] = lambda: go("pin")
    with kit.section("Where the AI runs", "No AI is the default.", id="setup-ai"):
        ai_pane.picker(ctx, state, lambda: go("ai"))
    res = kit.result(id="setup-ai-result")

    def cont() -> None:
        if state["sel"] != "none":
            kit.say(res, "Save your choice above first, or choose No AI to go on.", False)
            return
        try:
            choose_no_ai(ctx.settings)
        except Exception as e:  # noqa: BLE001
            kit.say(res, f"Not saved: {kit.reason_of(e)}", False)
            return
        ai_pane._bridge_follows(ctx)
        go("pin")

    with kit.actions():
        kit.button("Continue", "secondary", on_click=cont, id="setup-ai-continue")


# ----------------------------------------------------------------------- 3. PIN
def _pin(ctx: Ctx, state: dict[str, Any], go: Any) -> None:
    from .. import pin_auth

    refuse = pin_skip_refused()
    kit.intro("A PIN keeps other people on this network out of your mail. Use 6 or more digits, or a "
              "password of 8 or more characters.")
    if pin_auth.pin_is_set():
        kit.band("ok", "A PIN or password is already set.", id="setup-pin-set")
    form = Form("setup-pin")
    with kit.section("Sign-in", "Asked for when you open MailForge from a browser that has not signed in.",
                     id="setup-pin-sec"):
        with kit.card():
            form.text("pin", "PIN or password", "", type_="password", placeholder="6 or more digits")
            form.text("pin2", "Again", "", type_="password", placeholder="Type it again")
    res = kit.result(id="setup-pin-result")
    if refuse:
        kit.tag("MailForge is reachable from other computers on this network, so a PIN or password "
                "is required.", "p", "dev-group-hint", id="setup-pin-required")

    async def save() -> None:
        v = await form.values()
        a, b = str(v.get("pin") or ""), str(v.get("pin2") or "")
        if a != b:
            kit.say(res, "The two entries differ.", False)
            return
        try:
            pin_auth.set_secret(a)
        except ValueError as e:
            kit.say(res, str(e), False)
            return
        except Exception as e:  # noqa: BLE001
            kit.say(res, f"Not saved: {kit.reason_of(e)}", False)
            return
        form.clear("pin")
        form.clear("pin2")
        go("done")

    def skip() -> None:
        if pin_skip_refused() and not pin_auth.pin_is_set():
            kit.say(res, "A PIN or password is required here: MailForge is reachable from other "
                         "computers on this network.", False)
            return
        go("done")

    with kit.actions():
        if not refuse:
            kit.button("Skip for now", "secondary", on_click=skip, id="setup-pin-skip")
        kit.button("Set PIN", "primary", on_click=save, id="setup-pin-save")


# ----------------------------------------------------------------------- 4. done
def _done(ctx: Ctx, state: dict[str, Any], go: Any) -> None:
    from ...ai.registry import effective_ai
    from .. import pin_auth
    from .settings.ai import status_line

    acct = state.get("account")
    kit.intro("MailForge is collecting your mail now. Nothing is ever sent without your approval.")
    with kit.card():
        kit.tag(f"Mailbox: {acct.username if acct else 'added'}", "p", id="setup-sum-mailbox")
        kit.tag("AI: " + status_line(effective_ai(ctx.settings))[1], "p", id="setup-sum-ai")
        kit.tag("Sign-in: " + ("PIN or password set." if pin_auth.pin_is_set() else "not set (this computer only)."),
                "p", id="setup-sum-pin")
    with kit.actions():
        ui.link("Open your inbox", "/mail").classes("btn-primary ui-btn ui-btn--primary").props("id=setup-open")
