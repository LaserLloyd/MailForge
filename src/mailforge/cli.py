"""Command-line interface (Typer) — build spec §2.

Subcommands: setup-wizard, serve, ingest, service {install,start,stop},
redteam, audit-verify, version. The wizard is the user-friendly entrypoint
the spec calls for: it walks the user through accounts, stores creds in the
keyring, writes the TOML config, and initialises the DB.
"""

from __future__ import annotations

import getpass
import logging
import os
import sys
from typing import Any

import typer

from . import __version__
from .db.store import DEFAULT_SITE_ID

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="MailForge — local-LLM email triage & auto-draft (no auto-send).",
)
service_app = typer.Typer(no_args_is_help=True, help="Install/manage the background service.")
app.add_typer(service_app, name="service")
unlock_app = typer.Typer(
    no_args_is_help=True,
    help="Encrypted credential store: status, and reset when its password is lost.",
)
app.add_typer(unlock_app, name="unlock")
token_app = typer.Typer(
    no_args_is_help=True,
    help="Web UI access: show the launcher URL, or rotate the keys (signs every browser out at the next restart).",
)
app.add_typer(token_app, name="token")
ui_pin_app = typer.Typer(
    no_args_is_help=True,
    help="Web UI sign-in: set, clear or check the PIN/password (stored only as a salted hash).",
)
app.add_typer(ui_pin_app, name="ui-pin")
users_app = typer.Typer(
    no_args_is_help=True,
    help=(
        "Mailbox logins, with the verbs every forge uses: list | add | passwd | delete. "
        "MailForge has no separate web-UI user; UI access is the launcher key, see 'token'."
    ),
)
app.add_typer(users_app, name="users")
from .agents.cli import agents_app  # noqa: E402

app.add_typer(agents_app, name="agents")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("mailforge")


def disable_orjson() -> None:
    """Make NiceGUI use its built-in json wrapper instead of orjson.

    orjson has open memory-safety advisories without a fixed release
    (GHSA-x24x-6cph-g679, GHSA-gxwc-9pfr-x84p). A wheel install does not read
    ``[tool.uv]`` overrides, so the running program hides the optional module
    before NiceGUI is imported. Remove once both advisories have fixed releases.
    """
    sys.modules.setdefault("orjson", None)


def _announce() -> None:
    """Say, on stderr, which config/data directories this command is acting on."""
    from .recovery import acting_on_line

    typer.secho(acting_on_line(), err=True, fg="bright_black")


def _restart_hint(purpose: str) -> str:
    """The restart instruction that fits where the command runs."""
    from .recovery import service_kind

    kind = service_kind()
    if kind == "docker":
        return f"Run 'docker compose restart app' (on the Docker host) {purpose}."
    if kind == "systemd":
        return f"Restart the service ('systemctl --user restart mailforge') {purpose}."
    return f"Stop and start 'mailforge serve' {purpose}."


def _read_password(password_stdin: bool, password_env: str | None, prompt: str) -> str:
    """The secret from stdin (first line) or a named environment variable, never argv.

    With neither flag the secret is prompted for (hidden). Exit code 2 on misuse.
    """
    if password_stdin and password_env:
        typer.secho("Use --password-stdin OR --password-env, not both.", fg="red", err=True)
        raise typer.Exit(code=2)
    if password_env:
        value = os.environ.get(password_env, "")
        if not value:
            typer.secho(f"Environment variable {password_env} is empty or not set.", fg="red", err=True)
            raise typer.Exit(code=2)
        return value
    if password_stdin:
        value = sys.stdin.read().split("\n")[0].rstrip("\r")
        if not value:
            typer.secho("No password received on stdin.", fg="red", err=True)
            raise typer.Exit(code=2)
        return value
    return getpass.getpass(prompt)


def _read_stdin_secrets() -> tuple[str, str | None]:
    """IMAP secret (line 1) and optional SMTP secret (line 2) from stdin, CR-trimmed."""
    lines = sys.stdin.read().split("\n")
    imap = lines[0].rstrip("\r")
    smtp = lines[1].rstrip("\r") if len(lines) > 1 and lines[1].strip() else None
    return imap, smtp


def _infer_site(username: str, site_ids: list[str]) -> str:
    """Guess a mailbox's site from its address, else use the first site.

    A mailbox usually belongs to the site whose id appears in its domain
    (``sales@shop.example.com`` -> ``shop``). No match => the first configured
    site, which is the only sensible default on a single-site install.
    """
    domain = username.lower().rpartition("@")[2]
    for site in site_ids:
        if site and site in domain:
            return site
    return site_ids[0] if site_ids else DEFAULT_SITE_ID


@app.command("migrate")
def migrate_command(
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would change; write nothing."),
    force: bool = typer.Option(False, "--force", help="Migrate even though MailForge looks to be running."),
) -> None:
    """Bring config.toml up to the current layout (adds [ai], renames [openclaw]).

    Writes a .bak-ai-<date> copy first; running it again changes nothing.
    """
    from .config_migrate import run_migrate
    from .paths import config_file

    _announce()
    raise typer.Exit(code=run_migrate(config_file(), dry_run=dry_run, force=force, echo=typer.echo))


@app.command()
def version() -> None:
    """Print version."""
    typer.echo(f"mailforge {__version__}")


@app.command("setup-wizard")
def setup_wizard() -> None:
    """Interactive setup: one mailbox, added by the same function as Settings > Mailboxes
    (keyring, database row and config.toml together, or nothing)."""
    from .accounts import AccountError, add_account
    from .ai import choice as ai_choice
    from .config import load_settings

    typer.secho("\n=== MailForge — Setup Wizard ===\n", fg="cyan", bold=True)
    typer.echo("Credentials are stored in your OS keyring, never on disk in plaintext.\n")

    settings = load_settings()
    first = not settings.imap_accounts
    name = typer.prompt("Account label (e.g. 'work')", default="primary")
    imap_host = typer.prompt("IMAP host", default="imap.example.com")
    imap_port = typer.prompt("IMAP port", default=993, type=int)
    username = typer.prompt("Email / username")
    site_ids = list(settings.sites.keys())
    inferred_site = _infer_site(username, site_ids)
    site_id = typer.prompt(f"Site [{'/'.join(site_ids)}]", default=inferred_site).strip().lower()
    if site_id not in site_ids:
        typer.secho(f"Site must be one of: {', '.join(site_ids)}.", fg="red")
        raise typer.Exit(code=2)
    auth_method = typer.prompt(
        "IMAP auth method [password/xoauth2]", default="password"
    ).strip()
    secret = getpass.getpass("IMAP password or OAuth2 token (hidden): ")

    typer.echo("")
    smtp_host = typer.prompt("SMTP host", default="smtp.example.com")
    smtp_port = typer.prompt("SMTP port", default=587, type=int)
    same = typer.confirm("Use the same secret for SMTP?", default=True)
    smtp_secret = secret if same else getpass.getpass("SMTP password/token (hidden): ")
    # Outgoing mail signs in as the mailbox address (the send path picks its identity by it).
    try:
        if first:
            ai_choice.set_no_ai_if_unset(settings)  # no model is used until one is chosen
        add_account(
            settings, name=name, username=username, site_id=site_id, imap_host=imap_host,
            imap_port=imap_port, auth_method="xoauth2" if auth_method == "xoauth2" else "password",
            imap_secret=secret, smtp_secret=smtp_secret, smtp_host=smtp_host, smtp_port=smtp_port,
        )
    except AccountError as e:
        typer.secho(f"{e} Nothing changed.", fg="red")
        raise typer.Exit(code=2) from None
    typer.secho(f"\nMailbox '{name}' added (config, database and keyring).", fg="green")

    typer.secho(
        "\nDone. Start the agent with:  mailforge serve\n"
        "Then open the localhost URL it prints to review drafts.\n",
        fg="cyan",
        bold=True,
    )


