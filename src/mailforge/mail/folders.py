"""Mailbox folders for filing (Receipts, Payments), server-side moves, and
recovery of deleted money mail from the provider's Trash.

Why real folders: tags live in MailForge only. For taxes the mail must be
findable in ANY mail client and exportable by an accountant, so Receipt mail
is filed in a ``Receipts`` folder and Payment mail in ``Payments`` on the
mail server (on Gmail-style servers a folder is a label; CREATE works the
same). Folder names follow the server's hierarchy: a server whose folders all
live under ``INBOX`` with a ``.`` separator gets ``INBOX.Receipts``.

Every server write here is a ``UID MOVE`` of an exact, verified UID (the
Message-ID is re-read first). Nothing in this module expunges, deletes or
empties anything, and nothing sends mail.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from imap_tools import AND, Header, MailBox
from imap_tools.utils import encode_folder

from .imap_listener import FETCH_BULK, _login, folder_uidvalidity, open_mailbox
from .safe_parse import SafeMessage, clean_message_id
from .seen_sync import store_flag
from .server_delete import IMAP_ERRORS, _capabilities, _check, _norm_msgid, find_trash_folder

log = logging.getLogger(__name__)

JUNK_FOLDER_CANDIDATES = ("Junk", "Spam", "Junk E-mail", "[Gmail]/Spam", "INBOX.Junk", "INBOX.Spam")
ROLE_SETTING = {"receipts": "receipts_folder", "payments": "payments_folder"}


class MoveRefused(RuntimeError):
    """The server cannot do an exact UID MOVE; nothing was changed."""


# --------------------------------------------------------------------------- #
# Folder names
# --------------------------------------------------------------------------- #
def _folders(mailbox: MailBox) -> list[Any]:
    return list(mailbox.folder.list())


def hierarchy(mailbox: MailBox, folders: list[Any] | None = None) -> tuple[str, str]:
    """``(prefix, delimiter)`` new top-level folders should use.

    Courier-style servers keep every folder under ``INBOX`` (``INBOX.Sent``);
    a folder created at the top level there is refused or hidden.
    """
    folders = folders if folders is not None else _folders(mailbox)
    delim = "/"
    for f in folders:
        d = getattr(f, "delim", None)
        if d:
            delim = str(d)
            break
    names = [str(f.name) for f in folders]
    others = [n for n in names if n.upper() != "INBOX"]
    if others and all(n.upper().startswith("INBOX" + delim.upper()) for n in others):
        return "INBOX" + delim, delim
    return "", delim


def folder_name(mailbox: MailBox, wanted: str, folders: list[Any] | None = None) -> str:
    """The full name for ``wanted`` on this server, matching an existing folder
    case-insensitively (with or without the INBOX prefix) if there is one."""
    folders = folders if folders is not None else _folders(mailbox)
    prefix, delim = hierarchy(mailbox, folders)
    wanted = wanted.strip().strip(delim)
    for f in folders:
        name = str(f.name)
        tail = name.split(delim)[-1] if delim else name
        if name.lower() == wanted.lower() or (
            tail.lower() == wanted.lower() and name.lower() in
            {wanted.lower(), (prefix + wanted).lower()}
        ):
            return name
    return prefix + wanted


def ensure_folder(mailbox: MailBox, wanted: str) -> str:
    """Return the folder's full name, creating (and subscribing) it if missing."""
    folders = _folders(mailbox)
    name = folder_name(mailbox, wanted, folders)
    if name not in {str(f.name) for f in folders}:
        _check(mailbox.client.create(encode_folder(name)), "CREATE")
        try:
            mailbox.client.subscribe(encode_folder(name))
        except IMAP_ERRORS:
            pass
        log.info("Created folder %s", name)
    return name


def _special_use_blocked(folders: list[Any]) -> set[str]:
    from ..agents.store import FORBIDDEN_SPECIAL_USE

    return {
        str(f.name) for f in folders
        if {str(x).lower() for x in (getattr(f, "flags", None) or ())} & FORBIDDEN_SPECIAL_USE
    }


def special_use_names(account: Any, *, opener: Callable[[Any], Any] | None = None) -> set[str]:
    """Folder names the server flags Trash / Junk / Drafts / Sent. Best effort:
    an unreachable server gives an empty set (the move itself checks again)."""
    try:
        with (opener(account) if opener else _open(account)) as mailbox:
            return _special_use_blocked(_folders(mailbox))
    except (*IMAP_ERRORS, OSError):
        return set()


