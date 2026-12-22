"""Mailbox add/remove — the single code path that creates an inbox.

Adding a mailbox has to touch three stores that must agree, or the listener
silently does nothing:

  * ``config.toml`` — the ``[[imap_accounts]]`` entry :func:`runtime.run_serve`
    iterates over to start listeners.
  * the OS keyring — ``mailforge.imap.<name>`` for the listener AND
    ``mailforge.smtp.<username>`` for the send path. The two are keyed
    differently on purpose (see ``secrets.py``); writing only one produces a
    mailbox that receives but cannot reply.
  * the ``accounts`` DB row — what the Settings "Inbox Coverage" panel reads.
    :class:`~mailforge.mail.imap_listener.IMAPListener` upserts this itself
    at startup, so the write here only makes the new inbox visible in the UI
    before the service restarts; failing it is not fatal.

Every caller (CLI, Settings page, external credential tooling) funnels through
:func:`add_account` so that three-way write and its validation stay identical.

Secrets are written only after every validation passes, and are rolled back if
the config write fails — a failed add never leaves a credential behind
(invariant §0.5: credentials never land anywhere but the keyring).
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

from . import secrets as secrets_mod
from .config import IMAPAccount, SMTPAccount
from .paths import config_file

if TYPE_CHECKING:
    from .config import Settings

log = logging.getLogger(__name__)

# The account label becomes a keyring service name and a DB primary key, so it
# stays deliberately boring: no spaces, slashes, or leading punctuation.
_ACCOUNT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
# Deliberately permissive — this catches typos ("sam@", "sam"), not RFC 5322
# exotica. The IMAP server is the real authority on whether the mailbox exists.
_USERNAME_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

AUTH_METHODS = ("password", "xoauth2")


def _smtp_guess(imap_host: str) -> str:
    """Best-effort SMTP host for the FIRST mailbox, from its IMAP host.

    Most providers mirror ``imap.<domain>`` / ``smtp.<domain>``. This only
    seeds the global relay when none exists yet; it is editable in Settings and
    can always be overridden per account.
    """
    host = (imap_host or "").strip().lower()
    if host.startswith("imap."):
        return "smtp." + host[len("imap."):]
    return host


class AccountError(ValueError):
    """A mailbox could not be added/removed. Message is safe to show a user."""


def _norm_name(name: str) -> str:
    value = (name or "").strip().lower()
    if not value:
        raise AccountError("Account label is required.")
    if not _ACCOUNT_NAME_RE.match(value):
        raise AccountError(
            "Account label must be lowercase letters/digits, optionally with "
            "'.', '-' or '_' (e.g. 'support')."
        )
    return value


def _norm_username(username: str) -> str:
    value = (username or "").strip()
    if not value:
        raise AccountError("Email address is required.")
    if not _USERNAME_RE.match(value):
        raise AccountError(f"'{value}' does not look like an email address.")
    return value


def _norm_port(port: object, label: str) -> int:
    try:
        value = int(port)
    except (TypeError, ValueError):
        raise AccountError(f"{label} must be a number.") from None
    if not 1 <= value <= 65535:
        raise AccountError(f"{label} must be between 1 and 65535.")
    return value


def validate_new_account(
    settings: "Settings",
    *,
    name: str,
    username: str,
    site_id: str,
    imap_host: str,
    imap_port: object = 993,
    auth_method: str = "password",
) -> dict:
    """Normalise and check a prospective mailbox against the live config.

    Pure — touches no keyring, no disk. Split out from :func:`add_account` so a
    UI can validate a form (or a "Test connection" button) without committing.
    Raises :class:`AccountError` with a user-facing message on the first problem.
    """
    clean_name = _norm_name(name)
    clean_username = _norm_username(username)

    for existing in settings.imap_accounts:
        if existing.name.lower() == clean_name:
            raise AccountError(f"Account label '{clean_name}' already exists.")
        if existing.username.lower() == clean_username.lower():
            raise AccountError(f"Mailbox '{clean_username}' is already configured.")

    site = str(site_id or "").strip().lower()
    if site not in settings.sites:
        known = ", ".join(settings.sites) or "(none configured)"
        raise AccountError(f"Unknown site '{site}'. Configured sites: {known}.")

    host = (imap_host or "").strip()
    if not host:
        raise AccountError("IMAP host is required.")

    method = (auth_method or "password").strip().lower()
    if method not in AUTH_METHODS:
        raise AccountError(f"Auth method must be one of: {', '.join(AUTH_METHODS)}.")

    return {
        "name": clean_name,
        "username": clean_username,
        "site_id": site,
        "imap_host": host,
        "imap_port": _norm_port(imap_port, "IMAP port"),
        "auth_method": method,
    }


def test_imap_login(
    host: str,
    port: object,
    username: str,
    secret: str,
    auth_method: str = "password",
) -> None:
    """Prove the credential actually logs in. Raises :class:`AccountError`.

    Mirrors ``imap_listener._login`` exactly (same client, same auth calls) so a
    pass here means the listener will connect too — not merely that the host
    resolves.
    """
    from .mail.imap_listener import open_mailbox

    if not secret:
        raise AccountError("No password/token to test.")
    checked_port = _norm_port(port, "IMAP port")
    try:
        with open_mailbox((host or "").strip(), checked_port, timeout=20) as mailbox:
            if (auth_method or "password").strip().lower() == "xoauth2":
                mailbox.xoauth2(username, secret)
            else:
                mailbox.login(username, secret)
    except Exception as e:  # noqa: BLE001 - imap_tools/imaplib/ssl/socket all land here
        # Server errors arrive as b'[AUTHENTICATIONFAILED] ...'; keep it short and
        # never echo the credential back.
        detail = str(e).strip().strip("[]") or e.__class__.__name__
        if "AUTHENTICATIONFAILED" in detail.upper() or "invalid credentials" in detail.lower():
            detail = "the server refused the address or password"
        raise AccountError(f"IMAP login failed: {detail[:160]}") from None


def test_smtp_login(
    host: str,
    port: object,
    username: str,
    secret: str,
    starttls: bool = True,
) -> None:
    """Prove the outgoing server accepts the credential: connect, EHLO, STARTTLS (when
    on) and AUTH, then QUIT. No message is sent. Raises :class:`AccountError`."""
    import smtplib
    import ssl

    if not secret:
        raise AccountError("No password/token to test.")
    checked = _norm_port(port, "SMTP port")
    server = None
    try:
        if checked == 465:
            server = smtplib.SMTP_SSL((host or "").strip(), checked, timeout=20,
                                      context=ssl.create_default_context())
        else:
            server = smtplib.SMTP((host or "").strip(), checked, timeout=20)
        server.ehlo()
        if starttls and checked != 465:
            server.starttls(context=ssl.create_default_context())
            server.ehlo()
        server.login(username, secret)
    except smtplib.SMTPAuthenticationError as e:
        detail = (e.smtp_error or b"").decode("utf-8", "replace").strip() or "the server refused the login"
        raise AccountError(f"Outgoing mail login failed: {detail[:160]}") from None
    except Exception as e:  # noqa: BLE001 - smtplib/ssl/socket all land here
        detail = str(e).strip() or e.__class__.__name__
        raise AccountError(f"Outgoing mail server check failed: {detail[:160]}") from None
    finally:
        if server is not None:
            try:
                server.quit()
            except Exception:  # noqa: BLE001
                pass


def check_credentials(
    imap_host: str,
    imap_port: object,
    username: str,
    secret: str,
    *,
    auth_method: str = "password",
    smtp_host: str = "",
    smtp_port: object = 587,
    smtp_starttls: bool = True,
    smtp_secret: str | None = None,
) -> None:
    """The wizard's Test: IMAP login, then (when an outgoing server is given) SMTP
    EHLO/AUTH. Nothing is saved and no mail is sent."""
    test_imap_login(imap_host, imap_port, username, secret, auth_method)
    if (smtp_host or "").strip() and (auth_method or "password").strip().lower() == "password":
        test_smtp_login(smtp_host, smtp_port, username, smtp_secret or secret, smtp_starttls)


def add_account(
    settings: "Settings",
    *,
    name: str,
    username: str,
    site_id: str,
    imap_host: str,
    imap_secret: str,
    imap_port: object = 993,
    auth_method: str = "password",
    smtp_secret: str | None = None,
    smtp_host: str = "",
    smtp_port: object = 587,
    smtp_starttls: bool = True,
) -> IMAPAccount:
    """Add one mailbox: keyring + config.toml + DB row, or nothing at all.

    ``smtp_secret`` defaults to ``imap_secret`` (the usual single-password
    mailbox). ``smtp_host`` empty => this mailbox sends through the global
    ``[smtp]`` relay under its own username (see ``Settings.smtp_for_account``).

    Mutates and saves ``settings``. Returns the created account.
    """
    from .db.store import open_store

    fields = validate_new_account(
        settings,
        name=name,
        username=username,
        site_id=site_id,
        imap_host=imap_host,
        imap_port=imap_port,
        auth_method=auth_method,
    )
    if not imap_secret:
        raise AccountError("IMAP password or OAuth2 token is required.")

    override_host = (smtp_host or "").strip()
    account = IMAPAccount(
        name=fields["name"],
        site_id=fields["site_id"],
        host=fields["imap_host"],
        port=fields["imap_port"],
        username=fields["username"],
        auth_method=fields["auth_method"],
        smtp_host=override_host,
        smtp_port=_norm_port(smtp_port, "SMTP port"),
        smtp_starttls=bool(smtp_starttls),
    )

    # First mailbox ever? Seed the global relay so the send path has an identity.
    created_relay = settings.smtp is None
    if created_relay:
        settings.smtp = SMTPAccount(
            host=override_host or _smtp_guess(fields["imap_host"]),
            port=_norm_port(smtp_port, "SMTP port"),
            username=fields["username"],
            starttls=bool(smtp_starttls),
        )

    settings.imap_accounts.append(account)
    try:
        settings.assert_invariants()
    except Exception as e:
        settings.imap_accounts.remove(account)
        if created_relay:
            settings.smtp = None
        raise AccountError(str(e)) from None

    # Three stores, written in this order, each undone if a later one fails:
    #   keyring -> DB row -> config.toml (the file the service starts listeners from, so
    #   last: until it is written the mailbox does not exist). A failure anywhere leaves
    #   all three as they were.
    prior_imap = secrets_mod.get_secret("imap", fields["name"])
    prior_smtp = secrets_mod.get_secret("smtp", fields["username"])
    cfg_path = config_file()
    try:
        prior_cfg: bytes | None = cfg_path.read_bytes()
    except FileNotFoundError:
        prior_cfg = None
    except OSError as e:
        _undo_memory(settings, account, created_relay)
        raise AccountError(f"Could not read the settings file: {e.__class__.__name__}") from None
    row_written = False
    try:
        secrets_mod.set_imap_secret(fields["name"], imap_secret)
        secrets_mod.set_smtp_secret(fields["username"], smtp_secret or imap_secret)
        row_written = True  # set first: the upsert may commit before a later step in it fails
        _write_account_row(settings, fields)
        path = settings.save_added_account(account, settings.smtp if created_relay else None)
    except Exception as e:
        _undo_memory(settings, account, created_relay)
        _restore_secret("imap", fields["name"], prior_imap)
        _restore_secret("smtp", fields["username"], prior_smtp)
        if row_written:
            _drop_account_row(settings, fields["name"])
        _restore_config(cfg_path, prior_cfg)
        raise AccountError(f"Could not save mailbox: {e}") from None

    log.info("Added mailbox %s (%s) to %s", fields["username"], fields["name"], path)
    return account


def _undo_memory(settings: "Settings", account: IMAPAccount, created_relay: bool) -> None:
    if account in settings.imap_accounts:
        settings.imap_accounts.remove(account)
    if created_relay:
        settings.smtp = None


def _write_account_row(settings: "Settings", fields: dict) -> None:
    from .agents.store import drop_mailbox_grants
    from .db.store import open_store

    with open_store(settings.resolved_db_path()) as store:
        store.upsert_account(
            fields["name"], "imap", fields["imap_host"], fields["imap_port"],
            fields["username"], fields["site_id"],
        )
        # A mailbox added under the name of a hand-removed one starts bare.
        drop_mailbox_grants(store, fields["name"])


def _drop_account_row(settings: "Settings", name: str) -> None:
    """Take back the row this add made. A row that existed before (a re-added mailbox keeps
    its history) is left: it only exists here when the add created it."""
    try:
        from .db.store import open_store

        with open_store(settings.resolved_db_path()) as store:
            store.conn.execute(
                "DELETE FROM accounts WHERE name=? AND NOT EXISTS "
                "(SELECT 1 FROM messages WHERE messages.account_id = accounts.id)", (name,))
            store.conn.commit()
    except Exception as e:  # noqa: BLE001 - rollback is best-effort
        log.warning("Could not roll back the account row for %s: %s", name, e)


def _restore_config(path, prior: bytes | None) -> None:
    """Put config.toml back byte for byte (absent stays absent)."""
    try:
        if prior is None:
            path.unlink(missing_ok=True)
        else:
            from .config import Settings as _S

            _S._write_text(path, prior.decode("utf-8"), newline="")
    except Exception as e:  # noqa: BLE001
        log.warning("Could not restore the settings file: %s", e)


def remove_account(
    settings: "Settings",
    name: str,
    *,
    purge_secrets: bool = True,
    purge_failures: list[str] | None = None,
) -> IMAPAccount:
    """Remove a mailbox from config.toml and (by default) forget its secrets.

    Message history is deliberately KEPT: the ``accounts``/``messages`` rows stay
    so the audit trail and past threads survive re-adding the same mailbox. A failed
    secret purge never undoes the removal: the exception class name is appended to
    ``purge_failures`` (when given) and logged.
    """
    target = (name or "").strip().lower()
    account = next(
        (a for a in settings.imap_accounts if a.name.lower() == target), None
    )
    if account is None:
        raise AccountError(f"No mailbox named '{name}' is configured.")

    settings.imap_accounts.remove(account)
    try:
        settings.assert_invariants()
        settings.save_removed_account(account.name)
    except Exception as e:
        settings.imap_accounts.append(account)
        raise AccountError(f"Could not remove mailbox: {e}") from None

    if purge_secrets:
        try:
            secrets_mod.delete_secret("imap", account.name)
            # Only if no surviving mailbox still sends as this identity.
            if not any(
                a.username.lower() == account.username.lower() for a in settings.imap_accounts
            ):
                secrets_mod.delete_secret("smtp", account.username)
        except Exception as e:  # noqa: BLE001 - the mailbox IS removed; say what is left
            log.warning("credential purge for %s failed: %s", account.name, e.__class__.__name__)
            if purge_failures is not None:
                purge_failures.append(e.__class__.__name__)
    log.info("Removed mailbox %s (%s); message history retained.", account.username, account.name)
    return account


def _restore_secret(kind: str, key: str, prior: object) -> None:
    """Put a keyring entry back the way it was (absent stays absent)."""
    try:
        if prior is None:
            secrets_mod.delete_secret(kind, key)
        else:
            secrets_mod.set_secret(kind, key, prior)  # type: ignore[arg-type]
    except Exception as e:  # noqa: BLE001 - rollback is best-effort
        log.warning("Could not roll back %s secret for %s: %s", kind, key, e)


def set_account_password(
    settings: "Settings",
    name: str,
    imap_secret: str,
    smtp_secret: str | None = None,
    *,
    also_smtp: bool = False,
) -> tuple[IMAPAccount, str]:
    """Replace the stored credentials of an EXISTING mailbox (config untouched).

    This is the "I changed my mail password" / "the credential store was reset"
    path: ``config.toml`` and the message database stay as they are, only the
    keyring entries ``mailforge.imap.<name>`` and ``mailforge.smtp.<username>``
    are touched.

    The IMAP secret is always replaced. The SMTP secret is replaced when
    ``smtp_secret`` is given, or when ``also_smtp`` says it is the same password;
    otherwise an SMTP secret that already exists is KEPT (it may be a distinct
    app password) and one that is missing (after ``unlock reset``) is filled with
    the IMAP secret. Returns ``(account, smtp_action)`` with ``smtp_action`` one of
    ``"set"``, ``"filled"`` or ``"kept"``.
    """
    target = (name or "").strip().lower()
    account = next((a for a in settings.imap_accounts if a.name.lower() == target), None)
    if account is None:
        raise AccountError(f"No mailbox named '{name}' is configured.")
    if not imap_secret:
        raise AccountError("IMAP password or OAuth2 token is required.")
    prior_imap = secrets_mod.get_secret("imap", account.name)
    prior_smtp = secrets_mod.get_secret("smtp", account.username)
    if smtp_secret:
        action, new_smtp = "set", smtp_secret
    elif also_smtp:
        action, new_smtp = "set", imap_secret
    elif prior_smtp is None:
        action, new_smtp = "filled", imap_secret
    else:
        action, new_smtp = "kept", None
    try:
        secrets_mod.set_imap_secret(account.name, imap_secret)
        if new_smtp is not None:
            secrets_mod.set_smtp_secret(account.username, new_smtp)
    except Exception as e:  # noqa: BLE001 - keyring backends raise many types
        _restore_secret("imap", account.name, prior_imap)
        _restore_secret("smtp", account.username, prior_smtp)
        raise AccountError(f"Could not save the credential: {type(e).__name__}") from None
    log.info("Updated stored credential for mailbox %s (%s).", account.username, account.name)
    return account, action