@app.command("account-add")
def account_add(
    name_arg: str = typer.Argument(None, help="Account label (same as --name)."),
    name: str = typer.Option(None, "--name", help="Unique account label, e.g. 'support'."),
    username: str = typer.Option(None, "--username", help="Mailbox address."),
    site: str = typer.Option(None, "--site", help="Site id the mailbox belongs to."),
    imap_host: str = typer.Option(None, "--imap-host"),
    imap_port: int = typer.Option(None, "--imap-port"),
    auth: str = typer.Option(None, "--auth", help="password | xoauth2"),
    smtp_host: str = typer.Option(
        "", "--smtp-host", help="Per-account SMTP override; empty => global relay."
    ),
    smtp_port: int = typer.Option(587, "--smtp-port"),
    password_stdin: bool = typer.Option(
        False,
        "--password-stdin",
        help=(
            "Read the password from stdin instead of prompting: line 1 = IMAP, "
            "optional line 2 = SMTP. Keeps the secret out of argv and shell history."
        ),
    ),
    password_env: str = typer.Option(
        None,
        "--password-env",
        metavar="VAR",
        help="Read the password from this environment variable (used for IMAP and SMTP).",
    ),
    test_login: bool = typer.Option(
        False, "--test", help="Verify the credential logs in over IMAP before saving."
    ),
    no_input: bool = typer.Option(
        False, "--no-input", help="Never prompt; fail if a required value is missing."
    ),
) -> None:
    """Append one mailbox without replacing existing account configuration.

    Interactive by default. Passing ``--password-stdin`` with the other options
    makes this scriptable, which is how external credential tooling adds
    mailboxes (a GUI cannot answer getpass prompts).
    """
    from .accounts import AccountError, add_account, test_imap_login
    from .config import load_settings

    _announce()
    if password_stdin and password_env:
        typer.secho("Use --password-stdin OR --password-env, not both.", fg="red", err=True)
        raise typer.Exit(code=2)
    name = name or name_arg
    # A named variable is as scriptable as stdin: never prompt for the rest.
    scripted = password_stdin or bool(password_env)
    settings = load_settings()
    site_ids = list(settings.sites.keys())

    def _need(value: str | None, prompt: str, default: str | None = None) -> str:
        if value:
            return str(value).strip()
        # A default is a default in both modes — only a value with no default is
        # genuinely required, and only that should fail a scripted add.
        if default is not None:
            if no_input or scripted:
                return default
            return str(typer.prompt(prompt, default=default)).strip()
        if no_input or scripted:
            typer.secho(f"Missing required value: {prompt}.", fg="red")
            raise typer.Exit(code=2)
        return str(typer.prompt(prompt)).strip()

    if not no_input and not scripted:
        typer.secho("\n=== Add MailForge mailbox ===\n", fg="cyan", bold=True)

    label = _need(name, "Unique account label")
    address = _need(username, "Email / username")
    site_id = _need(site, f"Site [{'/'.join(site_ids)}]", _infer_site(address, site_ids))
    host = _need(imap_host, "IMAP host", "imap.example.com")
    port = imap_port or (993 if no_input or scripted else typer.prompt("IMAP port", default=993, type=int))
    method = _need(auth, "IMAP auth method [password/xoauth2]", "password").lower()

    if password_env:
        imap_secret = _read_password(False, password_env, "")
        smtp_secret = imap_secret
    elif password_stdin:
        imap_secret, smtp_line = _read_stdin_secrets()
        smtp_secret = smtp_line or imap_secret
    elif no_input:
        typer.secho("--no-input requires --password-stdin or --password-env.", fg="red")
        raise typer.Exit(code=2)
    else:
        imap_secret = getpass.getpass("IMAP password or OAuth2 token (hidden): ")
        smtp_secret = imap_secret
        if not typer.confirm("Use the same secret for SMTP?", default=True):
            smtp_secret = getpass.getpass("SMTP password/token (hidden): ")

    try:
        if test_login:
            test_imap_login(host, port, address, imap_secret, method)
            typer.secho(f"IMAP login OK for {address}.", fg="green")
        add_account(
            settings,
            name=label,
            username=address,
            site_id=site_id,
            imap_host=host,
            imap_port=port,
            auth_method=method,
            imap_secret=imap_secret,
            smtp_secret=smtp_secret,
            smtp_host=smtp_host,
            smtp_port=smtp_port,
        )
    except AccountError as e:
        typer.secho(f"{e} Nothing changed.", fg="red")
        raise typer.Exit(code=2) from None

    typer.secho(f"Added {address} as '{label}' (site: {site_id}).", fg="green")
    typer.secho(_restart_hint("for the listener to take effect"), fg="yellow")


@app.command("account-list")
def account_list() -> None:
    """List configured mailboxes and whether each has a stored credential."""
    from . import secrets as secrets_mod
    from .config import load_settings

    _announce()
    settings = load_settings()
    if not settings.imap_accounts:
        typer.secho("No mailboxes configured. Add one with: mailforge account-add", fg="yellow")
        return
    from . import recovery

    # A store that will not open is not a missing credential: say so, and fail.
    lock_state = recovery.probe_unlock()
    probed = lock_state == "unlocked" or lock_state.startswith(("not applicable", "no store yet"))
    if lock_state.startswith("LOCKED"):
        for acct in settings.imap_accounts:
            typer.secho(
                f"{acct.name:<16} {acct.username:<32} site={acct.site_id:<12} "
                f"{acct.host}:{acct.port}  "
                "[LOCKED: wrong keyring password — see 'mailforge unlock status']",
                fg="red",
            )
        raise typer.Exit(code=1)
    for acct in settings.imap_accounts:
        if not probed:
            # A typed-password store would prompt on read: a list never prompts.
            typer.secho(
                f"{acct.name:<16} {acct.username:<32} site={acct.site_id:<12} "
                f"{acct.host}:{acct.port}  credentials not checked "
                "(keyring password is typed; see 'mailforge unlock status')",
                fg="yellow",
            )
            continue
        has_imap = secrets_mod.get_imap_secret(acct.name) is not None
        has_smtp = secrets_mod.get_smtp_secret(acct.username) is not None
        # Report only presence — never the value (invariant §0.5).
        state = "ok" if (has_imap and has_smtp) else "MISSING CREDENTIAL"
        colour = "green" if (has_imap and has_smtp) else "red"
        typer.secho(
            f"{acct.name:<16} {acct.username:<32} site={acct.site_id:<12} "
            f"{acct.host}:{acct.port}  imap-secret={'yes' if has_imap else 'no'} "
            f"smtp-secret={'yes' if has_smtp else 'no'}  [{state}]",
            fg=colour,
        )


def _drop_grants(settings: object, mailbox: str) -> None:
    """Agents' grants on a removed mailbox go with it (a mailbox added later under
    the same name must not inherit them)."""
    from .agents.store import drop_mailbox_grants
    from .db.store import open_store

    try:
        with open_store(settings.resolved_db_path()) as store:
            drop_mailbox_grants(store, mailbox)
    except Exception as e:  # noqa: BLE001 - the mailbox IS removed; say what is left
        typer.secho(f"agent grants on '{mailbox}' could not be removed ({e.__class__.__name__}); "
                    f"run `mailforge agents revoke-grant <agent> --mailbox {mailbox}`", fg="yellow")