#: How long a mailbox's folder list is reused before the server is asked again.
FOLDER_LIST_TTL_S = 300.0
_FOLDER_CACHE: dict[str, tuple[float, list[str]]] = {}


def forbidden_move_target(name: str, blocked: Iterable[str] = ()) -> bool:
    """True for INBOX, a Trash / Junk / Sent / Drafts word in any common language, or a folder
    the server flags that way. None of these is ever a place an agent may move mail to."""
    from ..agents.store import folder_word_forbidden

    return (str(name).upper() == "INBOX" or folder_word_forbidden(name)
            or str(name) in set(blocked))


def move_targets(account: Any, *, refresh: bool = False, opener: Callable[[Any], Any] | None = None,
                 ttl: float = FOLDER_LIST_TTL_S, clock: Callable[[], float] | None = None,
                 ) -> list[str]:
    """The folders of one mailbox an owner may allow an agent to move mail into, read from the
    server and cached for ``ttl`` seconds (``refresh=True`` asks again). When the server cannot
    be reached the last list is returned if there is one, else the error is raised."""
    import time as _time

    now = (clock or _time.monotonic)()
    key = str(getattr(account, "name", "") or getattr(account, "username", ""))
    hit = _FOLDER_CACHE.get(key)
    if hit is not None and not refresh and now - hit[0] < ttl:
        return list(hit[1])
    try:
        with (opener(account) if opener else _open(account)) as mailbox:
            folders = _folders(mailbox)
    except (*IMAP_ERRORS, OSError):
        if hit is not None:
            return list(hit[1])
        raise
    blocked = _special_use_blocked(folders)
    names = sorted({str(f.name) for f in folders if not forbidden_move_target(str(f.name), blocked)},
                   key=str.lower)
    _FOLDER_CACHE[key] = (now, names)
    return list(names)


def cached_move_targets(account: Any, *, max_age: float | None = None,
                        clock: Callable[[], float] | None = None) -> list[str] | None:
    """The last folder list for a mailbox, or None when it was never read (or, with ``max_age``,
    is older than that). Never calls the server."""
    import time as _time

    hit = _FOLDER_CACHE.get(str(getattr(account, "name", "") or getattr(account, "username", "")))
    if hit is None or (max_age is not None and (clock or _time.monotonic)() - hit[0] >= max_age):
        return None
    return list(hit[1])


def forget_folder_list(account: Any) -> None:
    _FOLDER_CACHE.pop(str(getattr(account, "name", "") or getattr(account, "username", "")), None)


def role_folder(mailbox: MailBox, role: str, settings: Any) -> str:
    """Destination folder for a move role (``receipts``/``payments``/``inbox``),
    or ``folder:<name>`` for one existing folder by name (an agent's move to a
    folder the owner ticked), or ``restore:<name>`` (an Undo moving mail back
    where it was)."""
    if role == "inbox":
        return "INBOX"
    if role.startswith("restore:"):
        # An Undo moving mail back to where it came from: the owner's own folder,
        # whatever it is called. Only agent-chosen targets (folder:) are restricted.
        name = role[len("restore:"):]
        if not name:
            raise MoveRefused("no folder named")
        return name
    if role.startswith("folder:"):
        name = role[len("folder:"):]
        if not name:
            raise MoveRefused("no folder named")
        from ..agents.store import folder_word_forbidden

        if name.upper() != "INBOX":
            if folder_word_forbidden(name):
                raise MoveRefused(f"{name!r} is a Trash, Junk, Sent or Drafts folder")
            folders = _folders(mailbox)
            if name in _special_use_blocked(folders):
                raise MoveRefused(f"{name!r} is flagged Trash, Junk, Sent or Drafts by the server")
            if name not in {str(f.name) for f in folders}:
                raise MoveRefused(f"the folder {name!r} does not exist on the server")
        return name
    tagging = getattr(settings, "tagging", None)
    wanted = getattr(tagging, ROLE_SETTING[role], role.title()) if tagging else role.title()
    return ensure_folder(mailbox, str(wanted or role.title()))


def find_junk_folder(mailbox: MailBox) -> str | None:
    try:
        folders = _folders(mailbox)
    except IMAP_ERRORS:
        return None
    names = {str(f.name) for f in folders}
    for cand in JUNK_FOLDER_CANDIDATES:
        if cand in names:
            return cand
    for f in folders:
        if "\\junk" in {str(x).lower() for x in (getattr(f, "flags", None) or ())}:
            return str(f.name)
    return None


