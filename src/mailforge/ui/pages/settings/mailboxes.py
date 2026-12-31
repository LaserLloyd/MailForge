"""Settings > Mailboxes: the inboxes MailForge reads, how to add one, the outgoing server."""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any, Callable

from nicegui import run, ui

from .... import credentials as C
from .... import signatures as S
from ....config import Signature
from ....db.store import DEFAULT_SITE_ID
from ... import presend
from ... import settings_kit as kit
from . import keys
from ._ctx import Ctx

log = logging.getLogger(__name__)

TITLE = "Mailboxes"
ICON = "mail"
HINT = "Passwords, signatures, mail servers"
INTRO = "The inboxes MailForge reads, and the server it would send through."
RESTART_NOTE = "Saved. Restart MailForge to use the new server details."


def auth_servers_seen(store: Any, account: str, last: int = 300) -> list[tuple[str, int]]:
    """Server names in the sender checks of this mailbox's latest mail, most frequent first."""
    from collections import Counter

    from ....mail import header_facts

    rows = store.conn.execute(
        "SELECT m.header_meta FROM messages m JOIN accounts a ON a.id=m.account_id WHERE a.name=? "
        "AND m.header_meta IS NOT NULL ORDER BY m.id DESC LIMIT ?", (account, int(last))).fetchall()
    names = Counter(str(header_facts.loads(r["header_meta"]).get("auth_serv") or "") for r in rows)
    names.pop("", None)
    return names.most_common(5)


def _site_options(settings: Any) -> dict[str, str]:
    return {sid: getattr(cfg, "name", sid) for sid, cfg in (getattr(settings, "sites", None) or {}).items()}


def render(ctx: Ctx) -> None:
    settings = ctx.settings
    sites = _site_options(settings)
    default_site = next(iter(sites), DEFAULT_SITE_ID)
    accounts = list(getattr(settings, "imap_accounts", []) or [])

    # Coverage comes from config, not the accounts table: config.toml is what the service
    # starts listeners from, and a removed mailbox's history stays in the database.
    covered = {str(getattr(a, "site_id", "") or "").lower() for a in accounts}
    uncovered = [label for sid, label in sites.items() if sid not in covered]
    if uncovered and len(sites) > 1:
        kit.band("bad", f"No inbox is collected for: {', '.join(uncovered)}. Mail to "
                        f"{'these sites is' if len(uncovered) > 1 else 'this site is'} not being read. "
                        "Add a mailbox below.")
    elif not accounts:
        kit.band("bad", "No mailbox is connected yet. Add one below.")
    saved = {r.id: r for r in C.inventory(ctx.store, settings)} if accounts else {}
    with kit.section("Your mailboxes", "", id="mailboxes-list"):
        if not accounts:
            kit.empty("No mailbox yet", "Add your first mailbox below.")
        for acct in accounts:
            _mailbox_card(ctx, acct, sites, default_site, saved)

    _add_form(ctx, sites, default_site, open=not accounts)
    _smtp(ctx)
    _sites(settings)


def non_empty(v: str) -> str:
    v = (v or "").strip()
    if not v:
        raise ValueError("this cannot be empty")
    return v


def _save_together(settings: Any, target: Any, values: dict[str, Any]) -> None:
    """Store the changed values of one mail server in one go, or none of them."""
    old = {k: getattr(target, k) for k in values}

    def put(vals: dict[str, Any]) -> None:
        for k, v in vals.items():
            setattr(target, k, v)

    kit.persist(settings, lambda: put(values), lambda: put(old))


def _saved_password(kind: str, account: str) -> str:
    from .... import secrets as S

    got = S.get_secret(kind, account)
    if got is None:
        raise ValueError("the password store is locked" if S.store_locked(kind, account)
                         else "no password is saved for this yet: set one first")
    return got.get_secret_value()