@app.command("account-remove")
def account_remove(
    name: str = typer.Argument(..., help="Account label to remove."),
    keep_secrets: bool = typer.Option(
        False, "--keep-secrets", help="Leave the keyring entries in place."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
) -> None:
    """Stop listening to a mailbox. Message history is retained."""
    from .accounts import AccountError, remove_account
    from .config import load_settings

    _announce()
    settings = load_settings()
    if not yes and not typer.confirm(
        f"Remove mailbox '{name}'? Stored messages are kept; the listener stops.",
        default=False,
    ):
        typer.secho("Nothing changed.", fg="yellow")
        raise typer.Exit(code=1)
    purge_failures: list[str] = []
    try:
        account = remove_account(
            settings, name, purge_secrets=not keep_secrets, purge_failures=purge_failures
        )
    except AccountError as e:
        typer.secho(f"{e} Nothing changed.", fg="red")
        raise typer.Exit(code=2) from None
    _drop_grants(settings, account.name)
    typer.secho(f"Removed {account.username} ('{account.name}'). History retained.", fg="green")
    if purge_failures:
        typer.secho(
            "mailbox removed; credentials could not be purged: run `mailforge unlock status`",
            fg="yellow",
        )
    typer.secho(_restart_hint("to stop the listener"), fg="yellow")


@app.command("account-passwd")
def account_passwd(
    name: str = typer.Argument(..., help="Account label of an existing mailbox."),
    password_stdin: bool = typer.Option(
        False,
        "--password-stdin",
        help="Read from stdin: line 1 = IMAP password/token, optional line 2 = SMTP password.",
    ),
    password_env: str = typer.Option(
        None, "--password-env", metavar="VAR", help="Read the IMAP password from this environment variable."
    ),
    smtp_password_env: str = typer.Option(
        None, "--smtp-password-env", metavar="VAR", help="Read a distinct SMTP password from this variable."
    ),
    also_smtp: bool = typer.Option(
        False, "--also-smtp", help="The SMTP password is the same: replace it too."
    ),
) -> None:
    """Store a new password/token for an existing mailbox (config and mail kept).

    Use it after changing the mailbox password, or after 'unlock reset' emptied
    the credential store. The IMAP secret is always replaced. An SMTP secret that
    already exists is KEPT unless you pass a second stdin line, --smtp-password-env
    or --also-smtp; a missing one is filled with the IMAP secret.
    """
    from .accounts import AccountError, set_account_password
    from .config import load_settings

    _announce()
    smtp_secret: str | None = None
    if password_stdin and password_env:
        typer.secho("Use --password-stdin OR --password-env, not both.", fg="red", err=True)
        raise typer.Exit(code=2)
    if password_stdin:
        secret, smtp_secret = _read_stdin_secrets()
        if not secret:
            typer.secho("No password received on stdin.", fg="red", err=True)
            raise typer.Exit(code=2)
    else:
        secret = _read_password(False, password_env, "New IMAP password or token (hidden): ")
    if smtp_password_env:
        smtp_secret = _read_password(False, smtp_password_env, "")
    settings = load_settings()
    try:
        account, smtp_action = set_account_password(
            settings, name, secret, smtp_secret, also_smtp=also_smtp
        )
    except AccountError as e:
        typer.secho(f"{e} Nothing changed.", fg="red", err=True)
        raise typer.Exit(code=2) from None
    typer.secho(f"Stored a new IMAP credential for '{account.name}' ({account.username}).", fg="green")
    if smtp_action == "kept":
        typer.secho(
            "SMTP password kept as it was (pass --also-smtp if it is the same password, or a "
            "second stdin line / --smtp-password-env for a different one).",
            fg="yellow",
        )
    else:
        typer.secho(f"SMTP password {'replaced' if smtp_action == 'set' else 'filled in'}.", fg="green")
    typer.secho(_restart_hint("for a running listener to pick it up"), fg="yellow")


# `users` = the mailbox logins, under the verbs every forge uses.
users_app.command("list")(account_list)
users_app.command("add")(account_add)
users_app.command("passwd")(account_passwd)
users_app.command("delete")(account_remove)


@unlock_app.command("status")
def unlock_status() -> None:
    """Show which credential store is in use, where it lives, and whether it opens."""
    from . import recovery
    from . import secrets as secrets_mod
    from .config import load_settings

    _announce()
    info = recovery.store_info()
    typer.echo(f"Backend:        {info.backend}")
    if info.file_backed:
        state = f"present, {info.size} bytes" if info.exists else "absent"
        typer.echo(f"Store file:     {info.path} ({state})")
    else:
        typer.echo(f"Store:          {info.note}")
    unlock = recovery.probe_unlock()
    typer.echo(f"Unlock check:   {unlock}")
    settings = load_settings()
    total = len(settings.imap_accounts)
    if info.file_backed and unlock != "unlocked":
        # Reading entries would prompt for the password; status never prompts.
        typer.echo(f"Mailboxes:      {total} configured (credential check skipped: store not open)")
    else:
        missing = sum(
            1
            for a in settings.imap_accounts
            if secrets_mod.get_imap_secret(a.name) is None
            or secrets_mod.get_smtp_secret(a.username) is None
        )
        typer.echo(f"Mailboxes:      {total} configured, {missing} without a stored credential")
    typer.echo("Sentinel files: " + ", ".join(str(p) for p in recovery.sentinel_paths()))


@unlock_app.command("reset")
def unlock_reset(
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    no_backup: bool = typer.Option(
        False,
        "--no-backup",
        help="Delete MailForge's own store file instead of renaming it to *.bak (ignored for a shared file).",
    ),
) -> None:
    """Forgot the credential-store password? Wipe the stored mailbox passwords.

    Config (config.toml), the mail database and the audit log are KEPT. Afterwards
    re-enter each mailbox password: 'mailforge account-passwd <name>'.
    """
    from . import recovery
    from .config import load_settings

    _announce()
    info = recovery.store_info()
    what = (
        f"the encrypted store file {info.path}"
        if info.file_backed
        else "the stored passwords of the configured mailboxes in the OS keyring"
    )
    shared = (
        " It is the shared Python keyring file: other programs' entries in it go too "
        "(a .bak is kept)."
        if info.file_backed and info.path is not None and not recovery.store_is_dedicated(info.path)
        else ""
    )
    if not yes and not typer.confirm(
        f"Wipe {what}?{shared} Mail database and config are kept; you re-enter the passwords after.",
        default=False,
    ):
        typer.secho("Nothing changed.", fg="yellow")
        raise typer.Exit(code=1)
    report = recovery.reset_credential_store(load_settings(), backup=not no_backup)
    typer.secho(f"Done: {report.summary()}.", fg="green")
    typer.echo("Next: mailforge account-passwd <name>   (once per mailbox; see 'mailforge account-list')")
    typer.secho(_restart_hint("so the listeners pick the new passwords up"), fg="yellow")


@token_app.command("show")
def token_show() -> None:
    """Print the web-UI launcher URL (it logs a browser in; treat it like a password)."""
    from . import recovery

    _announce()
    typer.echo(recovery.current_launch_url())
    typer.secho(
        "Binds 127.0.0.1 only; the server retires the key after each login. In Docker run "
        "this with 'docker compose exec app mailforge token show'.",
        err=True,
        fg="bright_black",
    )


@token_app.command("rotate")
def token_rotate(
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
) -> None:
    """Mint a new launcher key and cookie secret: signs every browser out at the next restart.

    A running server keeps the old values in memory until it restarts.
    """
    from . import recovery

    _announce()
    if not yes and not typer.confirm("Sign every browser out and retire the launcher key?", default=False):
        typer.secho("Nothing changed.", fg="yellow")
        raise typer.Exit(code=1)
    outcome = recovery.rotate_ui_access()
    for label, err in outcome.items():
        if err:
            typer.secho(f"{label}: NOT rotated ({err}); check the data directory is writable.", fg="red", err=True)
        else:
            typer.secho(f"{label}: rotated.", fg="green")
    if any(outcome.values()):
        raise typer.Exit(code=1)
    typer.secho(_restart_hint("to apply it, then run 'mailforge token show'"), fg="yellow")


def _read_new_secret() -> str:
    """The new secret, typed twice at a hidden prompt, or two lines on piped stdin. Never argv."""
    if sys.stdin.isatty():
        first = getpass.getpass("New PIN (6+ digits) or password (8+ characters): ")
        second = getpass.getpass("Type it again: ")
    else:
        first = sys.stdin.readline().rstrip("\r\n")
        second = sys.stdin.readline().rstrip("\r\n")
    if first != second:
        typer.secho("The two entries do not match. Nothing changed.", fg="red", err=True)
        raise typer.Exit(code=2)
    return first


@ui_pin_app.command("set")
def ui_pin_set() -> None:
    """Set the web-UI PIN (6+ digits) or password (8+ characters). Takes effect at once."""
    from .ui import pin_auth

    _announce()
    secret = _read_new_secret()
    try:
        kind = pin_auth.set_secret(secret)
    except ValueError as e:
        typer.secho(f"{e} Nothing changed.", fg="red", err=True)
        raise typer.Exit(code=2) from None
    except OSError as e:
        typer.secho(f"Could not save it ({e.__class__.__name__}); check the data directory is writable.",
                    fg="red", err=True)
        raise typer.Exit(code=1) from None
    typer.secho(f"Web-UI {kind} set. Every browser signed in with the old one is signed out.", fg="green")


@ui_pin_app.command("clear")
def ui_pin_clear() -> None:
    """Remove the PIN/password; the UI goes back to launcher-key access only."""
    from .ui import pin_auth

    _announce()
    if pin_auth.clear_secret():
        typer.secho("Web-UI PIN/password cleared.", fg="green")
    else:
        typer.echo("No PIN/password was set.")


@ui_pin_app.command("status")
def ui_pin_status() -> None:
    """Say whether a web-UI PIN/password is set (never shows it)."""
    from .ui import pin_auth

    _announce()
    if pin_auth.pin_is_set():
        typer.echo(f"Web-UI sign-in: set ({pin_auth.kind() or 'unreadable file'}).")
    else:
        typer.echo("Web-UI sign-in: not set.")


@app.command()
def serve(
    no_ui: bool = typer.Option(False, "--no-ui", help="Run listener/agent without the web UI."),
) -> None:
    """Start the mail listener, agent graph, and (by default) the web UI."""
    disable_orjson()  # before NiceGUI is imported, by runtime or ui.app
    from .runtime import run_serve

    run_serve(start_ui=not no_ui)


@app.command()
def demo(
    port: int = typer.Option(0, "--port", help="UI port (0 = pick a free one)."),
    no_browser: bool = typer.Option(
        False, "--no-browser", help="Print the launch URL instead of opening a browser."
    ),
    keep: bool = typer.Option(
        False, "--keep", help="Keep the throwaway demo directory after exit."
    ),
) -> None:
    """Run a self-contained demo on fictional data (no mailbox, no real config).

    Creates a throwaway application home in the system temp directory, seeds a
    small fictional mailbox, and starts the normal UI against it. Your real
    config and database are never opened.
    """
    import os
    import shutil
    import signal
    import tempfile
    import threading
    import time
    import webbrowser
    from pathlib import Path

    home = Path(tempfile.mkdtemp(prefix="mailforge-demo-"))
    disable_orjson()  # before NiceGUI is imported for the demo UI

    # Point the whole app at the throwaway home BEFORE importing anything that
    # resolves paths at import time (config binds the TOML path on import).
    os.environ["MAILFORGE_HOME"] = str(home)
    # NiceGUI's session store defaults to ./.nicegui in the CURRENT directory;
    # keep the demo's footprint entirely inside the throwaway home. (Read at
    # import time, so it must be set before nicegui is imported.)
    os.environ.setdefault("NICEGUI_STORAGE_PATH", str(home / "data" / ".nicegui"))

    from .db.store import open_store
    from .demo import build_demo_home, seed_demo
    from .paths import config_file, data_dir

    build_demo_home(home)

    # Hard guarantee: the demo may only ever touch the throwaway tree.
    if home not in data_dir().parents and data_dir() != home / "data":
        raise RuntimeError("demo refused: data directory is not the throwaway home")
    if home not in config_file().parents:
        raise RuntimeError("demo refused: config file is not in the throwaway home")

    from .config import load_settings

    settings = load_settings()
    with open_store(settings.resolved_db_path()) as store:
        counts = seed_demo(store)

    typer.secho(
        f"Demo data: {counts['messages']} messages, {counts['drafts']} drafts "
        f"in {home}",
        fg="cyan",
    )
    typer.secho(
        "No mailbox is configured, so nothing is fetched or sent. "
        "Ctrl-C to stop; the directory is deleted on exit.",
        fg="yellow",
    )

    from .demo import SimulatedMailbox
    from .runtime import run_serve
    from .ui.app import launcher_key

    ui_port = int(port) or None
    # The header sync chip / Refresh button need a mailbox to report on; the
    # configured example mailboxes must never be contacted.
    os.environ["MAILFORGE_NO_LISTENERS"] = "1"
    SimulatedMailbox().start()

    def _open_when_up() -> None:
        from .ui.app import persistent_port

        target = ui_port or persistent_port()
        url = f"http://127.0.0.1:{target}/launch?k={launcher_key()}"
        for _ in range(60):
            time.sleep(0.25)
            import socket

            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.settimeout(0.4)
                if sock.connect_ex(("127.0.0.1", target)) == 0:
                    webbrowser.open(url)
                    return

    if not no_browser:
        threading.Thread(target=_open_when_up, daemon=True).start()

    # A plain `kill` must clean up too, not just Ctrl-C: without this the
    # throwaway directory survives every non-interactive stop.
    def _on_term(_signum: int, _frame: object) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _on_term)

    try:
        run_serve(start_ui=True, ui_port=ui_port)
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        if keep:
            typer.secho(f"Demo directory kept: {home}", fg="yellow")
        else:
            shutil.rmtree(home, ignore_errors=True)