# --------------------------------------------------------------------------- #
# Moves
# --------------------------------------------------------------------------- #
def _expand(uidset: str) -> list[int]:
    out: list[int] = []
    for part in str(uidset).split(","):
        if ":" in part:
            a, b = part.split(":", 1)
            lo, hi = int(a), int(b)
            out.extend(range(lo, hi + 1) if lo <= hi else range(lo, hi - 1, -1))
        elif part.strip():
            out.append(int(part))
    return out


def parse_copyuid(data: Iterable[Any]) -> dict[int, int]:
    """``{old uid: new uid}`` from COPYUID response codes (RFC 4315)."""
    mapping: dict[int, int] = {}
    for item in data or ():
        text = item.decode("ascii", "replace") if isinstance(item, bytes) else str(item or "")
        m = re.search(r"(\d+)\s+([\d:,]+)\s+([\d:,]+)", text)
        if not m:
            continue
        src, dst = _expand(m.group(2)), _expand(m.group(3))
        if len(src) == len(dst):
            mapping.update(zip(src, dst))
    return mapping


def verify_uid(mailbox: MailBox, uid: int, message_id_header: str | None,
               *, confirmed: bool = False) -> bool:
    """True when ``uid`` in the selected folder still holds that message. A
    message without a Message-ID cannot be checked: that is a no, unless the
    caller has ``confirmed`` that the folder's UIDs still mean the same."""
    want = _norm_msgid(message_id_header)
    if not want and not confirmed:
        return False
    for msg in mailbox.fetch(AND(uid=[str(uid)]), headers_only=True, mark_seen=False, bulk=True):
        vals = (msg.headers or {}).get("message-id") or ("",)
        return not want or _norm_msgid(vals[0]) == want
    return False


def _uidvalidity_state(store: Any, mailbox: MailBox, account_id: int, folder: str) -> bool | None:
    """Whether the selected folder still has the UIDVALIDITY recorded at ingest;
    None when it was never recorded or the server does not say."""
    known = store.mailbox_uidvalidity(account_id, folder)
    current = folder_uidvalidity(mailbox, folder) if known is not None else None
    return None if current is None else current == known


def _landed(mailbox: MailBox, folder: str, message_id_header: str | None) -> int | None:
    """The UID of the one message with that Message-ID in ``folder``, else None."""
    want = clean_message_id(message_id_header)
    if not want:
        return None
    mailbox.folder.set(folder)
    uids = list(mailbox.uids(AND(header=Header("Message-ID", want))))[-50:]
    found = [int(u) for u in uids if verify_uid(mailbox, int(u), want)]
    return found[0] if len(found) == 1 else None


def move_uid(mailbox: MailBox, uid: int, destination: str) -> int | None:
    """``UID MOVE`` one message out of the selected folder. Returns its new UID
    when the server reports it (UIDPLUS), else None. Refuses servers without
    MOVE rather than COPY + EXPUNGE."""
    caps = _capabilities(mailbox)
    if "MOVE" not in caps:
        raise MoveRefused("server lacks MOVE; refusing COPY + EXPUNGE")
    mailbox.client.untagged_responses.pop("COPYUID", None)
    _check(mailbox.client.uid("MOVE", str(int(uid)), encode_folder(destination)), "UID MOVE")
    data = mailbox.client.untagged_responses.pop("COPYUID", None) or []
    return parse_copyuid(data).get(int(uid))


