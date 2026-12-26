"""Settings > Privacy and safety: what is screened, what leaves, how deleting works, who can sign in."""

from __future__ import annotations

import logging
from typing import Any

from ... import settings_kit as kit
from ._ctx import Ctx

log = logging.getLogger(__name__)

TITLE = "Privacy and safety"
ICON = "shield"
HINT = "Deleting, allowed domains, sign-in, backups"
INTRO = "How long deleted mail is kept, who you can write to, who can open the app, and how mail is checked."


def render(ctx: Ctx) -> None:
    settings, store = ctx.settings, ctx.store
    sec = getattr(settings, "security", None)
    if sec is None:
        kit.empty("Not available")
        return

    def csv_setter(attr: str):
        def _set(v: str) -> None:
            old = set(getattr(sec, attr))
            kit.persist(settings, lambda: setattr(sec, attr, set(kit.parse_csv(v))),
                        lambda: setattr(sec, attr, old))
        return _set

    with kit.section("Deleting mail", "Deleting a message always removes it from this app. These choices "
                     "decide what happens to the copy on your mail server, and how long deleted mail is "
                     "kept first. Spam is deleted on the next sweep.", id="privacy-deleting"):
        def set_mode(v: str) -> None:
            if v not in {"off", "trash", "expunge"}:
                raise ValueError(f"unknown delete mode: {v}")
            old = sec.server_delete_mode
            kit.persist(settings, lambda: setattr(sec, "server_delete_mode", v),
                        lambda: setattr(sec, "server_delete_mode", old))

        def set_days(v: int) -> None:
            old = sec.trash_retention_days
            kit.persist(settings, lambda: setattr(sec, "trash_retention_days", max(0, int(v))),
                        lambda: setattr(sec, "trash_retention_days", old))

        with kit.card():
            kit.select_row("On the mail server", "What happens to the copy there.", id="privacy-delete-mode", options={
                "trash": "Move to the provider's Trash (recoverable there)",
                "expunge": "Delete from the mail server for good",
                "off": "Never touch the mail server"}, value=str(sec.server_delete_mode), on_save=set_mode)
            kit.number_row("Keep deleted mail for (days)", "Before it is removed for good.",
                           id="privacy-trash-days", value=int(sec.trash_retention_days), minimum=0,
                           maximum=3650, on_save=set_days)
        try:
            from ....mail.retention import retention_days as _days

            held = len(store.trash_queue(retention_days=_days(settings)))
            kit.tag(f"{held} mail{'s' if held != 1 else ''} waiting to be deleted: see Spam and held.", "p", "set-note")
        except Exception as e:  # noqa: BLE001
            log.debug("trash queue count unavailable: %s", e)

    with kit.section("Recipient and link lists", "Domains, separated by commas. Leave empty for no extra rule.",
                     id="privacy-lists"):
        with kit.card():
            kit.text_row("Allowed recipient domains", "When set, you can only send to these.",
                         id="privacy-recipient-allow", value=kit.csv_text(sec.recipient_allowlist_domains),
                         on_save=csv_setter("recipient_allowlist_domains"))
            kit.text_row("Blocked recipient domains", "You can never send to these.", id="privacy-recipient-block",
                         value=kit.csv_text(sec.recipient_block_domains),
                         on_save=csv_setter("recipient_block_domains"))
            kit.text_row("Trusted link domains", "Links to these are not flagged.", id="privacy-link-allow",
                         value=kit.csv_text(sec.link_allowlist_domains),
                         on_save=csv_setter("link_allowlist_domains"))

    _signin()

    _backups(store)

    with kit.section("Activity log", "", id="privacy-records"):
        with kit.card():
            with kit.row("Everything MailForge did", "A list that shows if an entry was changed later.",
                         id="privacy-activity"):
                kit.link_button("Open the log", "/settings/privacy/activity")

    _screening(store, sec)