@app.command()
def open(  # noqa: A001 - intentional CLI verb
    no_browser: bool = typer.Option(
        False, "--no-browser", help="Print the URL instead of opening a browser."
    ),
) -> None:
    """Open the approval UI in your browser (used by the app-drawer launcher).

    Ensures the background service is running, then opens an authenticated
    session via the local launcher key — no copy-pasting the console token.
    """
    import socket

    disable_orjson()  # this command imports ui.app for the launcher key
    import time
    import webbrowser

    from .ui.app import launcher_key, persistent_port

    # 1) Make sure something is serving the UI. Prefer the installed service.
    port = persistent_port()

    def _up() -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.4)
            return s.connect_ex(("127.0.0.1", port)) == 0

    if not _up():
        try:
            from .service import start_service

            start_service()
        except Exception as e:
            log.debug("could not start service automatically: %s", e)
        # Wait briefly for the server to bind.
        for _ in range(40):  # ~10s
            if _up():
                break
            time.sleep(0.25)

    if not _up():
        typer.secho(
            "UI is not running. Start it with 'mailforge service start' "
            "or 'mailforge serve', then try again.",
            fg="red",
        )
        raise typer.Exit(code=1)

    url = f"http://127.0.0.1:{port}/launch?k={launcher_key()}"
    if no_browser:
        typer.echo(url)
        return
    typer.secho(f"Opening {('http://127.0.0.1:%d' % port)} …", fg="cyan")
    if not webbrowser.open(url):
        typer.echo(f"Could not launch a browser. Open this URL manually:\n{url}")


@app.command()
def ingest(
    style: bool = typer.Option(True, help="Ingest configured style guides."),
    context: bool = typer.Option(True, help="Ingest configured context docs."),
) -> None:
    """Embed style guides / context docs into the vector store."""
    import asyncio

    from .config import load_settings
    from .rag.embedder import ingest_documents

    settings = load_settings()
    n = asyncio.run(
        ingest_documents(settings, include_style=style, include_context=context)
    )
    typer.secho(f"Ingested {n} chunks.", fg="green")


def _reindex_all(store: Any, bridge: Any, site: str | None) -> int:
    """Index every reference document again. Returns how many failed (marked, and
    with their old entries until the command is run again)."""
    import asyncio

    from .rag.embedder import ingest_reference_document

    failed = 0
    for doc in store.list_reference_documents(site):
        try:
            n = asyncio.run(ingest_reference_document(store, bridge, int(doc["id"])))
            typer.echo(f"{doc['site_id']}: {doc['filename']}: {n} pieces with {bridge.embed_id}")
        except Exception as e:  # noqa: BLE001 - one bad document must not stop the others
            failed += 1
            typer.secho(f"{doc['site_id']}: {doc['filename']}: {e}", fg="red")
    return failed


@app.command("references-refresh")
def references_refresh(
    site: str = typer.Option(
        "all", "--site", help="Managed handbook to refresh: all, or a site id from config [sites]."
    ),
    reindex: bool = typer.Option(
        False, "--reindex", help="Index every document again, uploads included: needed after "
        "llm.embedding_model or llm.embedding_base_url changed."
    ),
) -> None:
    """Regenerate, index, and sync canonical response-bot site knowledge."""
    import asyncio

    from .config import load_settings
    from .db.store import open_store
    from .knowledge.sync import refresh_managed_knowledge
    from .runtime import _make_bridge

    settings = load_settings()
    site_ids = list(settings.sites.keys())
    requested = site.strip().lower()
    if requested != "all" and requested not in site_ids:
        typer.secho(f"Site must be 'all' or one of: {', '.join(site_ids)}.", fg="red")
        raise typer.Exit(code=2)
    bridge = _make_bridge(settings)
    if reindex and (bridge is None or not bridge.embed_up()):
        typer.secho("The embedding server does not answer (see 'mailforge llm-check'): nothing was changed.",
                    fg="red")
        raise typer.Exit(code=1)
    stopped = False
    with open_store(settings.resolved_db_path()) as store:
        try:
            report = asyncio.run(
                refresh_managed_knowledge(
                    store,
                    bridge,
                    sites=site_ids if requested == "all" else (requested,),
                )
            )
        except Exception as e:  # noqa: BLE001 - with --reindex the document is tried again below
            if not reindex:
                raise
            report = {}
            stopped = True
            typer.secho(f"Handbook refresh stopped: {e}", fg="yellow")
        failed = _reindex_all(store, bridge, None if requested == "all" else requested) if reindex else 0
    for site_id, site_report in report.items():
        if "documents" not in site_report:
            typer.secho(f"{site_id}: {site_report.get('skipped', 'skipped')}", fg="yellow")
            continue
        statuses = ", ".join(
            f"{kind}: {doc['status']}"
            for kind, doc in site_report["documents"].items()
        )
        typer.secho(f"{site_id}: {statuses}", fg="green")
    if reindex:
        typer.echo("If MailForge is running, restart it: until then it searches with the model it started with.")
    if failed or stopped:
        typer.secho(f"{failed} document(s) not indexed; run the command again."
                    if failed else "Not every handbook was refreshed; run the command again.", fg="red")
        raise typer.Exit(code=1)