def _mailbox_card(ctx: Ctx, acct: Any, sites: dict[str, str], default_site: str, saved: dict[str, Any]) -> None:
    settings = ctx.settings
    key = f"mb-{acct.name}".replace(" ", "-")
    with kit.card():
        with kit.row(acct.username or acct.name, f"Called {acct.name} in your lists.", id=key):
            kit.button("Remove", "danger", on_click=lambda _e=None, a=acct: _confirm_remove(ctx, a))
        _password_row(ctx, acct, key, saved)

        def set_sig(v: str, a: Any = acct) -> None:
            old = a.signature
            kit.persist(settings, lambda: setattr(a, "signature", v.strip()),
                        lambda: setattr(a, "signature", old))
            show_defaults()

        kit.textarea_row("Signature", "Added under mail sent from this mailbox. Leave empty to use "
                         "the shared signature (Writing replies).", id=f"{key}-sig",
                         value=getattr(acct, "signature", "") or "", on_save=set_sig, rows=3)
        show_defaults = _more_signatures(ctx, acct, key)
        names = "Server, port, username, checking server" + (", site" if len(sites) > 1 else "")
        with kit.more("adv", "Incoming mail server", names, id=f"{key}-server"):
            _server_group(ctx, acct, key, sites, default_site)


def _more_signatures(ctx: Ctx, acct: Any, key: str) -> Callable[[], None]:
    """Further signatures by name, and which one new mail and replies start with. In the editor
    each mail can take another one. Returns what draws the two defaults again."""
    settings = ctx.settings

    def change(sig: Any, field: str, value: str, **defaults: str) -> None:
        old, before = getattr(sig, field), {f: getattr(acct, f) for f in defaults}

        def put(text: str, names: dict[str, str]) -> None:
            setattr(sig, field, text)
            for f, name in names.items():
                setattr(acct, f, name)

        kit.persist(settings, lambda: put(value, defaults), lambda: put(old, before))
        defaults_rows.refresh()

    def rename(sig: Any, name: str) -> None:
        name = " ".join(name.split())
        taken = {S.STANDARD.lower(), S.NONE.lower(), *(s.name.lower() for s in acct.signatures if s is not sig)}
        if not name:
            raise ValueError("give it a name")
        if name.lower() in taken:
            raise ValueError(f"there is a signature called {name} already")
        change(sig, "name", name,
               **{f: name for f in ("signature_new", "signature_reply") if getattr(acct, f) == sig.name})
        # Only the heading: drawing the rows again would take the field the owner went to next.
        fold = json.dumps(f"{key}-sig{next(i for i, s in enumerate(acct.signatures) if s is sig)}")
        ui.run_javascript(f"document.getElementById({fold}).querySelector('summary span').textContent={json.dumps(name)}")

    def remove(sig: Any) -> None:
        at = next(i for i, s in enumerate(acct.signatures) if s is sig)
        defaults = [f for f in ("signature_new", "signature_reply") if getattr(acct, f) == sig.name]
        client = ui.context.client  # before the refresh takes this row away
        _save_together(settings, acct, {
            "signatures": [s for s in acct.signatures if s is not sig],
            **{f: "" for f in defaults}})
        redraw()

        def undo() -> None:
            # Into the list as it is by then: one added meanwhile stays.
            _save_together(settings, acct, {
                "signatures": [*acct.signatures[:at], sig, *acct.signatures[at:]],
                **{f: sig.name for f in defaults}})
            redraw()

        kit.undo_note(client, f"Signature {sig.name} removed.", undo)

    def add() -> None:
        n, names = 2, {s.name for s in acct.signatures}
        while f"Signature {n}" in names:
            n += 1
        _save_together(settings, acct, {"signatures": [*acct.signatures, Signature(name=f"Signature {n}")]})
        redraw()

    def redraw() -> None:
        signature_rows.refresh()
        defaults_rows.refresh()

    @ui.refreshable
    def signature_rows() -> None:
        for i, sig in enumerate(acct.signatures):
            with kit.more("sub", sig.name, " · ".join(sig.text.split("\n"))[:80], open=not sig.text,
                          id=f"{key}-sig{i}"):
                kit.text_row("Name", "What the editor calls it.", id=f"{key}-sig{i}-name", value=sig.name,
                             on_save=lambda v, s=sig: rename(s, v))
                kit.textarea_row("Text", "", id=f"{key}-sig{i}-text", value=sig.text, rows=3,
                                 on_save=lambda v, s=sig: change(s, "text", v.strip()))
                with kit.row("Remove this signature", "Mail you already wrote keeps it.", id=f"{key}-sig{i}-remove"):
                    kit.button("Remove", "danger", on_click=lambda _e=None, s=sig: remove(s))
        with kit.row("More signatures", "For example a short one, or one in another language. You pick one for "
                     "each mail in the editor.", id=f"{key}-sig-add"):
            kit.button("Add signature", "secondary", on_click=lambda _e=None: add())

    @ui.refreshable
    def defaults_rows() -> None:
        found = S.choices(settings, acct.name)
        if not found:
            return
        usual = "No signature" if S.STANDARD not in found else S.STANDARD
        rest = {n: n for n in found if n != S.STANDARD}
        without = {S.NONE: "No signature"} if S.STANDARD in found else {}
        for field, label, hint, options in (
            ("signature_new", "New mail starts with", "", {"": usual, **rest, **without}),
            ("signature_reply", "Replies and forwards start with", "",
             {"": "The same as new mail", **{n: n for n in found}, S.NONE: "No signature"}),
        ):
            value = getattr(acct, field)
            kit.select_row(label, hint, id=f"{key}-{field.replace('_', '-')}", options=options,
                           value=value if value in options else "",
                           on_save=lambda v, f=field: _save_together(settings, acct, {f: v}))

    with ui.element("div").classes("mf-sigs"):
        signature_rows()
    with ui.element("div").classes("mf-sigs"):
        defaults_rows()
    return defaults_rows.refresh


