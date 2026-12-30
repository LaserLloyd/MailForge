"""Read the server's Sent folder, so Sent shows mail written in another program too.

Each mailbox is looked at when the service starts, every few minutes and after "Check mail now".
The first look takes the last twelve months (older mail stays in the folder on the server); from
then on everything new. A mail deleted from the folder leaves Sent as well. Nothing is changed on the
server, and nothing collected here reaches an agent or a model (``db/sent_copies_store.py``).
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Any

from imap_tools import AND

from . import html_render
from .imap_listener import (
    FETCH_BULK, FETCH_CHUNK, _find_sent_folder, _login, _received_at, compute_thread_id,
    folder_uidvalidity, open_mailbox,
)
from .safe_parse import SafeMessage, clean

log = logging.getLogger(__name__)

SYNC_EVERY_S = 300
FIRST_LOOK = timedelta(days=365)
#: Set to look before the next round: "Check mail now" was pressed, or MailForge put a copy there.
look_now = threading.Event()


def _file_name(att: Any, index: int) -> str:
    return clean(getattr(att, "filename", "")) or f"part-{index + 1}"


def _fields(raw: Any) -> dict[str, Any]:
    msg = SafeMessage(raw)
    reply_to = msg.header("in-reply-to")
    files = [{"name": _file_name(a, i), "size": len(getattr(a, "payload", b"") or b"")}
             for i, a in enumerate(msg.attachments or [])]
    text = html_render.tidy_text(msg.text) if msg.text.strip() else html_render.extract_text(msg.html)
    return {
        "message_id": msg.message_id,
        "thread_id": compute_thread_id(msg.message_id, reply_to, msg.header("references"), msg.subject),
        "in_reply_to": reply_to,
        "from_addr": msg.from_,
        "to_addrs": ", ".join(msg.to),
        "cc_addrs": ", ".join(msg.cc) or None,
        "bcc_addrs": msg.header("bcc") or None,
        "subject": msg.subject,
        "body": text,
        "raw_html": msg.html or None,
        "files_json": json.dumps(files, ensure_ascii=False) if files else None,
        "created_at": _received_at(msg.date),
    }


def sync_account(store: Any, account: Any, stop: threading.Event | None = None) -> int:
    """Bring one mailbox's Sent mail up to date; how many mails are new here."""
    account_id = store.account_id(account.name)
    if account_id is None:
        return 0
    with open_mailbox(account.host, account.port) as mailbox:
        _login(mailbox, account)
        folder = _find_sent_folder(mailbox)
        if folder is None:
            return 0
        mailbox.folder.set(folder, readonly=True)
        validity = folder_uidvalidity(mailbox, folder) or 0
        on_server = {int(u) for u in mailbox.uids()}
        known = store.sent_copy_uids(account_id, folder, validity)
        store.drop_sent_copies(account_id, folder, validity, known - on_server)
        wanted = on_server - known
        if wanted:
            since = (datetime.now(timezone.utc) - FIRST_LOOK).date()
            wanted &= {int(u) for u in mailbox.uids(AND(date_gte=since))}
        newest_first = sorted(wanted, reverse=True)
        for start in range(0, len(newest_first), FETCH_CHUNK):
            if stop is not None and stop.is_set():
                break  # the rest is new again at the next start
            chunk = [str(u) for u in newest_first[start:start + FETCH_CHUNK]]
            for raw in mailbox.fetch(AND(uid=chunk), mark_seen=False, bulk=FETCH_BULK):
                store.add_sent_copy(account_id=account_id, folder=folder, uidvalidity=validity,
                                    uid=int(raw.uid), **_fields(raw))
    return len(wanted)


def sync_all(store: Any, settings: Any, stop: threading.Event | None = None) -> int:
    """Every mailbox, on a connection of its own (worker thread). One that cannot be reached
    does not keep the others from being read; the inbox says why it is not reachable."""
    from .retention import _private_store

    own = _private_store(store)
    new = 0
    try:
        for account in list(getattr(settings, "imap_accounts", []) or []):
            try:
                new += sync_account(own or store, account, stop)
            except Exception as e:  # noqa: BLE001
                log.warning("Sent folder of '%s' could not be read: %s", account.name, type(e).__name__)
    finally:
        if own is not None:
            own.close()
    return new


def load_file(settings: Any, copy: Any, index: int) -> bytes:
    """One file of a sent mail, read from the server now. ``copy`` is a ``sent_copies`` row."""
    account = next((a for a in getattr(settings, "imap_accounts", []) or [] if a.name == copy["mailbox"]), None)
    if account is None:
        raise RuntimeError("This mailbox is no longer set up here.")
    with open_mailbox(account.host, account.port) as mailbox:
        _login(mailbox, account)
        mailbox.folder.set(copy["folder"], readonly=True)
        if (folder_uidvalidity(mailbox, copy["folder"]) or 0) == int(copy["uidvalidity"]):
            for raw in mailbox.fetch(AND(uid=[str(copy["uid"])]), mark_seen=False, bulk=False):
                files = list(SafeMessage(raw).attachments or [])
                if index < len(files):
                    return bytes(getattr(files[index], "payload", b"") or b"")
    raise RuntimeError("The mail is no longer in the Sent folder on the server.")