@app.command("audit-verify")
def audit_verify() -> None:
    """Verify the chained-hash audit log integrity."""
    from .audit.log import verify_chain
    from .config import load_settings

    settings = load_settings()
    db_path = settings.resolved_db_path()
    if not db_path.exists():
        typer.echo("No audit log yet: nothing to verify.")
        return
    ok, n, bad = verify_chain(db_path)
    if ok:
        typer.secho(f"Audit chain OK ({n} entries).", fg="green")
    else:
        typer.secho(f"AUDIT CHAIN BROKEN at entry {bad} of {n}.", fg="red")
        raise typer.Exit(code=1)


@app.command("bridge")
def bridge_command(
    action: str = typer.Argument(..., help="Machine action (status/list/get/propose/revise/weekly-summary/reference-search/...)."),
    site: str = typer.Option(
        ..., "--site", help="Required site boundary: site id from config [sites]."
    ),
    key_file: str = typer.Option(
        "", "--key-file", help="File holding the agent key (else MAILFORGE_AGENT_KEY)."
    ),
    url: str = typer.Option(
        "", "--url", help="MailForge address (else MAILFORGE_URL, else 127.0.0.1 on the UI port)."
    ),
    file: str = typer.Option("", "--file", help="draft-attach: the file to add (at most 18 MB)."),
    name: str = typer.Option("", "--name", help="draft-attach: its name on the draft (else the file's)."),
) -> None:
    """JSON stdin/stdout client of the agent API (/api/v1), as the agent whose key it is given."""
    from .bridge_cli import run_bridge

    raise typer.Exit(code=run_bridge(action, site, key_file or None, url or None,
                                    file or None, name or None))


@app.command()
def redteam(
    suite: str = typer.Option("all", help="garak | promptfoo | all"),
) -> None:
    """Run offline red-team suites against the local agent endpoint."""
    from .redteam_runner import run_redteam

    code = run_redteam(suite)
    raise typer.Exit(code=code)


@service_app.command("install")
def service_install() -> None:
    """Install the background service (systemd user unit / WinSW)."""
    from .service import install_service

    path = install_service()
    typer.secho(f"Service installed: {path}", fg="green")


@service_app.command("desktop")
def service_desktop() -> None:
    """(Re)install just the app-drawer launcher entry + icon."""
    from .service import install_desktop_entry

    path = install_desktop_entry()
    typer.secho(f"Desktop entry: {path}", fg="green")


@service_app.command("start")
def service_start() -> None:
    from .service import start_service

    start_service()
    typer.secho("Service started.", fg="green")


@service_app.command("stop")
def service_stop() -> None:
    from .service import stop_service

    stop_service()
    typer.secho("Service stopped.", fg="green")


keys_app = typer.Typer(no_args_is_help=False, invoke_without_command=True,
                       help="Passwords and keys: list by name and status, set, test, remove. Never shows a value.")
app.add_typer(keys_app, name="keys")


def _keys_ctx():
    from .config import load_settings
    from .db.store import open_store

    settings = load_settings()
    return settings, open_store(settings.resolved_db_path())


@keys_app.callback()
def keys_list(ctx: typer.Context) -> None:
    """List every key MailForge needs: id, status, when it last worked. Exit 1 when one is
    missing or refused."""
    if ctx.invoked_subcommand is not None:
        return
    from . import credentials as C

    _announce()
    settings, store = _keys_ctx()
    rows = C.inventory(store, settings)
    for r in rows:
        seen = f"last worked {r.last_ok[:16].replace('T', ' ')} UTC" if r.last_ok else "never seen working"
        typer.secho(f"{C.STATUS_WORDS[r.status]:<13} {r.id:<40} {seen if r.status != 'off' else ''}",
                    fg={"present": "green", "off": None}.get(r.status, "red"))
        typer.secho(f"{'':<13} {r.name}. {r.where}. {r.note}".rstrip(), fg="bright_black")
    typer.echo("Set one: mailforge keys set <id>   Test: mailforge keys test <id>   Or Settings > Passwords and keys.")
    if any(r.status in {"missing", "refused", "locked"} for r in rows if not r.id.startswith("agent:")):
        raise typer.Exit(code=1)


@keys_app.command("set")
def keys_set(
    key_id: str = typer.Argument(..., help="As shown by 'mailforge keys', e.g. imap:work"),
    stdin: bool = typer.Option(False, "--stdin", help="Read the value from standard input."),
    no_test: bool = typer.Option(False, "--no-test", help="Save without trying it first."),
) -> None:
    """Set or replace one key. It is tried first and saved only if it works."""
    from . import credentials as C

    _announce()
    value = _read_password(stdin, None, "New value (hidden): ")
    settings, store = _keys_ctx()
    try:
        typer.secho(C.replace(store, settings, key_id, value, test=not no_test), fg="green")
    except C.KeyProblem as e:
        typer.secho(str(e), fg="red", err=True)
        raise typer.Exit(code=1) from None
    typer.echo("A running service picks a new mailbox password up at its next try (within 5 minutes).")


@keys_app.command("test")
def keys_test(key_id: str = typer.Argument(...)) -> None:
    """Try the saved value against its server. No mail is sent and none is read."""
    from . import credentials as C

    settings, store = _keys_ctx()
    try:
        C.test_saved(store, settings, key_id)
    except C.KeyProblem as e:
        typer.secho(f"{key_id}: {e}", fg="red", err=True)
        raise typer.Exit(code=1) from None
    typer.secho(f"{key_id}: works", fg="green")


@keys_app.command("remove")
def keys_remove(key_id: str = typer.Argument(...),
                yes: bool = typer.Option(False, "--yes", "-y")) -> None:
    """Forget a saved key. The mailbox or service stays set up."""
    from . import credentials as C

    if not yes and not typer.confirm(f"Forget {key_id}?", default=False):
        raise typer.Exit(code=1)
    settings, store = _keys_ctx()
    try:
        C.remove(store, settings, key_id)
    except C.KeyProblem as e:
        typer.secho(str(e), fg="red", err=True)
        raise typer.Exit(code=1) from None
    typer.secho(f"{key_id} removed", fg="green")


private_app = typer.Typer(no_args_is_help=True, help="Mail private to you: agents and models never see who wrote it.")
app.add_typer(private_app, name="private")


@private_app.command("add")
def private_add(
    name: str = typer.Option(..., "--name", help='What agents are told, e.g. "Contact form".'),
    from_addr: str = typer.Option("", "--from", help='Sender, * allowed: "form@example.com".'),
    subject: str = typer.Option("", "--subject", help='Subject, * allowed: "[Contact] *".'),
    header: str = typer.Option("", "--header", help='A header of new mail: "X-Form-Id: contact*".'),
    mailbox: str = typer.Option("", "--mailbox", help="Only in this mailbox (its label)."),
    own: list[str] = typer.Option([], "--own", help="An address of YOURS such mail may name, at a domain none "
                                                    "of your mailboxes uses. Repeat for more."),
) -> None:
    """Add a rule (all conditions given must hold) and mark the stored mail it matches.
    A running service follows it from the next mail on."""
    from pydantic import ValidationError

    from . import privacy
    from .config import PrivateRule

    _announce()
    settings, store = _keys_ctx()
    try:
        rule = PrivateRule(name=name.strip(), from_addr=from_addr.strip(), subject=subject.strip(),
                           header=header.strip(), mailbox=mailbox.strip(),
                           own_addresses=[o.strip().lower() for o in own if o.strip()])
    except ValidationError as e:
        typer.secho("Not added: " + "; ".join(str(x["msg"]) for x in e.errors()), fg="red", err=True)
        raise typer.Exit(code=2) from None
    if any(r.name.lower() == rule.name.lower() for r in settings.private_rules):
        typer.secho(f"A rule called {rule.name} exists already.", fg="red", err=True)
        raise typer.Exit(code=1)
    settings.private_rules.append(rule)
    settings.save_private_rules()
    n = privacy.apply_rules(store, settings, added=rule)
    n += privacy.scan_rest(store)
    typer.secho(f"Added {rule.name}. {n} stored message(s) are now private.", fg="green")
    if not n:
        typer.secho("No stored message matched: check the pattern against a real one if there should be some.",
                    fg="yellow")
    typer.echo("A running service follows the rule from its next mail on.")


