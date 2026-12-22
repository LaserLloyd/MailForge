"""Settings > Privacy and data: what is screened, what leaves, how deleting works, who can sign in."""

from __future__ import annotations

import logging
from typing import Any

from nicegui import ui

from ... import settings_kit as kit
from ._ctx import Ctx

log = logging.getLogger(__name__)

TITLE = "Privacy and data"
ICON = "shield"
INTRO = "What MailForge screens, where mail may go, how deleting works and who can open the app."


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

    _screening(store, sec)

    with kit.section("Links and recipients", "Domains, separated by commas. Leave empty for no extra rule.",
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
            kit.select_row("On the mail server", "", id="privacy-delete-mode", options={
                "trash": "Move to the provider's Trash (recoverable there)",
                "expunge": "Delete from the mail server for good",
                "off": "Never touch the mail server"}, value=str(sec.server_delete_mode), on_save=set_mode)
            kit.number_row("Keep deleted mail for (days)", "Before it is removed for good.",
                           id="privacy-trash-days", value=int(sec.trash_retention_days), minimum=0,
                           maximum=3650, on_save=set_days)
        try:
            from ....mail.retention import retention_days as _days

            held = len(store.trash_queue(retention_days=_days(settings)))
            ui.label(f"{held} message(s) are waiting to be deleted. See Spam.").classes("set-note")
        except Exception as e:  # noqa: BLE001
            log.debug("trash queue count unavailable: %s", e)

    _signin()

    _backups(store)

    with kit.section("Records", "", id="privacy-records"):
        with kit.card():
            with kit.row("Activity log", "Everything MailForge did, in a tamper-evident list.",
                         id="privacy-activity"):
                ui.link("Open the log", "/settings/privacy/activity").classes("btn-secondary")


def _screening(store: Any, sec: Any) -> None:
    with kit.section("Quarantine", "Quarantined messages are never shown to any AI or connected tool until "
                     "you release them from the inbox.", id="privacy-quarantine"):
        try:
            count = int(store.quarantined_count())
        except Exception as e:  # noqa: BLE001
            log.warning("could not load quarantined message count: %s", e)
            count = None
        thr = getattr(sec, "quarantine_threshold", None)
        size = getattr(sec, "attachment_max_bytes", None)
        num = getattr(sec, "attachment_max_count", None)
        with kit.card():
            with kit.row("Quarantine gate", "Holds mail that looks like an attempt to instruct an AI.",
                         id="privacy-quarantine-gate"):
                on = bool(getattr(sec, "quarantine_enabled", False))
                kit.pill("ok" if on else "bad", "On" if on else "Off")
            with kit.row("Strictness", "Mail scoring at or above this is held. Set in the config file.",
                         id="privacy-quarantine-threshold"):
                ui.label(f"{thr:.2f}" if isinstance(thr, (int, float)) else "unknown")
            with kit.row("Attachment limits", "Larger or more numerous attachments are skipped.",
                         id="privacy-attachments"):
                ui.label(
                    (f"{size / (1024 * 1024):.0f} MB each" if isinstance(size, (int, float)) and size else "unknown")
                    + ", " + (f"{num} per message" if isinstance(num, (int, float)) and num else "unknown"))
            with kit.row("Held right now", "Messages waiting for you in quarantine.",
                         id="privacy-quarantined-now"):
                ui.label(str(count) if count is not None else "unavailable")


def _backups(store: Any) -> None:
    from nicegui import run

    from .... import backup

    db = getattr(store, "db_path", None)
    with kit.section("Backups", "A checked copy of the mail database, made once a day and before every new "
                     "version, kept beside the database. Attachments and passwords are not in it. Mail you erased "
                     "for good stays in older copies until they rotate out (about a week).", id="privacy-backups-s"):
        with kit.card():
            snaps = backup.list_snapshots(db) if db else []
            newest = snaps[0] if snaps else None
            when = newest.made.astimezone().strftime("%d %b %Y, %H:%M") if newest else "none yet"
            with kit.row("Snapshots", f"{len(snaps)} kept, newest: {when}. To put one back, stop the service and "
                         "run mailforge restore.", id="privacy-backups"):
                from datetime import datetime, timedelta, timezone

                old = bool(newest) and datetime.now(timezone.utc) - newest.made > timedelta(days=2)
                kit.pill("ok" if newest and not old else "warn",
                         "None yet" if not newest else "Older than 2 days" if old else "OK")
                kit.button("Back up now", "secondary", on_click=lambda: _now())
            res = kit.result(id="privacy-backup-result")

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
            with kit.row("PIN or password", "Set or clear it from a terminal with mailforge ui-pin set or "
                         "mailforge ui-pin clear.", id="privacy-pin"):
                is_set = pin_auth.pin_is_set()
                kit.pill("ok" if is_set else "warn", "Set" if is_set else "Not set")