def _password_row(ctx: Ctx, acct: Any, key: str, saved: dict[str, Any]) -> None:
    """The mailbox's own password, changed here. The same keys are listed under Passwords and keys."""
    incoming, outgoing = saved.get(f"imap:{acct.name}"), saved.get(f"smtp:{acct.username}")
    if incoming is None:
        return
    mine = [r for r in (incoming, outgoing) if r is not None]
    # the worst of the two is what the owner needs to know; "locked" is not "missing"
    worst = next((r for st in ("refused", "missing", "locked") for r in mine if r.status == st), incoming)
    hint = "Kept in the system keyring and never shown."
    if worst.status in {"refused", "missing"}:
        which = "sending" if worst is outgoing else "reading"
        hint = (f"The mail server refused it for {which} mail. Set the new one." if worst.status == "refused"
                else f"None is saved for {which} mail yet.")
    with kit.row("Password", hint, id=f"{key}-password",
                 badges=((keys._PILL[worst.status], C.STATUS_WORDS[worst.status]),)):
        kit.button("Set password" if worst.status == "missing" else "Change password", "secondary",
                   on_click=lambda: keys.replace_dialog(ctx, incoming, ui.navigate.reload, also=outgoing))


def _server_group(ctx: Ctx, acct: Any, key: str, sites: dict[str, str], default_site: str) -> None:
    from ....accounts import test_imap_login

    settings = ctx.settings
    attrs = {"host": "host", "port": "port", "user": "username", "authserv": "auth_server", "site": "site_id"}

    def save(values: dict[str, Any]) -> None:
        _save_together(settings, acct, {attrs[k]: v for k, v in values.items()})

    def try_it(v: dict[str, Any]) -> str:
        test_imap_login(v["host"], v["port"], v["user"], _saved_password("imap", acct.name), acct.auth_method)
        return f"It works: {v['host']} accepted {v['user']}."

    group = kit.SaveGroup(key, bar=ctx.bar, on_save=save, on_test=try_it, restart_note=RESTART_NOTE)
    with kit.card():
        group.text("host", "Incoming mail server", "Its address (IMAP), for example imap.example.com.",
                   value=acct.host, check=non_empty)
        group.number("port", "Port", "Usually 993.", value=acct.port, minimum=1, maximum=65535)
        group.text("user", "Username", "What the server knows you as, usually the address.",
                   value=acct.username, check=non_empty)
        seen = auth_servers_seen(ctx.store, acct.name)
        if seen or acct.auth_server:
            options = {"": "Not set: the topmost header is believed"}
            options.update({name: f"{name} ({n} of your last mails)" for name, n in seen})
            options.setdefault(acct.auth_server, acct.auth_server)
            group.select("authserv", "Your provider's checking server",
                         "Providers write their name in front of the sender checks (SPF, DKIM, DMARC). Pick the "
                         "one that is on nearly all your mail; then nobody else can vouch for a sender.",
                         options=options, value=acct.auth_server)
        if len(sites) > 1:
            group.select("site", "Site", "Which site this mailbox belongs to.", options=sites,
                         value=getattr(acct, "site_id", default_site))
    group.footer()