def process_moves(store: Any, settings: Any, *, now_iso: str | None = None,
                  opener: Callable[[Any], Any] | None = None) -> dict[str, int]:
    """Run every due queued move (quick-pick filing, restores). Per account one
    connection; a failure leaves the move queued for a later attempt."""
    due = store.due_server_moves(now_iso)
    stats = {"done": 0, "failed": 0}
    if not due:
        return stats
    accounts = {a.name: a for a in (getattr(settings, "imap_accounts", None) or [])}
    by_account: dict[int, list[Any]] = {}
    for mv in due:
        by_account.setdefault(int(mv["account_id"]), []).append(mv)
    for account_id, moves in by_account.items():
        row = store.conn.execute("SELECT name FROM accounts WHERE id=?", (account_id,)).fetchone()
        account = accounts.get(str(row["name"])) if row else None
        if account is None:
            for mv in moves:
                if not store.claim_server_move(int(mv["id"])):
                    continue
                store.record_server_move(int(mv["id"]), ok=False, error="mailbox not configured")
                stats["failed"] += 1
            continue
        try:
            cm = opener(account) if opener else _open(account)
            with cm as mailbox:
                for mv in moves:
                    # Claim first: an Undo that cancelled it meanwhile wins.
                    if not store.claim_server_move(int(mv["id"])):
                        continue
                    try:
                        dest = role_folder(mailbox, str(mv["to_role"]), settings)
                        mailbox.folder.set(str(mv["from_folder"]))
                        same = _uidvalidity_state(store, mailbox, account_id, str(mv["from_folder"]))
                        if same is False:
                            raise MoveRefused("the mail server renumbered the folder")
                        if not verify_uid(mailbox, int(mv["from_uid"]), mv["message_id_header"],
                                          confirmed=bool(same)):
                            # An earlier try may have moved it without us hearing the
                            # answer (timeout, crash): then it is done, not failed.
                            tried = int(mv["attempts"] or 0) > 0 or mv["claimed_at"] is not None
                            uid = _landed(mailbox, dest, mv["message_id_header"]) if tried else None
                            if uid is None:
                                raise MoveRefused("message is no longer at that UID")
                            store.record_server_move(int(mv["id"]), ok=True, to_folder=dest,
                                                     new_uid=uid)
                            stats["done"] += 1
                            continue
                        if mv["message_id"] is not None:
                            # A star of the last minutes goes along: later the mail is out of the watched folder.
                            star = store.get_message(int(mv["message_id"]))
                            if star is not None and star["star_sync_pending"]:
                                try:
                                    store_flag(mailbox, [int(mv["from_uid"])], bool(star["starred"]), r"\Flagged")
                                    store.record_star_pushed(int(star["id"]), int(star["starred"]))
                                except IMAP_ERRORS as e:  # the mail is filed all the same
                                    log.warning("A star could not go along with a move: %s", type(e).__name__)
                            store.conn.execute(
                                "UPDATE messages SET move_target=? WHERE id=?",
                                (dest, int(mv["message_id"])),
                            )
                            store.conn.commit()
                        new_uid = move_uid(mailbox, int(mv["from_uid"]), dest)
                        store.record_server_move(int(mv["id"]), ok=True, to_folder=dest,
                                                 new_uid=new_uid)
                        stats["done"] += 1
                    except Exception as e:  # never leave a claimed move behind, whatever failed
                        if mv["message_id"] is not None:
                            store.conn.execute(
                                "UPDATE messages SET move_target=NULL WHERE id=?",
                                (int(mv["message_id"]),),
                            )
                        store.record_server_move(int(mv["id"]), ok=False,
                                                 error=f"{type(e).__name__}: {e}")
                        stats["failed"] += 1
        except Exception as e:  # login failure, server down, anything else: a visible failure
            for mv in moves:
                # Moves that already finished above are not 'pending' any more
                # and are left alone by record_server_move.
                if store.claim_server_move(int(mv["id"])):
                    store.record_server_move(int(mv["id"]), ok=False,
                                             error=f"{type(e).__name__}: {e}")
                    stats["failed"] += 1
    return stats


class _open:
    """Logged-in mailbox as a context manager."""

    def __init__(self, account: Any) -> None:
        self.account = account
        self.mailbox: MailBox | None = None

    def __enter__(self) -> MailBox:
        self.mailbox = open_mailbox(self.account.host, self.account.port)
        self.mailbox.__enter__()
        _login(self.mailbox, self.account)
        return self.mailbox

    def __exit__(self, *exc: Any) -> bool:
        if self.mailbox is not None:
            self.mailbox.__exit__(*exc)
        return False


def auto_file_candidates(store: Any, since_iso: str, limit: int = 50) -> list[tuple[int, str]]:
    """Mail that arrived after auto-filing was turned on, tagged Receipt or
    Payment by a RULE at rule-level confidence, still in the inbox."""
    from ..triage.tags import CONFIDENT

    rows = store.conn.execute(
        "SELECT m.id, t.tag FROM messages m JOIN message_tags t ON t.message_id=m.id "
        "WHERE t.tag IN ('receipt','payment') AND t.removed=0 AND t.source IN ('rule','sender_rule',"
        "'user') AND t.source NOT LIKE 'agent:%' AND t.confidence>=? AND m.folder='INBOX' AND m.purged_at IS NULL AND m.trashed=0 "
        "AND m.found_in_trash=0 AND datetime(m.received_at)>=datetime(?) AND m.id NOT IN "
        "(SELECT message_id FROM server_moves WHERE message_id IS NOT NULL) LIMIT ?",
        (CONFIDENT, since_iso, int(limit)),
    ).fetchall()
    return [(int(r["id"]), "receipts" if r["tag"] == "receipt" else "payments") for r in rows]