@private_app.command("list")
def private_list() -> None:
    """The rules, with how many stored messages each covers. No addresses are printed."""
    settings, store = _keys_ctx()
    counts = {str(r["private_rule"]): int(r["n"]) for r in store.conn.execute(
        "SELECT private_rule, COUNT(*) AS n FROM messages WHERE owner_private=1 GROUP BY private_rule")}
    for r in settings.private_rules:
        what = ", ".join(f"{k} {v}" for k, v in (("from", r.from_addr), ("subject", r.subject),
                                                 ("header", r.header), ("mailbox", r.mailbox)) if v)
        typer.echo(f"{'on ' if r.enabled else 'off'}  {r.name}: {what}  ({counts.pop(r.name, 0)} messages)")
    for name, n in counts.items():
        typer.echo(f"     {name}: {n} messages")
    people = store.conn.execute("SELECT COUNT(*) FROM private_people").fetchone()[0]
    typer.echo(f"{people} private address(es) guarded")


@private_app.command("remove")
def private_remove(name: str = typer.Argument(...)) -> None:
    """Remove a rule. Mail already marked stays private."""
    settings, _store = _keys_ctx()
    left = [r for r in settings.private_rules if r.name.lower() != name.strip().lower()]
    if len(left) == len(settings.private_rules):
        typer.secho(f"No rule called {name}.", fg="red", err=True)
        raise typer.Exit(code=1)
    settings.private_rules[:] = left
    settings.save_private_rules()
    typer.secho(f"Removed {name}. Mail already marked stays private.", fg="green")


@private_app.command("forget")
def private_forget(address: str = typer.Argument(..., help="The person's address.")) -> None:
    """Take one person off the private list, for example somebody a visitor named out of spite.
    Mail that was private only because of them becomes visible to your agents again."""
    from . import privacy

    _settings, store = _keys_ctx()
    try:
        n = privacy.forget_person(store, address)
    except ValueError as e:
        typer.secho(f"Nothing changed: {e}.", fg="red", err=True)
        raise typer.Exit(code=1) from None
    typer.secho(f"Forgotten. {n} message(s) are visible to agents again.", fg="green")


@app.command("backup")
def backup_command(
    list_only: bool = typer.Option(False, "--list", help="Only list what is there."),
) -> None:
    """Snapshot the mail database now (safe while the service runs), or list the snapshots."""
    from . import backup as B
    from .config import load_settings

    _announce()
    db = load_settings().resolved_db_path()
    if not list_only:
        try:
            snap = B.create(db, "manual")
        except B.BackupError as e:
            typer.secho(f"No backup: {e}", fg="red", err=True)
            raise typer.Exit(code=1) from None
        typer.secho(f"Saved and checked: {snap.path}", fg="green")
    for s in B.list_snapshots(db):
        typer.echo(f"{s.made:%Y-%m-%d %H:%M} UTC  {s.kind:<8} {s.size / 1048576:7.1f} MB  {s.path}")


