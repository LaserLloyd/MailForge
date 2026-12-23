"""Settings > Mailboxes: the inboxes MailForge reads, how to add one, the outgoing server."""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

from nicegui import run, ui

from ....db.store import DEFAULT_SITE_ID
from ... import presend
from ... import settings_kit as kit
from ._ctx import Ctx

log = logging.getLogger(__name__)

TITLE = "Mailboxes"
ICON = "mail"
INTRO = "The inboxes MailForge collects mail from, and the server it would send through."


def _has_credential(account: Any) -> bool:
    """Whether both keyring entries this mailbox needs exist (never the value)."""
    try:
        from ....secrets import credential_state

        # "locked" is not "missing": the Keys page says which it is.
        return "missing" not in (credential_state("imap", account.name),
                                 credential_state("smtp", account.username))
    except Exception as e:  # noqa: BLE001 - keyring backend may be unavailable
        log.warning("could not check credential presence for %s: %s", account.name, e)
        return True  # unknown: do not cry wolf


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
    else:
        kit.band("ok", f"{len(accounts)} mailbox{'es' if len(accounts) != 1 else ''} connected.")
    ctx.restart_band = kit.band(
        "warn", "Restart MailForge for this change to take effect.", hidden=True)

    with kit.section("Your mailboxes", "Each mailbox keeps its own signature. Passwords live in the "
                                        "system keyring and are never shown.", id="mailboxes-list"):
        if not accounts:
            kit.empty("No mailbox yet", "Add your first mailbox in the next section.")
        for acct in accounts:
            _mailbox_card(ctx, acct, sites, default_site)

    _add_form(ctx, sites, default_site)
    _smtp(ctx)
    _sites(settings)


def _mailbox_card(ctx: Ctx, acct: Any, sites: dict[str, str], default_site: str) -> None:
    settings = ctx.settings
    key = f"mb-{acct.name}".replace(" ", "-")
    with kit.card():
        with kit.row(acct.username or acct.name, f"Label: {acct.name}", id=key,
                     badges=(() if _has_credential(acct) else (("bad", "No password saved"),))):
            ui.link("Password", "/settings/keys").classes("btn-secondary")
            kit.button("Remove", "danger", on_click=lambda _e=None, a=acct: _confirm_remove(ctx, a))

        def set_sig(v: str, a: Any = acct) -> None:
            old = a.signature
            kit.persist(settings, lambda: setattr(a, "signature", v.strip()),
                        lambda: setattr(a, "signature", old))

        kit.textarea_row("Signature", "Added under mail sent from this mailbox. Leave empty to use "
                         "the shared signature (Drafting).", id=f"{key}-sig",
                         value=getattr(acct, "signature", "") or "", on_save=set_sig, rows=3)
        with kit.more("adv", "Advanced: server and site", "Host, port, username and site."):
            with kit.card():
                _acct_rows(ctx, acct, key, sites, default_site)