def file_message(store: Any, message_id: int, role: str, *, delay_s: float = 15.0,
                 action_id: int | None = None) -> int | None:
    """Mark a message filed (Done, under Saved) and queue its server move."""
    store.set_messages_archived([int(message_id)], True)
    return store.queue_server_move(int(message_id), role, delay_s=delay_s,
                                   reason=f"file:{role}", action_id=action_id)


# --------------------------------------------------------------------------- #
# Trash recovery
# --------------------------------------------------------------------------- #
RECOVER_TAGS = ("receipt", "payment", "invoice", "tax", "statement")
RESTORE_TAGS = ("receipt", "payment", "invoice", "tax")


@dataclass
class TrashFind:
    account: str
    folder: str
    uid: int
    date: str
    from_domain: str
    subject30: str
    message_id: str
    tags: dict[str, float] = field(default_factory=dict)
    reasons: dict[str, str] = field(default_factory=dict)
    in_store: str = ""  # "" | "live" | "local-trash" | "purged"
    from_addr: str = ""
    subject: str = ""

    def best(self) -> str:
        return max(self.tags, key=self.tags.get) if self.tags else ""

    def confident_restore_tag(self, threshold: float) -> str:
        """The tag that decides where a confident find goes, else ''."""
        for tag in ("receipt", "payment", "invoice", "tax"):
            if self.tags.get(tag, 0.0) >= threshold:
                return tag
        return ""


@dataclass
class TrashReport:
    account: str
    folder: str = ""
    total: int = 0
    oldest: str = ""
    newest: str = ""
    junk_folder: str = ""
    junk_total: int = 0
    finds: list[TrashFind] = field(default_factory=list)
    #: Normalised Message-IDs of everything in Trash (to tell what is gone).
    message_ids: set[str] = field(default_factory=set)
    error: str = ""


def _store_state(store: Any, account_id: int | None, message_id: str) -> str:
    if not message_id or account_id is None:
        return ""
    row = store.conn.execute(
        "SELECT purged_at, trashed FROM messages WHERE account_id=? AND message_id=? "
        "ORDER BY id DESC LIMIT 1",
        (int(account_id), message_id),
    ).fetchone()
    if row is None:
        return ""
    if row["purged_at"]:
        return "purged"
    return "local-trash" if int(row["trashed"] or 0) else "live"


def _tag_parsed(msg: Any) -> Any:
    from ..triage.tags import tag_message
    from .header_facts import extract_header_facts
    from .normalize import normalize_email
    from .sanitize import prefer_plain

    msg = msg if isinstance(msg, SafeMessage) else SafeMessage(msg)
    body = prefer_plain(msg.text, msg.html)
    text = normalize_email(body, is_html=False).text
    try:
        facts = extract_header_facts(msg.headers)
    except Exception:  # noqa: BLE001
        facts = {}
    names = []
    for a in msg.attachments:
        try:
            names.append(str(getattr(a, "filename", "") or ""))
        except Exception:  # noqa: BLE001 — undecodable name
            continue
    return tag_message(
        subject=msg.subject,
        text=text,
        from_addr=msg.from_,
        from_name=msg.from_name,
        attachments=names,
        header_meta=facts,
    )