def _add_form(ctx: Ctx, sites: dict[str, str], default_site: str, *, open: bool = False) -> None:
    settings = ctx.settings
    form = kit.Form("add", on_change=ctx.bar.draw)
    result_holder: dict[str, Any] = {}

    with kit.section("Add a mailbox" if open else "", "", id="mailboxes-add"):
        with kit.add_panel("Add mailbox", id="add", focus="add-name-c", open=open) as cancel:
            with kit.card():
                if not open:
                    kit.tag("Add a mailbox", "h3", "mf-card-title")
                form.text("name", "Label", "A short name, for example support.", placeholder="support")
                form.text("user", "Email address", "", placeholder="you@example.com")
                form.text("host", "Incoming mail server", "Its address (IMAP).", value="imap.example.com")
                form.text("port", "Port", "Usually 993.", value="993", number=True)
                form.text("secret", "Password or token", "Goes straight to the system keyring and is never shown "
                          "again.", type_="password", stored_secret=False)
                if len(sites) > 1:
                    form.select("site", "Site", "", sites, default_site)
                form.select("auth", "Sign-in method", "", {"password": "Password", "xoauth2": "OAuth2 token"},
                            "password")
            with kit.more("adv", "Send through a different server", "Outgoing mail server and its port. Leave "
                          "empty to use the shared one."):
                with kit.card():
                    form.text("smtp_host", "Outgoing mail server", "Its address (SMTP).", value="")
                    form.text("smtp_port", "Outgoing port", "Usually 587.", value="587", number=True)
            res = kit.result(id="add-result")
            result_holder["res"] = res
            kit.tag("Test it first: nothing is stored until you add it.", "p", "set-note")
            with kit.actions():
                kit.button("Test connection", "secondary", on_click=lambda: _test(), id="add-test")
                cancel()
    ctx.bar.add("add", kit.FormPart(form, on_save=lambda: _add(), save_label="Add mailbox",
                                    on_discard=lambda: (kit.say(result_holder["res"], ""), cancel.close()),
                                    on_draw=cancel.waiting))

    def _fields(v: dict[str, Any]) -> dict[str, Any]:
        try:
            port = int(str(v.get("port") or "993"))
        except ValueError:
            port = 0
        return {
            "name": str(v.get("name") or "").strip(), "username": str(v.get("user") or "").strip(),
            "site_id": str(v.get("site") or default_site), "imap_host": str(v.get("host") or "").strip(),
            "imap_port": port, "auth_method": str(v.get("auth") or "password"),
        }

    async def _test() -> None:
        from ....accounts import AccountError, test_imap_login, validate_new_account

        res = result_holder["res"]
        v = await form.values()
        try:
            fields = validate_new_account(settings, **_fields(v))
            secret = str(v.get("secret") or "")
            if not secret:
                raise AccountError("Enter the password to test.")
        except AccountError as e:
            kit.say(res, str(e), False)
            return
        kit.say(res, f"Testing the login for {fields['username']}...", None)
        try:
            await run.io_bound(test_imap_login, fields["imap_host"], fields["imap_port"],
                               fields["username"], secret, fields["auth_method"])
        except AccountError as e:
            kit.say(res, str(e), False)
            return
        except Exception as e:  # noqa: BLE001
            log.exception("mailbox test failed")
            kit.say(res, f"Test failed: {kit.reason_of(e)}", False)
            return
        kit.say(res, f"The login for {fields['username']} works.", True)

    async def _add() -> str | None:
        from ....accounts import AccountError, add_account
        v = await form.values()
        secret = str(v.get("secret") or "")
        client = ui.context.client
        try:
            fields = _fields(v)
            try:
                smtp_port = int(str(v.get("smtp_port") or "587"))
            except ValueError:
                smtp_port = 587
            account = await run.io_bound(lambda: add_account(
                settings, imap_secret=secret, smtp_host=str(v.get("smtp_host") or "").strip(),
                smtp_port=smtp_port, **fields))
        except AccountError as e:
            return str(e)
        except Exception as e:  # noqa: BLE001
            log.exception("add mailbox failed")
            return f"Could not add the mailbox: {kit.reason_of(e)}"
        form.reset()  # the mailbox exists now: nothing waits, so the reload asks nothing
        ctx.bar.draw()
        presend.safe_notify(client, f"Added {account.username}. MailForge starts collecting its "
                                    "mail the next time you open the inbox.", type="positive", timeout=10000)
        presend.safe_ui(client, ui.navigate.reload)
        return None