@app.command("restore")
def restore_command(
    source: str = typer.Argument(..., help="A snapshot from 'mailforge backup --list', or its path."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
) -> None:
    """Put a snapshot back. Stop the service first. The present database is set aside, not deleted;
    mail that arrived since the snapshot is collected again from the server."""
    from pathlib import Path

    from . import backup as B
    from .config import load_settings

    _announce()
    db = load_settings().resolved_db_path()
    path = Path(source).expanduser()
    if not path.is_file() and (db.parent / "backups" / source).is_file():
        path = db.parent / "backups" / source
    if not yes and not typer.confirm(
        f"Replace the mail database with {path.name}? Tags, states and drafts made since then are lost "
        "from view (they stay in the copy that is set aside).", default=False):
        typer.secho("Nothing changed.", fg="yellow")
        raise typer.Exit(code=1)
    try:
        aside = B.restore(db, path)
    except (B.BackupError, OSError) as e:
        typer.secho(f"Not restored: {e}", fg="red", err=True)
        raise typer.Exit(code=1) from None
    typer.secho(f"Restored {path.name}." + (f" The old database is {aside}" if aside else ""), fg="green")
    typer.echo("Start the service again. If something is wrong, restore that old file the same way.")


@app.command("health")
def health_command(
    timeout: float = typer.Option(5.0, "--timeout", help="Seconds to wait for the service."),
) -> None:
    """Query the running service's /healthz and print it (exit 0 ok, 1 degraded, 2 unreachable)."""
    import json
    import urllib.error
    import urllib.request

    from .paths import private_file, ui_port_override

    port_file = private_file("ui_port")
    from .config import configured_ui_port

    port = ui_port_override() or configured_ui_port()
    if port is None:
        try:
            port = int(port_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            typer.secho("No ui_port recorded - has the service ever started?", fg="red")
            raise typer.Exit(code=2) from None
    url = f"http://127.0.0.1:{port}/healthz"
    try:
        # Direct opener: never route a loopback probe through a proxy.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            resp = opener.open(url, timeout=timeout)
            code, raw = resp.status, resp.read()
        except urllib.error.HTTPError as e:
            code, raw = e.code, e.read()
    except (OSError, urllib.error.URLError) as e:
        typer.secho(f"MailForge service unreachable on 127.0.0.1:{port} ({e})", fg="red")
        raise typer.Exit(code=2) from None
    try:
        typer.echo(json.dumps(json.loads(raw), indent=2, sort_keys=True))
    except ValueError:
        typer.echo(raw.decode("utf-8", "replace")[:500])
    raise typer.Exit(code=0 if code == 200 else 1)


@app.command("llm-check")
def llm_check_command(
    timeout: float = typer.Option(5.0, "--timeout", help="Seconds to wait for the server."),
) -> None:
    """Check the configured LLM server: reachable, API key accepted, model ids served.

    Exit 0 = ready, 1 = reachable but something needs fixing (key refused, or a
    configured model id the server does not serve), 2 = unreachable. Prints
    whether a key is set, never the key.
    """
    import httpx

    from .config import load_settings
    from .llm.bridge import LMStudioBridge
    from .llm.model_ids import describe_mismatch

    settings = load_settings()
    bridge = LMStudioBridge.from_settings(settings)
    env_name = settings.llm.api_key_env or "MAILFORGE_LLM_API_KEY"
    typer.echo(f"Server:     {bridge.base_url}")
    typer.echo(
        "API key:    "
        + ("set (sent as Authorization: Bearer)" if bridge.has_api_key else f"not set (${env_name})")
    )
    typer.echo(f"Chat model: {bridge.model_id}")
    own = bridge.has_own_embed_server
    typer.echo(f"Embeddings: {bridge.embed_id}" + (f" at {bridge.embed_url}" if own else ""))
    embed_ok = not bridge.embed_refused and (not own or bridge.embed_up())
    if bridge.embed_refused:
        typer.secho("REFUSED: llm.embedding_base_url must be an address on this machine or your own "
                    "network that ends in /v1. Embeddings are off.", fg="red")
    elif not embed_ok:
        typer.secho(f"UNREACHABLE: the embedding server at {bridge.embed_url} does not answer", fg="red")
    try:
        resp = httpx.get(f"{bridge.base_url}/models", headers=bridge._auth_headers(), timeout=timeout)
    except Exception as e:  # noqa: BLE001 - report, never traceback
        typer.secho(f"UNREACHABLE: {e}", fg="red")
        raise typer.Exit(code=2) from None
    if resp.status_code in (401, 403):
        typer.secho(
            f"REFUSED (HTTP {resp.status_code}): the server requires an API key. "
            f"Set it with 'mailforge keys set model:local' or in ${env_name}, and retry.",
            fg="red",
        )
        raise typer.Exit(code=1)
    if resp.status_code != 200:
        typer.secho(f"UNEXPECTED: GET /v1/models answered HTTP {resp.status_code}", fg="red")
        raise typer.Exit(code=1)
    try:
        body = resp.json()
    except ValueError:
        body = None
    items = body.get("data") if isinstance(body, dict) else None
    ids = [
        str(m.get("id") or m.get("model_key") or m.get("path") or "")
        for m in (items if isinstance(items, list) else [])
        if isinstance(m, dict)
    ]
    ids = [i for i in ids if i]
    typer.echo(f"Served:     {len(ids)} model(s)")
    if not ids:
        # Nothing to compare against: never call that "OK" (wrong port, a non-OpenAI
        # answer, or a server with no models).
        typer.secho(
            "NO MODELS: GET /v1/models answered 200 but listed no models. Is "
            "llm.lm_studio_host the OpenAI-compatible API (not a panel), and does "
            "the server have a model?",
            fg="yellow",
        )
        raise typer.Exit(code=1)
    problems = [
        p
        for p in (
            describe_mismatch(bridge.model_id, ids, "chat"),
            None if own else describe_mismatch(bridge.embed_id, ids, "embedding"),
        )
        if p
    ]
    for p in problems:
        typer.secho(p, fg="yellow")
    if problems or not embed_ok:
        raise typer.Exit(code=1)
    typer.secho("OK", fg="green")


@app.command("eval-screening")
def eval_screening_command(
    limit: int = typer.Option(200, "--limit", "-n", help="Replay the N most recent human labels."),
    db: str = typer.Option("", "--db", help="Use this database file instead of the configured one."),
) -> None:
    """Replay human screening labels against today's screener (leave-one-out).

    Read-only. Prints a confusion matrix and per-status precision/recall.
    """
    from pathlib import Path

    from .config import load_settings
    from .db.store import open_store
    from .eval_screening import evaluate, format_report

    settings = load_settings()
    path = Path(db).expanduser() if db else settings.resolved_db_path()
    if not path.exists():
        typer.secho(f"No database at {path}", fg="red")
        raise typer.Exit(code=2)
    with open_store(path, init=False) as store:
        report = evaluate(store, settings, limit=limit)
    typer.echo(f"Database: {path}")
    for line in format_report(report):
        typer.echo(line)


def main() -> None:
    try:
        app()
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()


@app.command("purge-trash")
def purge_trash(
    yes: bool = typer.Option(
        False, "--yes", help="Actually delete. Without it this only reports what is due."
    ),
    now: bool = typer.Option(
        False,
        "--now",
        help="Ignore the holding period and delete EVERYTHING in Trash, not just what is due.",
    ),
) -> None:
    """Permanently delete Trash whose holding period is up — locally and at the
    mail server.

    The app runs this automatically every few hours; the command exists for a
    manual sweep and for checking what is queued. Spam and scam mail has no
    holding period; everything else waits ``security.trash_retention_days``.
    """
    from .config import load_settings
    from .db.store import open_store
    from .mail.retention import delete_mode, purge_now, retention_days, sweep

    settings = load_settings()
    store = open_store(settings.resolved_db_path())
    days = retention_days(settings)
    mode = delete_mode(settings)
    queue = store.trash_queue(retention_days=days)
    due = store.trash_due_ids(retention_days=days)
    typer.echo(
        f"Trash: {len(queue)} message(s) held, {len(due)} due now "
        f"(retention {days} days, provider delete mode '{mode}')."
    )
    if not yes:
        for row in queue[:20]:
            when = row["due_at"] or "immediately (spam/scam)"
            typer.echo(f"  #{row['id']:>6}  due {when}  {str(row['subject'] or '')[:60]}")
        if len(queue) > 20:
            typer.echo(f"  … and {len(queue) - 20} more")
        typer.secho("Dry run — pass --yes to delete.", fg="yellow")
        raise typer.Exit(code=0)
    if now:
        report = purge_now(store, settings, [int(r["id"]) for r in queue])
    else:
        report = sweep(store, settings)
    typer.secho(report.summary(), fg="green" if report.ok else "yellow")
    for err in report.errors:
        typer.secho(f"  provider error — {err}", fg="red")
    raise typer.Exit(code=0 if report.ok else 1)


@app.command("rescreen")
def rescreen_command(
    site: str = typer.Option("", "--site", help="Only this site id (default: every site)."),
    apply: bool = typer.Option(
        False, "--apply", help="Write the new screening. Without it this is a dry run."
    ),
    include_trashed: bool = typer.Option(
        False, "--include-trashed", help="Also re-screen mail in local Trash (not purged mail)."
    ),
    db: str = typer.Option(
        "", "--db", help="Use this database file instead of the configured one (e.g. a copy)."
    ),
    all_statuses: bool = typer.Option(
        False,
        "--all-statuses",
        help="Also apply a site's catch-all verdicts (POTENTIAL_SPAM/ISSUE) to mail "
        "that is currently AI-readable. Off by default.",
    ),
    show: int = typer.Option(40, "--show", help="List up to this many changed messages."),
) -> None:
    """Re-run spam screening and category rules (e.g. GitHub) over stored mail.

    Use after updating MailForge or changing site vocabulary, category rules or
    learned spam examples. Human decisions are never overridden, and mail that
    is withheld from AI is never released to it here. Idempotent: a second
    --apply changes nothing.
    """
    from pathlib import Path

    from .config import load_settings
    from .db.store import open_store
    from .rescreen import rescreen

    settings = load_settings()
    path = Path(db).expanduser() if db else settings.resolved_db_path()
    if not path.exists():
        typer.secho(f"No database at {path}", fg="red")
        raise typer.Exit(code=2)
    store = open_store(path)
    report = rescreen(
        store, settings, site=site.strip().lower() or None, dry_run=not apply,
        include_trashed=include_trashed, all_statuses=all_statuses,
    )
    typer.echo(f"Database: {path}")
    typer.echo(f"Re-screened {report.examined} message(s) (human/model decisions skipped).")
    statuses = sorted(set(report.before) | set(report.after))
    typer.echo(f"  {'status':<16}{'before':>8}{'after':>8}")
    for status in statuses:
        typer.echo(f"  {status:<16}{report.before[status]:>8}{report.after[status]:>8}")
    if report.categories:
        typer.echo(
            "Rule categories: "
            + ", ".join(f"{k} {v}" for k, v in sorted(report.categories.items()))
        )
    for (before, after), n in sorted(report.transitions().items()):
        typer.echo(f"  {before} -> {after}: {n}")
    for change in report.changes[: max(0, show)]:
        typer.echo(
            f"  #{change.message_id:>6} {change.account:<12} {change.before} -> {change.after}"
            f"  {change.from_addr[:40]}  {change.subject[:60]}"
        )
    if len(report.changes) > show:
        typer.echo(f"  ... and {len(report.changes) - show} more")
    if report.kept_readable:
        typer.echo(
            f"{len(report.kept_readable)} AI-readable message(s) matched only a catch-all "
            "verdict; left unchanged (see --all-statuses)."
        )
    if report.kept_withheld:
        typer.echo(
            f"{len(report.kept_withheld)} withheld message(s) would now be AI-readable; "
            "left withheld (mark them content-related in the UI if they are)."
        )
    if apply:
        typer.secho("Applied." if report.applied else "Nothing to change.", fg="green")
    else:
        typer.secho("Dry run - pass --apply to write.", fg="yellow")


# --------------------------------------------------------------------------- #
# Triage: search, tags, states, Trash recovery, tax exports
# --------------------------------------------------------------------------- #
def _open_triage_store():
    from .config import load_settings
    from .db.store import open_store

    settings = load_settings()
    return settings, open_store(settings.resolved_db_path())


def _short(text: object, n: int = 30) -> str:
    return " ".join(str(text or "").split())[:n]


@app.command("triage-backfill")
def triage_backfill_command() -> None:
    """Build the search index, previews and rule tags for stored mail (local,
    no model, nothing sent to a mail server). Safe to run again."""
    import time

    settings, store = _open_triage_store()
    start = time.perf_counter()

    def progress(stage: str, done: int, total: int) -> None:
        typer.echo(f"  {stage} {done}/{total}", err=True)

    out = store.triage_backfill(progress)
    typer.echo(f"Backfill: {out} in {time.perf_counter() - start:.1f} s")
    typer.echo(f"States: {store.state_counts(include_hidden=True)}")
    typer.echo(f"Tags: {store.tag_totals()}")


@app.command("search")
def search_command(
    query: str = typer.Argument(..., help='Words, "phrases", from:, tag:, has:attachment, before:, after:'),
    newest: bool = typer.Option(False, "--newest", help="Newest first instead of best match."),
    limit: int = typer.Option(20, "--limit", help="Rows to list (subjects cut to 30 characters)."),
) -> None:
    """Search stored mail the way the search box does."""
    from .triage.search import search

    _settings, store = _open_triage_store()
    res = search(store, query, order="newest" if newest else "relevance", limit=300)
    typer.echo(f"{len(res.ids)}{'+' if res.truncated else ''} result(s) in {res.elapsed_ms:.1f} ms")
    for mid in res.ids[:limit]:
        row = store.get_message(mid)
        typer.echo(f"  #{mid:>6}  {str(row['received_at'])[:10]}  {_short(row['subject'])}")


@app.command("tag-cost")
def tag_cost_command(
    price_in: float = typer.Option(0.0, "--price-in", help="USD per million input tokens (API route)."),
    price_out: float = typer.Option(0.0, "--price-out", help="USD per million output tokens."),
) -> None:
    """What a model pass over the queued (uncertain) mail would send and cost.
    Sends nothing."""
    from .triage.model_tagger import EXCERPT_CHARS, estimate

    settings, store = _open_triage_store()
    est = estimate(store)
    cost = est["prompt_tokens"] / 1e6 * price_in + est["output_tokens"] / 1e6 * price_out
    typer.echo(
        f"Queued for a model: {est['queued']} (eligible {est['eligible']}; held or quarantined "
        f"mail is never sent). Batches: {est['batches']}. About {est['prompt_tokens']} input + "
        f"{est['output_tokens']} output tokens (sender, subject, first {EXCERPT_CHARS} characters, "
        "attachment names)."
    )
    route = settings.tagging.model_route
    typer.echo(f"Route: {route}; model tagging is {'ON' if settings.tagging.model_enabled else 'OFF'}.")
    if price_in or price_out:
        typer.echo(f"Estimated cost at the given prices: {cost:.4f} USD")
    elif route == "local":
        typer.echo("Local route: no per-token cost.")


def _accounts(settings, only: str):
    accts = list(settings.imap_accounts or [])
    if only:
        accts = [a for a in accts if a.name == only]
        if not accts:
            raise typer.BadParameter(f"no mailbox named {only!r}")
    return accts


@app.command("trash-scan")
def trash_scan_command(
    account: str = typer.Option("", "--account", help="Only this mailbox."),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable summary."),
) -> None:
    """READ-ONLY: per mailbox, what is in the provider's Trash and Junk, which of
    it looks like receipts/payments/invoices/tax, what MailForge's own Trash
    holds, and what the provider already purged. Changes nothing anywhere."""
    import json as _json

    from .mail import folders as F
    from .mail.retention import retention_days
    from .triage import recovery as R

    settings, store = _open_triage_store()
    reports = [F.scan_trash(store, a) for a in _accounts(settings, account)]
    days = retention_days(settings)
    local = R.local_trash_candidates(store)
    queue = {int(r["id"]): r["due_at"] for r in store.trash_queue(retention_days=days)}
    out = {
        "provider": [R.summarize(r) for r in reports],
        "gone": R.gone_from_provider(store, reports),
        "local_trash": {
            "retention_days": days,
            "money_candidates": len(local),
            "confident": sum(1 for c in local if R.classify_local(c)),
            "earliest_due": min((str(queue.get(c["id"]) or "") for c in local), default=""),
            "by_account": {a: sum(1 for c in local if c["account"] == a)
                           for a in sorted({c["account"] for c in local})},
        },
    }
    if as_json:
        typer.echo(_json.dumps(out, indent=2, ensure_ascii=False))
        return
    for p in out["provider"]:
        typer.echo(f"{p['account']}: Trash {p['trash_folder'] or '-'} {p['trash_total']} "
                   f"({p['trash_oldest']}..{p['trash_newest']}), Junk {p['junk_total']}; "
                   f"money mail {p['money_finds']} ({p['confident']} confident) {p['by_tag']}"
                   + (f" ERROR {p['error']}" if p["error"] else ""))
    for name, g in out["gone"].items():
        typer.echo(f"{name}: sent to provider Trash by MailForge {g['shredded_here_and_sent_to_trash']}, "
                   f"gone {g['gone']} (received {g['gone_received_from']}..{g['gone_received_to']}), "
                   f"looked like money mail {g['gone_money_by_subject']}")
    typer.echo(f"MailForge Trash: {out['local_trash']}")


@app.command("trash-restore")
def trash_restore_command(
    go: bool = typer.Option(False, "--go", help="Move mail. Without it: dry run."),
    account: str = typer.Option("", "--account", help="Only this mailbox."),
    log_path: str = typer.Option("", "--log", help="JSONL log of every move (default: data dir)."),
) -> None:
    """Bring deleted money mail back. Confident Receipt -> Receipts folder,
    Payment -> Payments, Invoice/Tax -> Inbox, by UID MOVE out of Trash (never
    a copy-and-delete, never an expunge). Uncertain finds go to "Found in
    Trash" for review. MailForge's own Trash is restored the same way."""
    from pathlib import Path

    from .mail import folders as F
    from .paths import data_dir
    from .triage import recovery as R
    from .triage.tags import CONFIDENT

    settings, store = _open_triage_store()
    path = Path(log_path) if log_path else data_dir() / "restored.jsonl"
    for acct in _accounts(settings, account):
        rep = F.scan_trash(store, acct)
        s = R.summarize(rep)
        typer.echo(f"{acct.name}: {s['confident']} confident, {s['uncertain']} to review"
                   + (f" ERROR {rep.error}" if rep.error else ""))
        if go and rep.finds and not rep.error:
            stats = F.restore_from_trash(store, settings, acct, rep.finds, log_path=path,
                                         threshold=CONFIDENT,
                                         ingest=R.make_ingester(store, settings, acct))
            typer.echo(f"  moved {stats['moved']}, review {stats['review']}, "
                       f"skipped {stats['skipped']}, errors {len(stats['errors'])}")
    local = R.local_trash_candidates(store)
    typer.echo(f"MailForge Trash: {sum(1 for c in local if R.classify_local(c))} confident, "
               f"{sum(1 for c in local if not R.classify_local(c))} left for review")
    if go:
        typer.echo(f"  {R.restore_local(store, local, log_path=path)}")
        typer.echo(f"Log: {path}")
    else:
        typer.secho("Dry run: pass --go to move.", fg="yellow")


@app.command("trash-restore-undo")
def trash_restore_undo_command(
    log_path: str = typer.Option(..., "--log", help="The JSONL log written by trash-restore."),
    account: str = typer.Option("", "--account", help="Only this mailbox."),
) -> None:
    """Reverse trash-restore: provider moves go back to Trash (Message-ID
    checked first); local restores go back to MailForge's Trash."""
    from pathlib import Path

    from .mail import folders as F
    from .triage import recovery as R

    settings, store = _open_triage_store()
    for acct in _accounts(settings, account):
        typer.echo(f"{acct.name}: {F.undo_restore(acct, Path(log_path), store=store)}")
    typer.echo(f"local: {R.undo_local(store, Path(log_path))} back in Trash")


@app.command("taxes-export")
def taxes_export_command(
    year: int = typer.Option(..., "--year"),
    out: str = typer.Option(..., "--out", help="File to write (.csv or .zip)."),
) -> None:
    """Receipts, Payments, Tax and Statements of one year: a CSV, or a zip with
    the CSV, the messages (.eml) and their PDF attachments. Local only."""
    from pathlib import Path

    from .triage import taxes as T

    _settings, store = _open_triage_store()
    ty = T.tax_year(store, year)
    target = Path(out)
    if target.suffix.lower() == ".zip":
        target.write_bytes(T.to_zip(store, ty))
    else:
        target.write_text(T.to_csv(ty), encoding="utf-8")
    typer.echo(f"{len(ty.rows)} message(s) -> {target}; totals {ty.totals} ({T.UNVERIFIED_NOTE})")