def scan_trash(store: Any, account: Any, *, opener: Callable[[Any], Any] | None = None,
               chunk: int = 40) -> TrashReport:
    """READ-ONLY scan of one mailbox's Trash: count, date range, and the rule
    tags of every message. Selects the folder read-only and fetches with
    BODY.PEEK, so nothing (not even \\Seen) changes on the server."""
    from datetime import datetime as _dt

    from ..triage.tags import sender_domain

    report = TrashReport(account=account.name)
    acc_row = store.conn.execute("SELECT id FROM accounts WHERE name=?", (account.name,)).fetchone()
    account_id = int(acc_row["id"]) if acc_row else None
    try:
        cm = opener(account) if opener else _open(account)
        with cm as mailbox:
            trash = find_trash_folder(mailbox)
            junk = find_junk_folder(mailbox)
            if junk:
                report.junk_folder = junk
                try:
                    report.junk_total = int(mailbox.folder.status(junk, ["MESSAGES"]).get("MESSAGES") or 0)
                except IMAP_ERRORS:
                    pass
            if not trash:
                report.error = "no trash folder"
                return report
            report.folder = trash
            mailbox.folder.set(trash, readonly=True)
            uids = [int(u) for u in mailbox.uids()]
            report.total = len(uids)
            dates: list[str] = []
            for i in range(0, len(uids), chunk):
                part = [str(u) for u in uids[i : i + chunk]]
                for raw_msg in mailbox.fetch(AND(uid=part), mark_seen=False, bulk=FETCH_BULK):
                    msg = SafeMessage(raw_msg)
                    when = msg.date.isoformat() if isinstance(msg.date, _dt) and msg.date.year > 1971 else ""
                    if when:
                        dates.append(when)
                    mid = msg.message_id
                    if mid:
                        report.message_ids.add(_norm_msgid(mid))
                    result = _tag_parsed(msg)
                    money = {k: h for k, h in result.hits.items() if k in RECOVER_TAGS}
                    if not money:
                        continue
                    report.finds.append(TrashFind(
                        account=account.name, folder=trash, uid=int(msg.uid), date=when,
                        from_domain=sender_domain(msg.from_),
                        subject30=msg.subject[:30],
                        message_id=str(mid or ""),
                        tags={k: h.confidence for k, h in money.items()},
                        reasons={k: h.reason for k, h in money.items()},
                        in_store=_store_state(store, account_id, str(mid or "")),
                        from_addr=msg.from_,
                        subject=msg.subject,
                    ))
            if dates:
                ordered = sorted(dates)
                report.oldest, report.newest = ordered[0], ordered[-1]
    except IMAP_ERRORS as e:
        report.error = f"{type(e).__name__}: {e}"
    return report