def _screening(store: Any, sec: Any) -> None:
    """How mail is checked. Nothing here can be changed on this page, so nothing looks like a setting."""
    try:
        count = int(store.quarantined_count())
    except Exception as e:  # noqa: BLE001
        log.warning("could not load quarantined message count: %s", e)
        count = None
    thr = getattr(sec, "quarantine_threshold", None)
    size = getattr(sec, "attachment_max_bytes", None)
    num = getattr(sec, "attachment_max_count", None)
    on = bool(getattr(sec, "quarantine_enabled", False))
    each = f"{size / (1024 * 1024):.0f} MB each" if isinstance(size, (int, float)) and size else "unknown"
    many = f"{num} per mail" if isinstance(num, (int, float)) and num else "unknown"
    with kit.section("How mail is checked", "Mail that looks like an attempt to instruct an AI is held. No AI or "
                     "connected program sees it until you release it. These are fixed in the config file.",
                     id="privacy-quarantine"):
        if not on:
            kit.band("bad", "Held mail is off: suspicious mail is not held back from the AI. Turn it on in the "
                            "config file (security.quarantine_enabled).", id="privacy-quarantine-off")
        with kit.facts():
            kit.fact("Held mail", "On" if on else "Off", id="privacy-quarantine-gate")
            kit.fact("Strictness", f"{thr:.2f}" if isinstance(thr, (int, float)) else "unknown",
                     id="privacy-quarantine-threshold", hint="Mail that scores this or more is held. Lower is stricter.")
            kit.fact("Attachment limits", f"{each}, {many}", id="privacy-attachments",
                     hint="Larger or more numerous attachments are skipped.")
            kit.fact("Held right now", str(count) if count is not None else "unavailable", id="privacy-quarantined-now")
        if count:
            with kit.actions():
                kit.link_button("See held mail", "/spam")


def _backups(store: Any) -> None:
    from nicegui import run

    from .... import backup

    db = getattr(store, "db_path", None)
    with kit.section("Backups", "A checked copy of the mail database, made once a day and before every new "
                     "version, kept beside the database. Files on drafts are in it; attachments of "
                     "received mail and passwords are not. Mail you erased "
                     "for good stays in older copies until they rotate out (about a week).", id="privacy-backups-s"):
        with kit.card():
            snaps = backup.list_snapshots(db) if db else []
            newest = snaps[0] if snaps else None
            when = newest.made.astimezone().strftime("%d %b %Y, %H:%M") if newest else "none yet"
            with kit.row("Daily copies", f"{len(snaps)} kept, newest: {when}.", id="privacy-backups"):
                from datetime import datetime, timedelta, timezone

                old = bool(newest) and datetime.now(timezone.utc) - newest.made > timedelta(days=2)
                kit.pill("ok" if newest and not old else "warn",
                         "None yet" if not newest else "Older than 2 days" if old else "OK")
                kit.button("Back up now", "secondary", on_click=lambda: _now())
        res = kit.result(id="privacy-backup-result")
        kit.tag("To put one back, stop MailForge and run this in a terminal:", "p", "set-note")
        kit.command("mailforge restore", id="privacy-restore")

    async def _now() -> None:
        kit.say(res, "Copying...", None)
        try:
            snap = await run.io_bound(backup.create, db, "manual")
        except backup.BackupError as e:
            kit.say(res, f"No backup was made: {e}", False)
            return
        kit.say(res, f"Saved {snap.path.name} ({snap.size / 1048576:.1f} MB), checked.", True)


def _signin() -> None:
    from ... import pin_auth

    with kit.section("Sign-in", "Who can open MailForge in a browser.", id="privacy-signin"):
        with kit.card():
            is_set = pin_auth.pin_is_set()
            with kit.row("PIN or password", "Asked for in the browser before any mail is shown." if is_set else
                         "Not set: a browser gets in with the sign-in link from this computer only.", id="privacy-pin"):
                kit.pill("ok" if is_set else "warn", "Set" if is_set else "Not set")
        kit.tag("It can only be changed on the computer MailForge runs on. In a terminal:", "p", "set-note")
        kit.command("mailforge ui-pin set", id="privacy-pin-set")
        if is_set:
            kit.command("mailforge ui-pin clear", id="privacy-pin-clear")