def _acct_rows(ctx: Ctx, acct: Any, key: str, sites: dict[str, str], default_site: str) -> None:
    settings = ctx.settings

    def setter(attr: str, cast=lambda v: v):
        def _set(v: Any, a: Any = acct) -> None:
            old = getattr(a, attr)
            kit.persist(settings, lambda: setattr(a, attr, cast(v)), lambda: setattr(a, attr, old))
        return _set

    def non_empty(v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("this cannot be empty")
        return v

    kit.text_row("Server (IMAP host)", "The address of the incoming mail server.", id=f"{key}-host",
                 value=acct.host, on_save=setter("host", non_empty), restart=True, ctx=ctx)
    kit.number_row("Port", "Usually 993.", id=f"{key}-port", value=acct.port, minimum=1, maximum=65535,
                   on_save=setter("port", int), restart=True, ctx=ctx)
    kit.text_row("Username", "What the server knows you as, usually the address.", id=f"{key}-user",
                 value=acct.username, on_save=setter("username", non_empty), restart=True, ctx=ctx)
    seen = auth_servers_seen(ctx.store, acct.name)
    if seen or acct.auth_server:
        options = {"": "Not set: the topmost header is believed"}
        options.update({name: f"{name} ({n} of your last mails)" for name, n in seen})
        options.setdefault(acct.auth_server, acct.auth_server)
        kit.select_row("Your provider's checking server",
                       "Providers write their name in front of the sender checks (SPF, DKIM, DMARC). Pick the one "
                       "that is on nearly all your mail; then nobody else can vouch for a sender.",
                       id=f"{key}-authserv", options=options, value=acct.auth_server,
                       on_save=setter("auth_server"), restart=True, ctx=ctx)
    if len(sites) > 1:
        kit.select_row("Site", "Which site this mailbox belongs to.", id=f"{key}-site", options=sites,
                       value=getattr(acct, "site_id", default_site), on_save=setter("site_id"),
                       restart=True, ctx=ctx)


def _add_form(ctx: Ctx, sites: dict[str, str], default_site: str) -> None:
    settings = ctx.settings
    form = kit.Form("add")
    result_holder: dict[str, Any] = {}

    with kit.section("Add a mailbox", "The password goes straight to the system keyring. Test first: "
                                      "nothing is written until you add it.", id="mailboxes-add"):
        with kit.card():
            form.text("name", "Label", "A short name, for example support.", placeholder="support")
            form.text("user", "Email address", "", placeholder="you@example.com")
            form.text("host", "Server (IMAP host)", "", value="imap.example.com")
            form.text("port", "Port", "", value="993", number=True)
            form.text("secret", "Password or token", "Typed here, sent to the keyring, never shown again.",
                      type_="password", stored_secret=False)
            if len(sites) > 1:
                form.select("site", "Site", "", sites, default_site)
            form.select("auth", "Sign-in method", "", {"password": "Password", "xoauth2": "OAuth2 token"},
                        "password")
        with kit.more("adv", "Advanced: send through a different server",
                      "Leave empty to use the shared outgoing server."):
            with kit.card():
                form.text("smtp_host", "Outgoing server (SMTP host)", "", value="")
                form.text("smtp_port", "Outgoing port", "", value="587", number=True)
        res = kit.result(id="add-result")
        result_holder["res"] = res
        with kit.actions():
            kit.button("Test connection", "secondary", on_click=lambda: _test())
            kit.button("Add mailbox", "primary", on_click=lambda: _add())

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

    async def _add() -> None:
        from ....accounts import AccountError, add_account

        res = result_holder["res"]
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
            kit.say(res, str(e), False)
            return
        except Exception as e:  # noqa: BLE001
            log.exception("add mailbox failed")
            kit.say(res, f"Could not add the mailbox: {kit.reason_of(e)}", False)
            return
        form.clear("secret")
        presend.safe_notify(client, f"Added {account.username}. MailForge starts collecting its "
                                    "mail the next time you open the inbox.", type="positive", timeout=10000)
        presend.safe_ui(client, ui.navigate.reload)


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
    settings = ctx.settings
    smtp = getattr(settings, "smtp", None)
    with kit.section("Outgoing mail server", "Used when you approve a message to send. MailForge never "
                                             "sends by itself.", id="mailboxes-smtp"):
        if smtp is None:
            kit.empty("No outgoing server", "Run mailforge setup-wizard to add one.")
            return

        def setter(attr: str, cast=lambda v: v):
            def _set(v: Any) -> None:
                old = getattr(smtp, attr)
                kit.persist(settings, lambda: setattr(smtp, attr, cast(v)), lambda: setattr(smtp, attr, old))
            return _set

        def non_empty(v: str) -> str:
            v = (v or "").strip()
            if not v:
                raise ValueError("this cannot be empty")
            return v

        with kit.card():
            kit.text_row("Server (SMTP host)", "", id="smtp-host", value=smtp.host,
                         on_save=setter("host", non_empty), restart=True, ctx=ctx)
            kit.number_row("Port", "Usually 587.", id="smtp-port", value=smtp.port, minimum=1,
                           maximum=65535, on_save=setter("port", int), restart=True, ctx=ctx)
            kit.text_row("Username", "", id="smtp-user", value=smtp.username,
                         on_save=setter("username", non_empty), restart=True, ctx=ctx)
            kit.switch_row("Use STARTTLS", "Encrypts the connection after it opens. Leave on unless "
                           "your provider says otherwise.", id="smtp-starttls", value=bool(smtp.starttls),
                           on_change=lambda v: setter("starttls", bool)(v), restart=True, ctx=ctx)


def _sites(settings: Any) -> None:
    sites_map = getattr(settings, "sites", None) or {}
    with kit.section("Sites", "Add a site with a [sites.<id>] entry in the config file, then pick it "
                              "when you add a mailbox.", id="mailboxes-sites"):
        if not sites_map:
            kit.empty("No sites configured")
            return
        with kit.card():
            for sid, cfg in sites_map.items():
                guidance = (getattr(cfg, "guidance", "") or "").strip()
                snippet = guidance if len(guidance) <= 140 else guidance[:137] + "..."
                with kit.row(getattr(cfg, "name", sid), snippet, id=f"site-{sid}",
                             badges=(("info", sid),)):
                    pass