def _confirm_remove(ctx: Ctx, account: Any) -> None:
    with ui.dialog() as dialog, ui.card().classes("bb-card"):
        ui.label(f"Remove {account.username}?").classes("text-subtitle1 text-weight-bold")
        ui.label("MailForge stops reading this mailbox and forgets its password. Mail already "
                 "collected is kept, so adding the mailbox again brings its history back.").style(
            "font-size: 12px; max-width: 380px")
        with ui.row().classes("justify-end w-full q-gutter-sm"):
            ui.button("Cancel", on_click=dialog.close).props("flat")
            ui.button("Remove mailbox", on_click=lambda: _do_remove(ctx, account, dialog)).props(
                "color=negative")
    dialog.open()


def _do_remove(ctx: Ctx, account: Any, dialog: Any) -> None:
    from ....accounts import AccountError, remove_account

    try:
        remove_account(ctx.settings, account.name)
        from ....agents.store import drop_mailbox_grants

        try:
            drop_mailbox_grants(ctx.store, account.name)
        except sqlite3.Error as e:
            ui.notify(f"{account.username} was removed, but its agent grants could not be "
                      f"cleared ({e.__class__.__name__}). Run `mailforge agents revoke-grant` "
                      "for each agent.", type="warning", timeout=12000)
    except AccountError as e:
        ui.notify(str(e), type="negative", timeout=10000)
        return
    finally:
        dialog.close()
    ui.notify(f"Removed {account.username}. Restart MailForge to stop its listener.",
              type="positive", timeout=8000)
    ui.navigate.reload()


def _smtp(ctx: Ctx) -> None:
    from ....accounts import test_smtp_login

    settings = ctx.settings
    smtp = getattr(settings, "smtp", None)
    with kit.more("adv", "Outgoing mail server", "Server, port, username, encryption", id="mailboxes-smtp"):
        kit.tag("Used when you approve a mail to send. MailForge never sends by itself.", "p", "set-note")
        if smtp is None:
            kit.empty("No outgoing server", "Run mailforge setup-wizard to add one.")
            return
        attrs = {"host": "host", "port": "port", "user": "username", "starttls": "starttls"}

        def save(values: dict[str, Any]) -> None:
            _save_together(settings, smtp, {attrs[k]: v for k, v in values.items()})

        def try_it(v: dict[str, Any]) -> str:
            test_smtp_login(v["host"], v["port"], v["user"], _saved_password("smtp", v["user"]), v["starttls"])
            return f"It works: {v['host']} accepted {v['user']}. No mail was sent."

        group = kit.SaveGroup("smtp", bar=ctx.bar, on_save=save, on_test=try_it, restart_note=RESTART_NOTE)
        with kit.card():
            group.text("host", "Outgoing mail server", "Its address (SMTP), for example smtp.example.com.",
                       value=smtp.host, check=non_empty)
            group.number("port", "Port", "Usually 587.", value=smtp.port, minimum=1, maximum=65535)
            group.text("user", "Username", "What the server knows you as, usually the address.",
                       value=smtp.username, check=non_empty)
            group.switch("starttls", "Encrypt the connection (STARTTLS)", "Leave on unless your provider says "
                         "otherwise.", value=bool(smtp.starttls))
        group.footer()


def _sites(settings: Any) -> None:
    sites_map = getattr(settings, "sites", None) or {}
    with kit.more("adv", "Sites", "What each site is about. Set in the config file.", id="mailboxes-sites"):
        if not sites_map:
            kit.empty("No sites configured", "Add a [sites.<id>] entry in the config file.")
            return
        with kit.facts():
            for sid, cfg in sites_map.items():
                guidance = (getattr(cfg, "guidance", "") or "").strip()
                snippet = guidance if len(guidance) <= 140 else guidance[:137] + "..."
                kit.fact(getattr(cfg, "name", sid), sid, id=f"site-{sid}", hint=snippet)
        kit.tag("Add a site with a [sites.<id>] entry in the config file, then pick it when you add a mailbox.",
                "p", "set-note")