def _log_line(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _taught_spam(store: Any, account: Any) -> Callable[[TrashFind], bool]:
    """``find -> True`` when a person marked that sender (or that exact
    subject pattern) as spam in this mailbox's site."""
    from ..security.inbound_screening import _learned_label

    site = str(getattr(account, "site_id", "") or "main")
    try:
        examples = list(store.screening_examples(site))
    except Exception:  # noqa: BLE001
        examples = []

    def check(f: TrashFind) -> bool:
        if not examples or not f.from_addr:
            return False
        hit = _learned_label(examples, f.from_addr, f.subject)
        return bool(hit and hit[0] == "SPAM")

    return check


def _same_find(mailbox: MailBox, f: TrashFind) -> bool:
    """``f.uid`` in the selected Trash is still the scanned message (by sender and
    subject when it has no Message-ID)."""
    if f.message_id:
        return verify_uid(mailbox, f.uid, f.message_id)
    for raw in mailbox.fetch(AND(uid=[str(f.uid)]), headers_only=True, mark_seen=False, bulk=True):
        msg = SafeMessage(raw)
        return not msg.message_id and (msg.from_, msg.subject) == (f.from_addr, f.subject)
    return False


def restore_from_trash(
    store: Any,
    settings: Any,
    account: Any,
    finds: list[TrashFind],
    *,
    log_path: Path,
    threshold: float,
    opener: Callable[[Any], Any] | None = None,
    ingest: Callable[[Any, Any, str], int | None] | None = None,
) -> dict[str, Any]:
    """MOVE the confident finds out of Trash, one by one, logging each move.

    Receipt -> the Receipts folder, Payment -> Payments, Invoice/Tax (without
    either) -> INBOX. Uncertain finds are NOT moved: they are stored locally as
    "Found in Trash" rows (left in Trash at the provider) for one-tap review.
    ``ingest(mailbox, msg, folder)`` stores a moved or found message locally.
    Never expunges, never empties Trash, never touches any other message.
    """
    stats: dict[str, Any] = {"moved": 0, "review": 0, "skipped": 0, "errors": []}
    if not finds:
        return stats
    trash = finds[0].folder
    taught_spam = _taught_spam(store, account)
    with (opener(account) if opener else _open(account)) as mailbox:
        dest_for = {}
        for f in finds:
            tag = f.confident_restore_tag(threshold)
            # Mail from a sender you marked as spam is never moved on its own:
            # it waits for review even when its subject looks like money.
            if tag and taught_spam(f):
                tag = ""
            mailbox.folder.set(trash)
            if not _same_find(mailbox, f):
                stats["skipped"] += 1
                continue
            if not tag:
                if ingest is not None:
                    for msg in mailbox.fetch(AND(uid=[str(f.uid)]), mark_seen=False, bulk=True):
                        ingest(mailbox, msg, trash)
                stats["review"] += 1
                continue
            role = {"receipt": "receipts", "payment": "payments"}.get(tag, "inbox")
            if role not in dest_for:
                dest_for[role] = role_folder(mailbox, role, settings)
            dest = dest_for[role]
            mailbox.folder.set(trash)
            try:
                new_uid = move_uid(mailbox, f.uid, dest)
            except (MoveRefused, *IMAP_ERRORS) as e:
                stats["errors"].append(f"{f.uid}: {type(e).__name__}")
                continue
            _log_line(log_path, {
                "at": datetime.now(timezone.utc).isoformat(), "account": account.name,
                "from_folder": trash, "uid": f.uid, "to_folder": dest, "new_uid": new_uid,
                "message_id": f.message_id, "date": f.date, "tag": tag,
                "from_domain": f.from_domain,
            })
            stats["moved"] += 1
            if ingest is not None and new_uid is not None and role != "inbox":
                mailbox.folder.set(dest)
                for msg in mailbox.fetch(AND(uid=[str(new_uid)]), mark_seen=False, bulk=True):
                    ingest(mailbox, msg, dest)
    return stats


def undo_restore(account: Any, log_path: Path, *, opener: Callable[[Any], Any] | None = None,
                 store: Any = None) -> dict[str, int]:
    """Move every logged restore of ``account`` back to the folder it came from
    (its Trash), verifying the Message-ID first. Appends ``undo`` records."""
    stats = {"moved_back": 0, "skipped": 0}
    records = [json.loads(line) for line in Path(log_path).read_text(encoding="utf-8").splitlines()
               if line.strip()]
    undone = {(r["account"], r["to_folder"], r.get("new_uid")) for r in records if r.get("undo")}
    todo = [r for r in records if not r.get("undo") and r["account"] == account.name
            and (r["account"], r["to_folder"], r.get("new_uid")) not in undone]
    if not todo:
        return stats
    with (opener(account) if opener else _open(account)) as mailbox:
        for r in todo:
            uid = r.get("new_uid")
            if uid is None:
                stats["skipped"] += 1
                continue
            mailbox.folder.set(r["to_folder"])
            if not verify_uid(mailbox, int(uid), r.get("message_id")):
                stats["skipped"] += 1
                continue
            back = move_uid(mailbox, int(uid), r["from_folder"])
            _log_line(Path(log_path), {**r, "undo": True, "at": datetime.now(timezone.utc).isoformat(),
                                       "back_uid": back})
            if store is not None:
                store.conn.execute(
                    "UPDATE messages SET found_in_trash=1, folder=?, uid=?, "
                    "server_deleted_at=COALESCE(server_deleted_at,?) WHERE message_id=? "
                    "AND folder=? AND uid=?",
                    (r["from_folder"], back if back is not None else -abs(int(uid)),
                     datetime.now(timezone.utc).isoformat(),
                     r.get("message_id"), r["to_folder"], int(uid)),
                )
                store.conn.commit()
            stats["moved_back"] += 1
    return stats


def report_dict(report: TrashReport) -> dict[str, Any]:
    d = asdict(report)
    d["finds"] = len(report.finds)
    d["message_ids"] = len(report.message_ids)
    return d


MOVE_POLL_S = 15


def move_pass(store: Any, settings: Any) -> dict[str, int]:
    """One pass of the move worker: auto-file (if on) and run due moves."""
    tagging = getattr(settings, "tagging", None)
    if tagging is not None and getattr(tagging, "auto_file", False):
        since = store.triage_meta("auto_file_since")
        if since:
            for mid, role in auto_file_candidates(store, since):
                file_message(store, mid, role, delay_s=0)
    return process_moves(store, settings)


def move_pass_isolated(store: Any, settings: Any) -> dict[str, int]:
    """:func:`move_pass` on a private connection (worker thread)."""
    from .retention import _private_store

    own = _private_store(store)
    if own is None:
        return move_pass(store, settings)
    try:
        return move_pass(own, settings)
    finally:
        own.close()
