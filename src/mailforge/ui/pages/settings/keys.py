"""Settings > Passwords and keys: every password and key MailForge needs, by name and status. Never a value."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Callable

from nicegui import run, ui

from .... import credentials as C
from ... import presend
from ... import settings_kit as kit
from ._ctx import Ctx

log = logging.getLogger(__name__)

TITLE = "Passwords and keys"
ICON = "key"
HINT = "Every stored secret, tested or replaced"
INTRO = ("Every password and key MailForge needs, and whether it works. What you type goes to the system keyring "
         "and is never shown again, written to a file or logged.")

_PILL = {"present": "ok", "missing": "bad", "refused": "bad", "locked": "warn", "off": "info"}


def _when(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%d %b, %H:%M")
    except (TypeError, ValueError):
        return ""


def describe(r: C.KeyRow) -> str:
    bits = [r.used_for + "."]
    if r.status == "refused":
        bits.append(f"Refused by the server on {_when(r.last_refused)}: set the new one.")
    elif r.last_ok:
        bits.append(f"Last {'used' if r.id.startswith('agent:') else 'worked'} {_when(r.last_ok)}.")
    bits.append(f"Kept in: {r.where}.")
    if r.note:
        bits.append(r.note)
    return " ".join(bits)


async def _follow(ctx: Ctx, r: C.KeyRow) -> None:
    """The running service uses a changed model key at once, without a restart."""
    apply = getattr(ctx.bridge, "apply_settings", None)
    if r.id.startswith("model:") and callable(apply):
        await run.io_bound(apply, ctx.settings)


def same_password(incoming: C.KeyRow, outgoing: C.KeyRow) -> bool:
    """Whether a mailbox sends with the password it reads with, or has none for sending yet
    (then a new password belongs in both places)."""
    from .... import secrets as S

    if outgoing.status in {"missing", "refused"}:
        return True
    try:
        a = S.get_secret("imap", incoming.id.partition(":")[2])
        b = S.get_secret("smtp", outgoing.id.partition(":")[2])
    except Exception:  # noqa: BLE001 - keyring backends raise many types
        return False
    return a is not None and b is not None and a.get_secret_value() == b.get_secret_value()


def replace_dialog(ctx: Ctx, r: C.KeyRow, done: Callable[[], None], *, also: C.KeyRow | None = None) -> None:
    """Ask for a new value, try it, and only then save it. ``also``: a second key the same
    password may be for (a mailbox's outgoing mail), offered as a tick; both are tried first."""
    store, settings = ctx.store, ctx.settings
    form = kit.Form("newkey")
    with ui.dialog() as dlg, ui.card().classes("bb-card").style("width: min(520px, 94vw); padding: 18px; gap: 12px"):
        ui.label(f"New password for {r.name}" if also is not None else f"New value for {r.name}").classes(
            "text-subtitle1 text-weight-bold")
        ui.label("If your provider uses app passwords, enter one of those. It is tried first; a refused value "
                 "changes nothing.").style("font-size: 13px; color: var(--text-secondary)")
        form.text("value", "Password or key", "", type_="password", stored_secret=r.status not in {"missing", "off"})
        if also is not None:
            form.checks("also", "Where else it is used", {"yes": "Also use it for sending mail"},
                        {"yes"} if same_password(r, also) else set())
        res = kit.result(id="newkey-result")

        async def _save() -> None:
            client = ui.context.client
            v = await form.values()
            value = str(v.get("value") or "").strip()
            form.clear("value")  # the browser does not keep it either
            if not value:
                kit.say(res, "Enter the new value.", False)
                return
            rows = [r] + ([also] if also is not None and v.get("also") else [])
            kit.say(res, "Trying it...", None)
            worked: dict[str, bool] = {}
            try:
                for x in rows:  # every one is tried before any is saved
                    C.editable(store, settings, x.id)
                    try:
                        await run.io_bound(C.check, settings, x.id, value)
                        worked[x.id] = True
                    except C.KeyProblem as e:
                        if not e.untestable:
                            raise C.KeyProblem(f"{e} (outgoing mail)" if x is also else str(e)) from None
                        worked[x.id] = False
                for x in rows:
                    # the keyring may hang on an unlock prompt: never on the page's own loop
                    await run.io_bound(C.write_value, settings, x.id, value)
                    await _follow(ctx, x)
            except C.KeyProblem as e:
                kit.say(res, f"Not saved: {e}", False)
                return
            for x in rows:
                C.record_change(store, settings, x.id, worked=worked[x.id])
            presend.safe_ui(client, dlg.close)
            presend.safe_notify(client, f"{r.name}: saved. " + (
                "It works." if all(worked.values()) else "It could not be tried from here."), type="positive")
            presend.safe_ui(client, done)

        with ui.row().classes("justify-end w-full").style("gap: 8px"):
            ui.button("Cancel", on_click=dlg.close).props("flat no-caps color=none")
            ui.button("Try and save", on_click=_save).props("unelevated no-caps color=primary")
    dlg.on("hide", dlg.delete)
    dlg.open()


def render(ctx: Ctx) -> None:
    store, settings = ctx.store, ctx.settings
    box = ui.element("div").style("display: contents")

    def draw() -> None:
        box.clear()
        with box:
            rows = C.inventory(store, settings)
            bad = [r for r in rows if r.status in {"missing", "refused"} and not r.id.startswith("agent:")]
            locked = [r for r in rows if r.status == "locked"]
            if locked:
                kit.band("warn", "The system password store does not answer. Sign in to the desktop once to unlock "
                                 "it; MailForge looks again every half minute.")
            elif bad:
                kit.band("bad", "Needs you: " + ", ".join(
                    f"{r.name} ({C.STATUS_WORDS[r.status].lower()})" for r in bad) + ".")
            else:
                kit.band("ok", "Every key MailForge needs is saved.")
            own = [r for r in rows if not r.id.startswith("agent:")]
            agents = [r for r in rows if r.id.startswith("agent:")]
            with kit.section("Mail and AI", "Replace tries the new value first and saves it only if it works. "
                             "The same from a terminal: mailforge keys.", id="keys-list"):
                if not own:
                    kit.empty("No keys yet", "Add a mailbox first.")
                with kit.card():
                    for r in own:
                        _line(r)
            if agents:
                with kit.section("Agent keys", "MailForge issues these and keeps only a fingerprint. Rotate or stop "
                                 "one on the agent's page.", id="keys-agents"):
                    with kit.card():
                        for r in agents:
                            _line(r)

    def _line(r: C.KeyRow) -> None:
        cid = "key-" + "".join(ch if ch.isalnum() else "-" for ch in r.id)
        with kit.row(r.name, describe(r), id=cid,
                     badges=((_PILL[r.status], C.STATUS_WORDS[r.status]),)):
            if r.id.startswith("agent:"):
                kit.link_button("Manage", f"/settings/agents/agent/{r.id.partition(':')[2]}", label=f"Manage {r.name}")
                return
            if r.testable and r.status not in {"missing", "off"}:
                kit.button("Test", "secondary", on_click=lambda _e=None, x=r: _test(x))
            if r.editable:
                kit.button("Set" if r.status in {"missing", "off"} else "Replace", "secondary",
                           on_click=lambda _e=None, x=r: replace_dialog(ctx, x, draw))
                if r.status not in {"missing", "off"}:
                    kit.button("Remove", "danger", on_click=lambda _e=None, x=r: _remove(x))

    async def _test(r: C.KeyRow) -> None:
        client = ui.context.client
        presend.safe_notify(client, f"Testing {r.name}...", type="info", timeout=2500)
        try:
            await run.io_bound(C.check, settings, r.id)
        except C.KeyProblem as e:
            if e.refused:
                C.note(store, r.id, False)
            presend.safe_notify(client, f"{r.name}: {e}", type="warning" if e.untestable else "negative",
                                timeout=9000)
        else:
            C.note(store, r.id, True)
            presend.safe_notify(client, f"{r.name} works.", type="positive")
        presend.safe_ui(client, draw)

    def _remove(r: C.KeyRow) -> None:
        with ui.dialog() as dlg, ui.card().classes("bb-card").style("width: min(460px, 94vw)"):
            ui.label(f"Remove {r.name}?").classes("text-subtitle1 text-weight-bold")
            ui.label("MailForge forgets it, and what needs it stops working until you set a new one. The mailbox and "
                     "its mail stay.").style("font-size: 13px; color: var(--text-secondary)")

            async def _go() -> None:
                client = ui.context.client
                dlg.close()
                try:
                    C.editable(store, settings, r.id)
                    await run.io_bound(C.write_value, settings, r.id, None)
                    await _follow(ctx, r)
                except C.KeyProblem as e:
                    presend.safe_notify(client, f"Not removed: {e}", type="negative", timeout=9000)
                    return
                C.record_change(store, settings, r.id, worked=False, removed=True)
                presend.safe_notify(client, f"Removed {r.name}.", type="positive")
                presend.safe_ui(client, draw)

            with ui.row().classes("justify-end w-full").style("gap: 8px"):
                ui.button("Cancel", on_click=dlg.close).props("flat no-caps")
                ui.button("Remove", on_click=_go).props("unelevated no-caps color=negative")
        dlg.on("hide", dlg.delete)
        dlg.open()

    draw()
