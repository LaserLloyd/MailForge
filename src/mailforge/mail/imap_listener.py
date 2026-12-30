"""IMAP IDLE listener with reconnect/backoff (spec §3 Phase 2, §5 state machine).

One :class:`IMAPListener` per account. The thread-based ``run()`` loop:

  * connects (password or XOAUTH2 using the keyring secret),
  * enters IDLE with a 30 s timeout (spec §5 ``mailbox.idle.wait(timeout=30s)``),
  * issues a NOOP keep-alive each cycle and force-reconnects every 15 minutes
    (well inside the RFC 2177 29-minute IDLE ceiling),
  * on a new UID fetches the message, runs it through ``sanitize`` + ``normalize``,
    inserts a ``messages`` row plus its controller-side link mapping via the
    :class:`~mailforge.db.store.Store`, computes a ``thread_id``, and fires
    the ``on_new_message(message_id)`` callback.

No LLM here (Phase 2). Reconnect uses exponential backoff with a cap. The
listener never deletes/moves mail — read-only ingest only.

:func:`bootstrap_allowlist` seeds ``recipient_allowlist`` from the Sent folder
(last 12 months) on first ingest (spec §7).
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import ssl
import stat
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from imap_tools import AND, MailBox
from imap_tools.errors import ImapToolsError

from ..config import IMAPAccount, SecuritySettings
from ..db.store import Store
from ..paths import data_dir
from ..secrets import get_imap_secret, store_locked
from ..security.inbound_screening import parts_differ
from . import header_facts, normalize, sanitize, seen_sync
from .problems import LOCKED, MISSING, explain
from .safe_parse import SafeMessage, TolerantMailMessage, clean
from .sync_state import SyncRegistry
from .sync_state import registry as default_registry

log = logging.getLogger(__name__)

IDLE_TIMEOUT_S = 30          # spec §5: mailbox.idle.wait(timeout=30s)
IDLE_POLL_SLICE_S = 1.0      # IDLE is polled in short slices so a manual
#                              refresh (or stop) interrupts it within ~1 s
#                              instead of waiting out the full 30 s.
FORCE_RECONNECT_S = 15 * 60  # spec §3 Phase 2: forced 15-min reconnect
BACKOFF_BASE_S = 2.0
BACKOFF_MAX_S = 300.0
CREDENTIAL_RETRY_S = 30.0    # a locked or late keyring costs no server anything:
#                              look again soon instead of backing off for minutes
#                              after the desktop login has long unlocked it.
SOCKET_TIMEOUT_S = 30        # every blocking IMAP op (login/select/fetch/NOOP/
#                              DONE) gives up after this instead of hanging the
#                              listener forever on a half-open NAT/VPN socket.
#                              IDLE itself polls with select() and is unaffected.
FETCH_BULK = 10              # messages held in memory at once: a few hundred
#                              25 MB mails in one FETCH would exhaust it.
FETCH_CHUNK = 200            # max UIDs per SEARCH/FETCH during catch-up — one
#                              giant command fails on most servers and would then
#                              fail identically on every retry.
MAX_INGEST_ATTEMPTS = 3      # a UID that fails this many times in a row is
#                              stored as a stub held for review (logged at
#                              ERROR) so it cannot pin the cursor forever.
MAX_SCREENED_HTML = 500_000  # characters of a formatted part compared with the plain one
MAX_SKIPPED_ROWS = 50        # attachments over the cap that still get a row each
MAX_CLOCK_SKEW = timedelta(days=1)  # a Date further ahead than this is not believed
SEEN_ADOPT_EVERY_S = 300     # how often the server's \\Seen flags are re-read.
BACKFILL_COUNT = 50          # most-recent existing messages pulled once on first
#                              connect so the Mail page isn't empty. Idempotent
#                              (UNIQUE account,folder,uid); these messages enter
#                              the normal autonomous draft workflow.
SENT_FOLDER_CANDIDATES = ("Sent", "Sent Items", "Sent Mail", "[Gmail]/Sent Mail", "INBOX.Sent")
UNREADABLE_NOTICE = (
    "MailForge could not read this message. It is still on the mail server: open it in "
    "another mail program if you were expecting it."
)
_RE_SUBJECT_PREFIX = re.compile(r"^\s*(re|fwd|fw|aw|wg)\s*:\s*", re.IGNORECASE)


def _safe_attachment_name(name: str) -> str:
    """Path-traversal-safe display/storage basename for an attachment."""
    base = Path((name or "attachment").replace("\\", "/")).name
    stem = re.sub(r"[^A-Za-z0-9._ -]+", "_", base).strip(" .") or "attachment"
    if len(stem) > 150:  # keep the extension: it is what says how the file opens
        root, ext = os.path.splitext(stem)
        ext = ext if len(ext) <= 12 else ""
        stem = root[: 150 - len(ext)].rstrip(" .") + ext
    return stem


def _received_at(date: datetime | None) -> str:
    """Normalised ISO-8601 UTC timestamp for ``messages.received_at``.

    imap_tools returns ``datetime(1900,1,1)`` (truthy!) for an unparseable
    ``Date:`` header and may return naive datetimes; a 1900 row sorts to the
    bottom of every list and is the first thing cut by the startup
    ``unprocessed`` sweep. Fall back to "now" and store everything in UTC so
    the TEXT column sorts as instants. The sender writes this header: a date
    in the future (which would pin the mail to the top of every list) or one
    that does not fit a datetime in UTC also becomes "now".
    """
    now = datetime.now(timezone.utc)
    dt = date
    if dt is None or dt.year < 1990:
        return now.isoformat()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        dt = dt.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        return now.isoformat()
    return (now if dt > now + MAX_CLOCK_SKEW else dt).isoformat()


# --------------------------------------------------------------------------- #
# thread_id computation.
# --------------------------------------------------------------------------- #
def _parse_msgid_list(value: str | None) -> list[str]:
    if not value:
        return []
    # No "<" inside: a header of a million "<" would otherwise cost n*n steps.
    return re.findall(r"<[^<>]+>", value)


def _unsubscribe_target(value: str | None) -> str:
    """The first https or mailto target of a List-Unsubscribe header, for the
    person to open themselves (MailForge never follows or sends it)."""
    for part in re.findall(r"<([^<>\s]{1,500})>", str(value or "")):
        if part.lower().startswith(("https://", "mailto:")):
            return part
    return ""


def compute_thread_id(
    message_id: str | None,
    in_reply_to: str | None,
    references: str | None,
    subject: str | None,
) -> str:
    """Derive a stable thread id (spec §5).

    Preference order:
      1. The root of the References / In-Reply-To header chain (RFC 5322
         threading) — the earliest referenced Message-ID identifies the thread.
      2. This message's own Message-ID (it starts a new thread).
      3. A normalised-subject hash fallback (no usable headers at all).
    """
    chain = _parse_msgid_list(references) + _parse_msgid_list(in_reply_to)
    if chain:
        return chain[0]
    if message_id and message_id.strip():
        mid = message_id.strip()
        return mid if mid.startswith("<") else f"<{mid}>"
    norm = _RE_SUBJECT_PREFIX.sub("", (subject or "").strip()).lower()
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:32]
    return f"subj:{digest}"


# --------------------------------------------------------------------------- #
# Allowlist bootstrap.
# --------------------------------------------------------------------------- #
def _find_sent_folder(mailbox: MailBox) -> str | None:
    try:
        folders = list(mailbox.folder.list())
    except ImapToolsError:
        return None
    for f in folders:  # what the server says comes first: the name can be in any language
        if "\\sent" in {str(x).lower() for x in (f.flags or ())}:
            return f.name
    existing = {f.name for f in folders}
    for cand in SENT_FOLDER_CANDIDATES:
        if cand in existing:
            return cand
    for name in existing:
        if re.search(r"(?<![a-z])sent", name, re.IGNORECASE):
            return name
    return None


def tls_context() -> ssl.SSLContext:
    """A certificate- and hostname-verifying TLS context.

    imap_tools hands ``ssl_context=None`` straight to ``imaplib.IMAP4_SSL``,
    which then uses ``ssl._create_stdlib_context`` — on CPython that is the
    *unverified* context, so any machine-in-the-middle could present its own
    certificate and collect the mailbox password. Every IMAP connection in
    this app goes through :func:`open_mailbox` so that cannot happen.
    """
    return ssl.create_default_context()


def open_mailbox(host: str, port: int, timeout: float | None = SOCKET_TIMEOUT_S) -> MailBox:
    """``MailBox`` over verified TLS (see :func:`tls_context`)."""
    mailbox = MailBox(host, port, timeout=timeout, ssl_context=tls_context())
    # One message that cannot be parsed must not fail the whole fetch.
    mailbox.email_message_class = TolerantMailMessage
    return mailbox


def refresh_capabilities(mailbox: MailBox) -> tuple[str, ...]:
    """Re-read CAPABILITY after login.

    imaplib caches the *pre-login* greeting capabilities, and many servers
    (Dovecot included) only advertise MOVE / UIDPLUS once authenticated. Code
    that decides how to delete must see the real list, or imap_tools silently
    falls back to COPY + a folder-wide EXPUNGE.
    """
    client = mailbox.client
    try:
        typ, dat = client.capability()
        if typ == "OK" and dat and dat[-1]:
            raw = dat[-1]
            text = raw.decode("ascii", "replace") if isinstance(raw, bytes) else str(raw)
            client.capabilities = tuple(text.upper().split())
    except Exception as e:  # noqa: BLE001 — keep the greeting list on failure
        log.debug("CAPABILITY refresh failed: %s", e)
    return tuple(getattr(client, "capabilities", ()) or ())


def folder_uidvalidity(mailbox: MailBox, folder: str) -> int | None:
    """UIDVALIDITY for the selected ``folder`` (from SELECT, else STATUS)."""
    try:
        typ, dat = mailbox.client.response("UIDVALIDITY")
        if dat and dat[-1] is not None:
            raw = dat[-1]
            return int(raw.decode() if isinstance(raw, bytes) else raw)
    except Exception:  # noqa: BLE001
        pass
    try:
        value = mailbox.folder.status(folder, ["UIDVALIDITY"]).get("UIDVALIDITY")
        return int(value) if value is not None else None
    except Exception:  # noqa: BLE001
        return None


class CredentialUnavailable(RuntimeError):
    """No password for this mailbox right now: none saved, or the store is locked."""


def _login(mailbox: MailBox, account: IMAPAccount) -> None:
    secret = get_imap_secret(account.name)
    if secret is None:
        raise CredentialUnavailable(LOCKED if store_locked("imap", account.name) else MISSING)
    token = secret.get_secret_value()
    if account.auth_method == "xoauth2":
        mailbox.xoauth2(account.username, token)
    else:
        mailbox.login(account.username, token)
    refresh_capabilities(mailbox)


def bootstrap_allowlist(account: IMAPAccount, store: Store) -> int:
    """Seed ``recipient_allowlist`` from the Sent folder, last 12 months (spec §7).

    Returns the number of distinct recipient addresses recorded. Safe to call
    repeatedly — :meth:`Store.record_allowlist` upserts.
    """
    since = (datetime.now(timezone.utc) - timedelta(days=365)).date()
    recorded = 0
    with open_mailbox(account.host, account.port) as mailbox:
        _login(mailbox, account)
        sent = _find_sent_folder(mailbox)
        if not sent:
            log.info("No Sent folder found for '%s'; skipping allowlist bootstrap.", account.name)
            return 0
        mailbox.folder.set(sent)
        seen: set[str] = set()
        for raw_msg in mailbox.fetch(AND(date_gte=since), headers_only=True, mark_seen=False,
                                     bulk=FETCH_CHUNK):
            msg = SafeMessage(raw_msg)
            for addr in (*msg.to, *msg.cc):
                a = addr.strip().lower()
                if a and a not in seen:
                    seen.add(a)
                    store.record_allowlist(a, source="sent_folder")
                    recorded += 1
    log.info("Bootstrapped %d allowlist recipients for '%s'.", recorded, account.name)
    return recorded


# --------------------------------------------------------------------------- #
# Listener.
# --------------------------------------------------------------------------- #
class IMAPListener:
    """IDLE-driven ingest loop for one IMAP account (spec §5)."""

    settings: object = None  # the service's live settings (private rules); see __init__

    def __init__(
        self,
        account: IMAPAccount,
        store: Store,
        on_new_message: Callable[[int], None],
        security: SecuritySettings | None = None,
        screening_mode: str = "standard",
        site_terms: "re.Pattern[str] | None" = None,
        brand_terms: "re.Pattern[str] | None" = None,
        category_rules: "list | tuple" = (),
        sync: SyncRegistry | None = None,
        bootstrap_allowlist_on_start: bool = False,
        settings: object = None,
    ) -> None:
        self.account = account
        self.store = store
        self.on_new_message = on_new_message
        self.security = security or SecuritySettings()
        self.settings = settings  # read live: a private rule added in Settings holds at once
        self.screening_mode = str(screening_mode or "standard")
        # Site vocabulary for content_only screening: configured terms win,
        # None => the packaged generic defaults (see inbound_screening).
        self.site_terms = site_terms
        self.brand_terms = brand_terms
        # Deterministic sender rules (e.g. file GitHub notifications).
        self.category_rules = tuple(category_rules or ())
        # Sent-folder allowlist seeding runs inside this listener's own thread
        # (best-effort) so one slow mailbox cannot delay ingest for the others.
        self._bootstrap_allowlist = bool(bootstrap_allowlist_on_start)
        # Live status + manual-refresh hook shared with the UI.
        self.sync = sync if sync is not None else default_registry
        self._refresh_requested = threading.Event()
        self._wake = threading.Event()  # set by stop() and request_refresh()
        # This mailbox's own domain — inbound mail claiming it is forged.
        from ..security.inbound_screening import sender_domain

        own = sender_domain(account.username)
        self._own_domains: tuple[str, ...] = (own,) if own else ()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._backfilled = False
        # Set when the server reset UIDVALIDITY (see _check_uidvalidity).
        self._uidvalidity_alert: str | None = None
        self._last_seen_adopt = 0.0
        # (folder, uid) -> consecutive ingest failures (see _ingest_missing).
        self._ingest_failures: dict[tuple[str, str], int] = {}
        self._account_id = store.upsert_account(
            account.name,
            "imap",
            account.host,
            account.port,
            account.username,
            account.site_id,
        )
        self.sync.register(account.name, self.request_refresh)

    # ----- lifecycle -----
    def start(self) -> None:
        """Run the loop in a daemon background thread."""
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self.run, name=f"imap-{self.account.name}", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self.sync.update(self.account.name, state="stopped")

    def request_refresh(self) -> None:
        """Ask the loop to reconcile the mailbox now (UI Refresh button).

        Interrupts the current IDLE slice, or a reconnect backoff sleep, so
        the check starts within about a second instead of up to 30 s later.
        """
        self._refresh_requested.set()
        self._wake.set()

    def join(self, timeout: float | None = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    # ----- main loop -----
    def run(self) -> None:
        """Connect → IDLE → ingest, with reconnect/backoff until :meth:`stop`."""
        backoff = BACKOFF_BASE_S
        if self._bootstrap_allowlist and not self._stop.is_set():
            try:
                n = bootstrap_allowlist(self.account, self.store)
                log.info("Bootstrapped %s allowlist entries for %s.", n, self.account.name)
            except Exception as e:  # noqa: BLE001 — best-effort, never blocks ingest
                log.info("Allowlist bootstrap skipped for %s: %s", self.account.name, e)
        while not self._stop.is_set():
            try:
                self._connected_loop()
                backoff = BACKOFF_BASE_S  # clean exit (e.g. forced reconnect)
            except Exception as e:  # noqa: BLE001 — any failure → backoff + retry
                if isinstance(e, CredentialUnavailable):
                    backoff = min(backoff, CREDENTIAL_RETRY_S)
                elif explain(str(e)).kind == "refused":
                    self._note_key(False)
                log.warning(
                    "IMAP '%s' connection error: %s; reconnecting in %.0fs",
                    self.account.name, e, backoff,
                )
                self.sync.note_check(self.account.name, error=str(e))
                self.sync.update(self.account.name, next_retry_at=time.time() + backoff)
                # A manual refresh wakes this sleep early so the user's click
                # retries the connection immediately instead of waiting out
                # the backoff.
                self._wake.clear()
                self._wake.wait(backoff)
                if self._stop.is_set():
                    break
                backoff = min(backoff * 2, BACKOFF_MAX_S)
        self.sync.update(self.account.name, state="stopped")

    def _note_key(self, ok: bool) -> None:
        """Settings > Passwords and keys shows when each password last worked or was refused."""
        from ..credentials import note

        note(self.store, f"imap:{self.account.name}", ok)

    def _connected_loop(self) -> None:
        """One connection session; returns on forced reconnect or stop."""
        folder = self.account.folders[0] if self.account.folders else "INBOX"
        self.sync.update(self.account.name, state="connecting")
        if get_imap_secret(self.account.name) is None:  # before a connection is opened for nothing
            raise CredentialUnavailable(LOCKED if store_locked("imap", self.account.name) else MISSING)
        with open_mailbox(self.account.host, self.account.port) as mailbox:
            _login(mailbox, self.account)
            self._note_key(True)
            mailbox.folder.set(folder)
            log.info("IMAP '%s' connected, IDLE on %s", self.account.name, folder)
            self.sync.update(
                self.account.name, state="idle", connected_since=time.time(), last_error=None,
            )

            # Reconcile server UIDs against durable DB state. Unlike an in-memory
            # high-water mark, this catches mail delivered while the service was
            # stopped or reconnecting and retries individual failed UIDs.
            self._check_uidvalidity(mailbox, folder)
            if self._uidvalidity_alert:
                # Not repaired: the old cursor would collect everything twice or miss mail.
                raise RuntimeError(self._uidvalidity_alert)
            if not self._backfilled:
                try:
                    self._checked_ingest(mailbox, folder, initial=True)
                except Exception:  # noqa: BLE001 — backfill is best-effort
                    log.exception("Backfill failed for '%s'", self.account.name)
                self._backfilled = True
            elif self._refresh_requested.is_set():
                # Reconnected because the user asked for a refresh while we were
                # in backoff: reconcile right away.
                self._checked_ingest(mailbox, folder)
            if not self._uidvalidity_alert:
                self._check_uidvalidity(mailbox, folder)  # a first connect has a cursor row only now
            self._sync_seen(mailbox, folder, force_adopt=True)

            session_start = time.monotonic()

            while not self._stop.is_set():
                # Forced 15-min reconnect (well under RFC 2177 29-min ceiling).
                if time.monotonic() - session_start >= FORCE_RECONNECT_S:
                    log.debug("IMAP '%s' forced 15-min reconnect", self.account.name)
                    return

                responses = self._idle_wait(mailbox)
                if self._stop.is_set():
                    return

                self._sync_seen(mailbox, folder)

                # Always reconcile, even after a timeout: some servers drop or
                # coalesce IDLE notifications, while UID membership is durable.
                self._checked_ingest(mailbox, folder)
                if not responses:
                    # NOOP keep-alive on idle timeout to keep the connection live.
                    try:
                        mailbox.client.noop()
                    except Exception:  # noqa: BLE001 — dead socket → reconnect
                        return

    def _sync_seen(self, mailbox: MailBox, folder: str, force_adopt: bool = False) -> None:
        """Push local read/unread changes, then adopt the server's \\Seen.

        Best effort: a failure leaves the rows pending (retried next cycle) and
        is shown once on the sync chip; it never breaks ingest. Skipped while
        UIDVALIDITY is in doubt, since stored UIDs may then name other mail.
        """
        if self._uidvalidity_alert:
            return
        try:
            _pushed, err = seen_sync.push_pending(mailbox, self.store, self._account_id, folder)
            now = time.monotonic()
            if force_adopt or now - self._last_seen_adopt >= SEEN_ADOPT_EVERY_S:
                self._last_seen_adopt = now
                seen_sync.adopt_seen(mailbox, self.store, self._account_id, folder)
                seen_sync.adopt_answered(mailbox, self.store, self._account_id, folder)
                seen_sync.sync_stars(mailbox, self.store, self._account_id, folder)
            elif self.store.pending_star_rows(self._account_id, folder):
                seen_sync.sync_stars(mailbox, self.store, self._account_id, folder)
            self.sync.update(self.account.name, seen_sync_error=err)
        except Exception as e:  # noqa: BLE001 — never let flag sync break the loop
            log.warning("Read-state sync failed for '%s': %s", self.account.name, e)
            self.sync.update(self.account.name, seen_sync_error=f"{type(e).__name__}: {e}"[:200])

    def _check_uidvalidity(self, mailbox: MailBox, folder: str) -> None:
        """Record the folder's UIDVALIDITY; renumber our copy when the server reset it.

        A changed UIDVALIDITY means every stored UID for the folder now names a
        different message (or none), so it is checked before any stored UID or the
        cursor is used. The repair (:meth:`_renumber`) matches mail by Message-ID.
        If it fails, the stored value stays as it was: the alert is logged and shown,
        flags are not synced, and the next connection tries again.
        """
        try:
            current = folder_uidvalidity(mailbox, folder)
            if current is None:
                return
            stored = self.store.mailbox_uidvalidity(self._account_id, folder)
            if stored is None:
                self.store.set_mailbox_uidvalidity(self._account_id, folder, current)
            elif stored == current:
                self._uidvalidity_alert = None  # also when a server took its change back
            else:
                msg = (
                    f"UIDVALIDITY of {folder} changed ({stored} -> {current}); stored "
                    "UIDs no longer match the server — new mail may be missed until "
                    "the folder is re-synced"
                )
                log.warning("IMAP '%s': %s", self.account.name, msg)
                self._uidvalidity_alert = msg
                try:
                    matched, fresh = self._renumber(mailbox, folder, current)
                except Exception:  # noqa: BLE001 - keep the alert; the next connection retries
                    log.exception("Renumbering %s for '%s' failed", folder, self.account.name)
                    self.sync.note_check(self.account.name, error=msg)
                    return
                self._uidvalidity_alert = None
                log.warning("IMAP '%s': %s renumbered by Message-ID (%d matched, %d new)",
                            self.account.name, folder, matched, fresh)
        except Exception:  # noqa: BLE001 — diagnostics must never break ingest
            log.debug("UIDVALIDITY check failed for '%s'", self.account.name, exc_info=True)

    def _renumber(self, mailbox: MailBox, folder: str, uidvalidity: int) -> tuple[int, int]:
        """The server gave the folder new UIDs: find every stored mail again by its
        Message-ID, then collect what arrived meanwhile. Read-only on the server.

        Returns ``(matched, new)``. Mail of ours that is no longer in the folder keeps its
        row under a UID the server cannot have issued, so nothing can act on another mail
        by mistake."""
        on_server: dict[int, str] = {}
        who: dict[int, tuple[str, str]] = {}
        uids = sorted(int(u) for u in mailbox.uids())
        for start in range(0, len(uids), FETCH_CHUNK):
            chunk = [str(u) for u in uids[start : start + FETCH_CHUNK]]
            for msg in mailbox.fetch(AND(uid=chunk), mark_seen=False, headers_only=True, bulk=True):
                if msg.uid:
                    seen = SafeMessage(msg)
                    on_server[int(msg.uid)] = seen.message_id or ""
                    who[int(msg.uid)] = (seen.from_, _received_at(seen.date))
        if len(on_server) < len(uids):
            raise RuntimeError(f"the server listed {len(uids)} messages and returned {len(on_server)}")
        known = self.store.renumber_folder(self._account_id, folder, on_server, who)
        unknown = [u for u in sorted(on_server) if u not in known]
        # Mail older than what we ever collected stays uncollected, as on a first connect.
        floor = min(known) if known else (unknown[-BACKFILL_COUNT:] or [0])[0]
        fresh = [u for u in unknown if u >= floor]
        # Collect from the first new mail on; what lies between new mails is already ours and
        # the insert skips it by UID.
        cursor = fresh[0] - 1 if fresh else max(on_server, default=0)
        self.store.reset_mailbox_cursor(self._account_id, folder, cursor, uidvalidity)
        return len(known), len(fresh)

    def _idle_wait(self, mailbox: MailBox) -> list[bytes]:
        """One IDLE session of up to ``IDLE_TIMEOUT_S``, polled in short slices.

        Returns early with whatever untagged responses arrived, or as soon as
        :meth:`stop` / :meth:`request_refresh` fires — the caller reconciles
        after every return regardless, so an early return just means the
        check happens now.
        """
        deadline = time.monotonic() + IDLE_TIMEOUT_S
        responses: list[bytes] = []
        with mailbox.idle as idle:
            while not self._stop.is_set() and not self._refresh_requested.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                responses = idle.poll(timeout=min(IDLE_POLL_SLICE_S, remaining))
                if responses:
                    break
        return responses

    def _checked_ingest(self, mailbox: MailBox, folder: str, initial: bool = False) -> int:
        """:meth:`_ingest_missing` wrapped with sync-status bookkeeping.

        Clears a pending refresh request first (it is being honoured now) and
        records the outcome so the UI's "checked N s ago" and the Refresh
        button's wait both see it — on failure too, so a refresh never hangs.
        """
        self._refresh_requested.clear()
        self._wake.clear()
        self.sync.update(self.account.name, state="checking")
        self._store_trouble = ""
        try:
            inserted = self._ingest_missing(mailbox, folder, initial=initial)
        except Exception as e:
            self.sync.note_check(self.account.name, error=str(e))
            raise
        alert = getattr(self, "_uidvalidity_alert", None)
        if alert:
            # Keep the reset visible instead of letting a "successful" check
            # (which cannot see past the stale cursor) clear it.
            self.sync.note_check(self.account.name, error=alert)
        elif self._store_trouble:  # mail is waiting on the server and cannot be stored: not "checked"
            self.sync.note_check(self.account.name, error=self._store_trouble)
        else:
            self.sync.note_check(self.account.name, new_messages=inserted)
        return inserted

    def _ingest_missing(self, mailbox: MailBox, folder: str, initial: bool = False) -> int:
        """Fetch UIDs after the durable SQLite mailbox cursor.

        A brand-new account starts with the most recent ``BACKFILL_COUNT`` to
        bound first-run work. Targets are fetched in ``FETCH_CHUNK`` slices and
        the cursor advances after each fully-handled slice, so a long offline
        gap is caught up incrementally and a per-message failure is retried
        after reconnect without re-fetching what already landed.
        """
        cursor = self.store.mailbox_cursor(self._account_id, folder)
        if cursor is None:
            # Existing installs start from their durable DB maximum. Brand-new
            # installs intentionally seed only the recent bounded backfill.
            stored_uids = self.store.message_uids(self._account_id, folder)
            cursor = max(stored_uids, default=0)
            server_uids = sorted(int(u) for u in mailbox.uids())
            targets = [u for u in server_uids if u > cursor]
            if initial and not stored_uids:
                targets = targets[-BACKFILL_COUNT:]
            if targets:
                # Pin the start now. Without a cursor the next pass would start
                # from the highest UID stored, silently passing over any message
                # of this range that failed.
                self.store.set_mailbox_cursor(self._account_id, folder, targets[0] - 1)
        else:
            # Only ask the server for UIDs past the cursor; "SEARCH ALL" on
            # every 30 s cycle scales with mailbox size for no reason.
            server_uids = sorted(int(u) for u in mailbox.uids(f"UID {int(cursor) + 1}:*"))
            targets = [u for u in server_uids if u > cursor]
        if not targets:
            if cursor is not None:
                self.store.set_mailbox_cursor(self._account_id, folder, cursor)
            return 0
        inserted = 0
        for start in range(0, len(targets), FETCH_CHUNK):
            chunk = targets[start : start + FETCH_CHUNK]
            criteria = AND(uid=[str(u) for u in chunk])
            complete = True
            failures = self.__dict__.setdefault("_ingest_failures", {})
            for msg in mailbox.fetch(criteria, mark_seen=False, bulk=FETCH_BULK):
                try:
                    if self._ingest_one(msg, folder, notify=True):
                        inserted += 1
                    failures.pop((folder, str(msg.uid)), None)
                except Exception as e:  # noqa: BLE001 — one bad message must not kill the loop
                    key = (folder, str(msg.uid))
                    # A locked/busy database or full disk is the store's
                    # problem, not this message's: never count it towards
                    # skipping (that would drop mail for good).
                    if not isinstance(e, (sqlite3.OperationalError, OSError)):
                        failures[key] = failures.get(key, 0) + 1
                    elif "locked" not in str(e):  # a busy moment passes; a full disk has to be said
                        self._store_trouble = str(e)
                    if failures.get(key, 0) >= MAX_INGEST_ATTEMPTS:
                        # A deterministic failure (bad MIME, a parser crash)
                        # would otherwise pin the cursor and refetch this
                        # chunk every 30 s forever, starving later mail.
                        log.exception(
                            "Giving up on UID %s on '%s' after %d failed ingest attempts; "
                            "storing a stub so later mail is not blocked.",
                            msg.uid, self.account.name, failures[key],
                        )
                        try:
                            inserted += bool(self._store_stub(msg, folder))
                        except sqlite3.OperationalError:  # the store is busy: try again, lose nothing
                            complete = False
                        else:
                            failures.pop(key, None)
                        continue
                    complete = False
                    log.exception("Failed to ingest UID %s on '%s'", msg.uid, self.account.name)
            # Advance only after the whole chunk was handled. If one UID failed,
            # the old cursor makes the next reconciliation retry the range;
            # already-inserted rows are idempotent duplicates (and a duplicate
            # that never reached triage is re-queued by _ingest_one).
            if not complete:
                break
            self.store.set_mailbox_cursor(self._account_id, folder, max(chunk))
        if inserted:
            log.info(
                "Reconciled %d missing message(s) for '%s'", inserted, self.account.name
            )
        return inserted

    def _ingest_one(self, msg, folder: str, notify: bool = True) -> bool:
        """Sanitize+normalize one message, persist it, fire the callback.

        ``notify=False`` is available to callers which need persistence without
        drafting. Returns True when a new row was inserted, False on duplicate.
        """
        msg = SafeMessage(msg)
        hdr = msg.headers  # lowercase keys, values are tuples
        message_id = msg.message_id
        try:
            facts = header_facts.extract_header_facts(hdr, getattr(self.account, "auth_server", "") or "")
        except Exception:  # noqa: BLE001 — facts only sharpen screening
            log.warning("Header fact extraction failed for UID %s", msg.uid, exc_info=True)
            facts = {}
        in_reply_to = msg.header("in-reply-to")
        references = msg.header("references")
        subject = msg.subject
        thread_id = compute_thread_id(message_id, in_reply_to, references, subject)

        # §4.1 prefer text/plain, else sanitize HTML → text.
        is_html = not msg.text.strip()
        body = msg.html if is_html else sanitize.prefer_plain(msg.text, None)
        norm = normalize.normalize_email(body, is_html=is_html)
        if msg.unparsed:
            norm.text = UNREADABLE_NOTICE

        received_at = _received_at(msg.date)

        # The person reads the formatted part, everything else the plain one: when they say
        # different things, both are screened.
        shown = ""
        if not is_html and msg.html.strip() and not msg.unparsed:
            try:
                text = normalize.normalize_email(msg.html[:MAX_SCREENED_HTML], is_html=True).text
                shown = text if parts_differ(norm.text, text) else ""
            except Exception as e:  # noqa: BLE001 — an extra look must not cost the mail
                log.info("The formatted part of UID %s could not be compared (%s)", msg.uid, type(e).__name__)

        # Quarantine gate (prompt-injection containment): score at ingest so a
        # hostile message is contained BEFORE any LLM or bridge caller can see
        # it. Scoring failure falls back to 0.0 — containment is an extra
        # layer, the architecture stays safe without it (Rule-of-Two).
        quarantined, quarantine_reason = 0, None
        if self.security.quarantine_enabled:
            try:
                from ..security import score_injection

                # Subject and display name reach agents too (bridge metadata),
                # so an injection payload there must be scored as well.
                scored = "\n".join(p for p in (subject, msg.from_name, norm.text or "", shown) if p)
                risk = float(score_injection(normalize.squeeze(scored)))
                if risk >= float(self.security.quarantine_threshold):
                    quarantined = 1
                    quarantine_reason = f"ingest injection score {risk:.2f}"
            except Exception as e:  # noqa: BLE001 — never lose mail over scoring
                log.warning("Quarantine scoring failed: %s", e)

        # Site policy gate runs deterministically before persistence/LLM work.
        # It can use prior human examples but never calls a model or follows a
        # link. Questionable/spam messages are stored for the operator's safe local
        # review and withheld from every AI path downstream.
        from ..security.inbound_screening import (
            ScreeningResult, account_claim, ai_may_read, assess_inbound,
        )

        def _screen(text: str) -> ScreeningResult:
            return assess_inbound(
                mode=self.screening_mode,
                from_addr=msg.from_,
                from_name=msg.from_name,
                headers=facts,
                category_rules=self.category_rules,
                site_id=self.account.site_id,
                learned_spam_domains=self.store.learned_spam_domains(self.account.site_id),
                brand_domains=self.security.impersonated_brands,
                reply_to_our_mail=self.store.thread_started_by_us(thread_id, msg.from_ or ""),
                subject=subject,
                text=text,
                link_count=len(norm.links),
                has_attachments=bool(msg.attachments),
                learned_examples=self.store.screening_examples(self.account.site_id),
                # Our own domain, so inbound mail forging it is caught. Genuine mail
                # from ourselves does not arrive over the public MX.
                own_domains=self._own_domains,
                site_terms=self.site_terms,
                brand_terms=self.brand_terms,
            )

        try:
            screening = _screen(norm.text or "")
            if shown and ai_may_read(screening.status):
                formatted = _screen(shown)
                if not ai_may_read(formatted.status):
                    screening = formatted
                elif screening.status != "CONTENT" and facts.get("dmarc") != "pass" and account_claim(shown) \
                        and not account_claim(f"{subject}\n{norm.text or ''}"):
                    screening = ScreeningResult(
                        "POTENTIAL_ISSUE", "the formatted version makes an account or payment claim that the "
                        "plain text does not show; verify by opening the provider site directly.")
        except Exception as e:  # noqa: BLE001 — fail closed, never lose mail
            log.exception("Inbound screening failed for UID %s", msg.uid)
            screening = ScreeningResult(
                "POTENTIAL_ISSUE", f"screening failed ({type(e).__name__}); held for review"
            )
        if msg.unparsed:
            screening = ScreeningResult(
                "POTENTIAL_ISSUE", "the message structure could not be read; held for review"
            )

        # A message MailForge itself is moving into this folder (restore, undo
        # of a filing) is the same mail, not new mail: point the stored row at
        # its new UID instead of ingesting a duplicate.
        if msg.uid and message_id:
            moved = self.store.find_moved_row(self._account_id, folder, message_id)
            if moved is None:  # rows stored before ids were unfolded hold the raw header
                raw_id = (hdr.get("message-id") or (None,))[0]
                if isinstance(raw_id, str) and raw_id != message_id:
                    moved = self.store.find_moved_row(self._account_id, folder, clean(raw_id))
            if moved is not None:
                self.store.relocate_message(moved, folder, int(msg.uid))
                return False

        # Private to the owner? Decided before the row exists, so no reader can come first.
        from .. import privacy

        try:
            known_before = privacy.people(self.store)
            private_why = privacy.decide(
                self.store, self.settings, mailbox=self.account.name, from_addr=msg.from_ or "",
                to_addrs=",".join((*msg.to, *msg.cc)), subject=subject,
                texts=(norm.text, msg.html, msg.text, msg.from_name, *msg.attachment_names),
                headers=hdr, thread_id=thread_id)
            if msg.unparsed and not private_why:
                private_why = "check failed"  # its text could not be read: unsure means private
        except sqlite3.OperationalError:
            raise  # the store is busy: the mail is fetched again, never stored unmarked
        except Exception:  # noqa: BLE001 - fail closed: unsure means private
            log.exception("Private-rule check failed for UID %s; kept private", msg.uid)
            private_why, known_before = "check failed", frozenset()
        if private_why:
            facts = {k: v for k, v in facts.items() if k not in ("reply_to_domain", "return_path_domain")}

        message_pk = self.store.insert_message(
            account_id=self._account_id,
            folder=folder,
            uid=int(msg.uid) if msg.uid else None,
            message_id=message_id,
            thread_id=thread_id,
            from_addr=msg.from_,
            from_name=msg.from_name or None,
            to_addrs=",".join(msg.to),
            cc_addrs=",".join(msg.cc),
            subject=subject,
            received_at=received_at,
            raw_html=(msg.html or None),
            sanitized_text=norm.text,
            has_attachments=1 if msg.attachments else 0,
            link_count=len(norm.links),
            quarantined=quarantined,
            quarantine_reason=quarantine_reason,
            screening_status=screening.status,
            screening_reason=screening.reason,
            screening_source=screening.source,
            header_meta=header_facts.dumps(facts),
            owner_private=1 if private_why else 0,
            private_rule=private_why or None,
        )
        try:
            if message_pk is not None and msg.reply_to:
                self.store.conn.execute("UPDATE messages SET reply_to_addrs=? WHERE id=?",
                                        (", ".join(msg.reply_to), message_pk))
                self.store.conn.commit()
        except Exception:  # noqa: BLE001 — a convenience; the mail is stored
            log.exception("Reply-To of msg %d not kept", message_pk)
        if message_pk is not None and not private_why:
            privacy.settle(self.store, message_pk, known_before)
        if message_pk is not None and "\\Seen" in msg.flags:
            # Already read on the server (another client): show it read here.
            try:
                self.store.adopt_server_seen(self._account_id, folder, [int(msg.uid)])
            except Exception:  # noqa: BLE001 — cosmetic; the periodic refresh retries
                log.debug("Seen adoption failed for msg %d", message_pk, exc_info=True)
        if message_pk is None:
            # Duplicate (account,folder,uid) — already ingested. If the first
            # attempt died after the insert (links/attachments), the row never
            # reached triage and would otherwise sit unclassified forever.
            if notify and msg.uid:
                try:
                    existing = self.store.message_pk_for_uid(self._account_id, folder, int(msg.uid))
                    if existing is not None:
                        self._complete_interrupted(msg, existing, norm.links)
                    if existing is not None and self.store.message_needs_processing(existing):
                        log.info("Re-queuing stored-but-untriaged message %d", existing)
                        self._finish_ingest(existing, True)
                except Exception:  # noqa: BLE001 — best-effort repair
                    log.exception("Re-queue check failed for uid %s", msg.uid)
            return False

        if quarantined:
            log.warning(
                "Message %d QUARANTINED at ingest (%s) — no LLM/bridge access "
                "until released in the UI.", message_pk, quarantine_reason,
            )
        if screening.category:
            # A category rule matched: record its classification so the Mail
            # page lists the message under the rule's own View/Tag entry. The
            # model never classifies FILED mail (it is withheld from AI).
            try:
                self.store.upsert_classification(
                    message_pk,
                    category=screening.category,
                    priority=int(screening.priority),
                    rationale=f"sender rule {screening.rule}",
                    injection_risk=None,
                    model_used=f"rule:{screening.rule}",
                )
            except Exception:  # noqa: BLE001 — the screening status already contains it
                log.exception("Rule classification failed for msg %d", message_pk)
        if private_why:
            log.info("Message %d is private to the owner (%s)", message_pk, private_why)
        if not ai_may_read(screening.status):
            log.info(
                "Message %d screened %s (%s) — body withheld from AI.",
                message_pk, screening.status, screening.reason,
            )

        self._store_extras(msg, message_pk, norm.links)

        # No header text here: a Message-ID is the sender's to choose.
        log.info(
            "Ingested '%s' uid=%s msg=%d links=%d notify=%s",
            self.account.name, msg.uid, message_pk, len(norm.links), notify,
        )
        return self._finish_ingest(message_pk, notify)

    def _store_extras(self, msg: SafeMessage, message_pk: int, links: list) -> None:
        """Everything that belongs to a stored message row: links, attachment
        files, tags and the search index. Best effort, step by step."""
        try:
            if links:
                self.store.add_links(message_pk, links)
        except Exception:  # noqa: BLE001 — link rows are secondary; the message must still triage
            log.exception("Link persistence failed for msg %d", message_pk)

        try:
            self._save_attachments(msg, message_pk)
        except Exception:  # noqa: BLE001 — attachment failure must not block mail
            log.exception("Attachment persistence failed for msg %d", message_pk)

        try:
            unsubscribe = _unsubscribe_target(msg.header("list-unsubscribe"))
            if unsubscribe:
                self.store.conn.execute(
                    "UPDATE messages SET unsubscribe=? WHERE id=?", (unsubscribe, message_pk)
                )
            self.store.on_ingested(message_pk)
        except Exception:  # noqa: BLE001 — tags and search are extras; mail is stored
            log.exception("Triage indexing failed for msg %d", message_pk)

    def _complete_interrupted(self, msg: SafeMessage, message_pk: int, links: list) -> None:
        """Finish a message whose first ingest died right after its row was
        written (process killed): its links, attachments, tags and search entry
        are missing. ``state_at`` is set by the last of those steps."""
        row = self.store.get_message(message_pk)
        if row is None or row["state_at"] is not None or row["purged_at"] is not None:
            return
        log.warning("Completing the interrupted ingest of message %d", message_pk)
        for table in ("message_links", "attachments"):
            self.store.conn.execute(f"DELETE FROM {table} WHERE message_id=?", (message_pk,))
        self.store.conn.commit()
        self._store_extras(msg, message_pk, links)

    def _store_stub(self, raw_msg, folder: str) -> bool:
        """Keep a visible trace of a message that could not be ingested: a row
        held for review that says so. Raises only when the store is busy."""
        try:
            msg = SafeMessage(raw_msg)
            message_pk = self.store.insert_message(
                account_id=self._account_id, folder=folder, uid=int(msg.uid),
                message_id=msg.message_id,
                thread_id=f"unreadable:{self._account_id}:{folder}:{msg.uid}",
                from_addr=msg.from_, from_name=msg.from_name or None,
                to_addrs="", cc_addrs="", subject=msg.subject or "(message could not be read)",
                received_at=_received_at(msg.date), raw_html=None,
                sanitized_text=UNREADABLE_NOTICE, has_attachments=0, link_count=0,
                screening_status="POTENTIAL_ISSUE",
                screening_reason="the message could not be read; held for review",
                owner_private=1, private_rule="check failed",  # unsure means private
            )
            if message_pk is None:
                return False
            self.store.on_ingested(message_pk)
            return True
        except sqlite3.OperationalError:
            raise
        except Exception:  # noqa: BLE001 — the cursor must move on whatever happens here
            log.exception("Could not store a stub for UID %s", getattr(raw_msg, "uid", "?"))
            return False

    def _save_attachments(self, msg, message_pk: int) -> None:
        """Persist attachment files to disk (size-capped, 0600, sanitized
        names). Bytes never enter the DB and are never shown to any LLM —
        they exist for the human to download from the local UI only."""
        attachments = list(msg.attachments or [])
        if not attachments:
            return
        max_bytes = int(self.security.attachment_max_bytes)
        max_count = int(self.security.attachment_max_count)
        root = data_dir() / "attachments" / str(int(message_pk))
        for index, att in enumerate(attachments):
            if index >= max_count + MAX_SKIPPED_ROWS:
                self.store.add_attachment(
                    message_pk, f"{len(attachments) - index} more", None, 0, None,
                    skipped_reason=f"over per-message cap ({max_count})",
                )
                break
            name = f"part-{index + 1}"
            content_type = None
            try:
                content_type = clean(getattr(att, "content_type", None)) or None
                name = _safe_attachment_name(clean(getattr(att, "filename", "")) or name)
                if index >= max_count:
                    # Not decoded: a part past the cap must cost nothing, so its
                    # size is not known either.
                    self.store.add_attachment(
                        message_pk, name, content_type, 0, None,
                        skipped_reason=f"over per-message cap ({max_count})",
                    )
                    continue
                payload = getattr(att, "payload", b"") or b""
                if len(payload) > max_bytes:
                    self.store.add_attachment(
                        message_pk, name, content_type, len(payload), None,
                        skipped_reason=f"over size cap ({max_bytes} bytes)",
                    )
                    continue
                root.mkdir(parents=True, exist_ok=True)
                os.chmod(root, stat.S_IRWXU)
                target = root / f"{index + 1:02d}_{name}"
                with open(target, "wb") as fh:
                    fh.write(payload)
                os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)
                self.store.add_attachment(
                    message_pk, name, content_type, len(payload), str(target),
                    sha256=hashlib.sha256(payload).hexdigest(),
                )
            except Exception as e:  # noqa: BLE001 — one bad part must not cost the others
                log.warning("Attachment %d of msg %d could not be saved: %s",
                            index + 1, message_pk, type(e).__name__)
                self.store.add_attachment(
                    message_pk, name, content_type, 0, None,
                    skipped_reason=f"could not be read or saved ({type(e).__name__})",
                )

    def _finish_ingest(self, message_pk: int, notify: bool) -> bool:
        if notify:
            try:
                self.on_new_message(message_pk)
            except Exception:  # noqa: BLE001 — callback must not break ingest
                log.exception("on_new_message callback failed for msg %d", message_pk)
        return True
