"""Deletion policy: what goes now, what waits, and what removes it.

A UI delete never destroys anything on its own — it puts the message in the
local Trash, which is a *holding box*, and the sweep in this module is what
eventually empties it:

* **spam and scam mail goes immediately.** Anything the screener or the user
  labelled SPAM / POTENTIAL_SPAM / POTENTIAL_ISSUE has no holding period; the
  next sweep (or the Spam page's own Delete button, which calls
  :func:`purge_now`) removes it locally and at the provider.
* **everything else waits** ``security.trash_retention_days`` (60 by default)
  from the moment it was deleted, then goes the same way.

"Removes it" means: the provider copy is deleted (see
:mod:`mail.server_delete`), attachment files are unlinked from disk, and the
local row is stripped of every piece of content. A one-line tombstone stays
behind — see :meth:`Store.purge_messages` for why deleting the row outright
would erase the spam rules the user taught.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field

from ..config import Settings
from ..db.store import Store
from .server_delete import delete_uids

log = logging.getLogger(__name__)

DEFAULT_RETENTION_DAYS = 60
#: How often the background sweep runs. The clock it enforces is measured in
#: days, so anything under an hour is just extra IMAP logins.
SWEEP_INTERVAL_S = 6 * 60 * 60


@dataclass
class PurgeReport:
    requested: int = 0
    purged: int = 0
    server_deleted: int = 0
    server_failed: int = 0
    files_removed: int = 0
    errors: list[str] = field(default_factory=list)
    modes: set[str] = field(default_factory=set)

    @property
    def ok(self) -> bool:
        return not self.errors

    def summary(self) -> str:
        # Never say "permanently deleted" while a provider copy is still
        # standing — the second clause is what makes the first one true.
        parts = [f"{self.purged} message(s) deleted from this app"]
        if self.server_deleted:
            parts.append(f"{self.server_deleted} removed at the mail server")
        if self.server_failed:
            parts.append(
                f"{self.server_failed} still on the mail server — the next sweep retries"
            )
        return "; ".join(parts) + "."


def retention_days(settings: Settings) -> int:
    return max(0, int(getattr(settings.security, "trash_retention_days", DEFAULT_RETENTION_DAYS)))


def delete_mode(settings: Settings) -> str:
    mode = str(getattr(settings.security, "server_delete_mode", "trash") or "off")
    return mode if mode in {"off", "trash", "expunge"} else "off"


def _accounts(settings: Settings) -> dict[str, object]:
    return {a.name: a for a in (settings.imap_accounts or [])}


def _remove_files(paths: list[str]) -> int:
    removed = 0
    for path in paths:
        try:
            os.unlink(path)
            removed += 1
        except FileNotFoundError:
            continue
        except OSError as e:
            log.warning("could not remove attachment file %s: %s", path, e)
    return removed


def _server_delete(
    store: Store, settings: Settings, message_ids: list[int], report: PurgeReport
) -> None:
    """The provider half of a purge: delete, then record what really happened."""
    mode = delete_mode(settings)
    if mode == "off":
        return
    accounts = _accounts(settings)
    by_account: dict[str, dict[str, list[tuple[int, int]]]] = {}
    expected: dict[str, dict[int, str]] = {}
    for row in store.server_locators(message_ids):
        name = str(row["account_name"] or "")
        if name not in accounts:
            continue  # mailbox removed from config — nothing to talk to
        mid = int(row["message_id"])
        by_account.setdefault(name, {}).setdefault(str(row["folder"]), []).append(
            (mid, int(row["uid"]))
        )
        if row["header_message_id"]:
            expected.setdefault(name, {})[mid] = str(row["header_message_id"])
    for name, targets in by_account.items():
        account_id = store.account_id(name)
        validity = {
            f: v for f in targets if account_id is not None
            and (v := store.mailbox_uidvalidity(account_id, f)) is not None
        }
        outcome = delete_uids(
            accounts[name],  # type: ignore[arg-type]
            targets,
            mode=mode,
            expected_ids=expected.get(name, {}),
            **({"uidvalidity": validity} if validity else {}),
        )
        report.modes.add(outcome.mode)
        if outcome.deleted_ids:
            store.record_server_delete(outcome.deleted_ids)
            report.server_deleted += len(outcome.deleted_ids)
        if outcome.failed_ids:
            # Record each failure with its own error: a UID-mismatch skip is
            # never retried, a transport failure in the same call must be.
            by_error: dict[str, list[int]] = {}
            for mid in outcome.failed_ids:
                err = outcome.errors.get(mid) or outcome.error or "provider delete failed"
                by_error.setdefault(err, []).append(mid)
            for err, ids in by_error.items():
                store.record_server_delete(ids, error=err)
            report.server_failed += len(outcome.failed_ids)
        if outcome.error:
            report.errors.append(f"{name}: {outcome.error}")


def retry_server_deletes(store: Store, settings: Settings) -> PurgeReport:
    """Retry provider deletes that failed after the local copy was purged."""
    report = PurgeReport()
    if delete_mode(settings) == "off":
        return report
    ids = store.server_retry_ids()
    if not ids:
        return report
    report.requested = len(ids)
    log.info("Retrying %d provider delete(s) that failed earlier.", len(ids))
    _server_delete(store, settings, ids, report)
    return report


def purge_now(store: Store, settings: Settings, message_ids: list[int]) -> PurgeReport:
    """Permanently delete these messages — provider first, then locally.

    Blocking (IMAP): call it from a worker thread. The provider is contacted
    first on purpose: if the mailbox is unreachable, the local content is still
    shredded and the failure is recorded on the row, so the next sweep retries
    the server side rather than the message quietly surviving in both places.
    """
    report = PurgeReport(requested=len(message_ids))
    if not message_ids:
        return report

    _server_delete(store, settings, message_ids, report)

    # Files first: the purge drops the rows that say where they are, so a crash
    # in between would leave them on disk for good.
    report.files_removed = _remove_files(store.attachment_paths(message_ids))
    report.purged = store.purge_messages(message_ids)
    log.info(
        "Purged %d/%d message(s); server deleted=%d failed=%d",
        report.purged, report.requested, report.server_deleted, report.server_failed,
    )
    return report


def sweep(store: Store, settings: Settings) -> PurgeReport:
    """Delete everything whose holding period is up (blocking).

    Also retries the provider half of earlier purges whose server delete
    failed, so "the next sweep retries" is actually true.
    """
    retried = PurgeReport()
    try:
        retried = retry_server_deletes(store, settings)
    except Exception:  # noqa: BLE001 — a retry must never block the sweep
        log.exception("Provider delete retry failed")
    due = store.trash_due_ids(retention_days=retention_days(settings))
    if not due:
        return retried
    log.info("Trash retention sweep: %d message(s) due for permanent deletion.", len(due))
    report = purge_now(store, settings, due)
    report.server_deleted += retried.server_deleted
    report.server_failed += retried.server_failed
    report.errors.extend(retried.errors)
    try:
        from ..audit.log import AuditLog

        AuditLog(store).record(
            actor="system",
            event="tool_call",
            subject_table="messages",
            subject_id=None,
            detail={
                "action": "retention_sweep",
                "due": len(due),
                "purged": report.purged,
                "server_deleted": report.server_deleted,
                "server_failed": report.server_failed,
                "retention_days": retention_days(settings),
            },
        )
    except Exception:  # noqa: BLE001
        log.exception("audit append failed for retention sweep")
    return report


def _private_store(store: Store) -> Store | None:
    """A fresh connection to the same database, or None if there is none.

    sqlite3 keeps one transaction per *connection*: a worker thread sharing
    the UI's connection can commit — or roll back — the UI's half-finished
    write. Blocking purges therefore run on their own connection.
    """
    path = getattr(store, "db_path", None)
    if not path:
        return None
    from ..db.store import open_store

    return open_store(path, init=False)


def purge_now_isolated(store: Store, settings: Settings, message_ids: list[int]) -> PurgeReport:
    """:func:`purge_now` on a private connection — use from worker threads."""
    own = _private_store(store)
    if own is None:
        return purge_now(store, settings, message_ids)
    try:
        return purge_now(own, settings, message_ids)
    finally:
        own.close()


def sweep_isolated(store: Store, settings: Settings) -> PurgeReport:
    """:func:`sweep` on a private connection — use from worker threads."""
    own = _private_store(store)
    if own is None:
        return sweep(store, settings)
    try:
        return sweep(own, settings)
    finally:
        own.close()
