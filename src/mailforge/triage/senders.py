"""Who sends newsletters and ads, and how to stop them. Read from stored mail; nothing here
opens a link or sends anything: unsubscribing is always the person's own click."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

DAYS = 90
MIN_MAILS = 2
_META = "unsub:"


@dataclass(frozen=True)
class Sender:
    addr: str
    name: str
    count: int  # in the last DAYS days
    waiting: int  # still in New or Later
    last_at: str
    unsubscribe: str  # newest https or mailto target, "" when the mail names none
    asked_at: str = ""  # when the person opened the unsubscribe page or mail
    since: int = 0  # mails that arrived more than two days after that


def bulk_senders(store: Any, account: str | None = None, *, days: int = DAYS) -> list[Sender]:
    """Senders of mail labelled Junk or tagged Newsletter, busiest first."""
    floor = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    sql = (
        "SELECT lower(m.from_addr) AS addr, m.from_name, m.received_at, m.unsubscribe, m.triage_state, "
        "m.archived, m.trashed FROM messages m JOIN accounts a ON a.id=m.account_id "
        "WHERE m.purged_at IS NULL AND m.found_in_trash=0 AND COALESCE(m.from_addr,'')!='' "
        "AND m.screening_status!='SPAM' AND datetime(m.received_at)>=datetime(?) "
        "AND (m.needs='junk' OR EXISTS (SELECT 1 FROM message_tags t WHERE t.message_id=m.id "
        "AND t.tag='newsletter' AND t.removed=0 AND t.confidence>=0.6)) "
    )
    params: list[Any] = [floor]
    if account:
        sql += "AND a.name=? "
        params.append(account)
    groups: dict[str, list[Any]] = {}
    for r in store.conn.execute(sql + "ORDER BY datetime(m.received_at) DESC", params):
        groups.setdefault(str(r["addr"]), []).append(r)
    asked = {str(r["key"])[len(_META):]: str(r["value"]) for r in store.conn.execute(
        "SELECT key, value FROM triage_meta WHERE key LIKE 'unsub:%'")}
    out = []
    for addr, rows in groups.items():
        if len(rows) < MIN_MAILS and addr not in asked:
            continue
        at = asked.get(addr, "")
        out.append(Sender(
            addr=addr, name=str(rows[0]["from_name"] or addr), count=len(rows),
            waiting=sum(1 for r in rows if r["triage_state"] in ("new", "later")
                        and not r["archived"] and not r["trashed"]),
            last_at=str(rows[0]["received_at"] or ""),
            unsubscribe=next((str(r["unsubscribe"]) for r in rows if r["unsubscribe"]), ""),
            asked_at=at, since=_since(rows, at)))
    return sorted(out, key=lambda s: (-s.count, s.addr))


def _since(rows: list[Any], asked_at: str) -> int:
    """Mail that still came two days or more after asking (senders are given a little time)."""
    try:
        cut = datetime.fromisoformat(asked_at) + timedelta(days=2)
    except ValueError:
        return 0
    n = 0
    for r in rows:
        try:
            got = datetime.fromisoformat(str(r["received_at"]))
        except ValueError:
            continue
        n += (got if got.tzinfo else got.replace(tzinfo=timezone.utc)) > cut
    return n


def note_asked(store: Any, addr: str) -> None:
    store.set_triage_meta(_META + str(addr).strip().lower(),
                          datetime.now(timezone.utc).isoformat(timespec="seconds"))


def mail_of(store: Any, addr: str, *, account: str | None = None) -> list[int]:
    """The sender's bulk mail still in New or Later (never Saved, never a receipt or a bill)."""
    sql = (
        "SELECT m.id FROM messages m JOIN accounts a ON a.id=m.account_id WHERE lower(m.from_addr)=? "
        "AND m.purged_at IS NULL AND m.found_in_trash=0 AND m.archived=0 AND m.trashed=0 "
        "AND m.triage_state IN ('new','later') AND (m.needs='junk' OR EXISTS (SELECT 1 FROM message_tags t "
        "WHERE t.message_id=m.id AND t.tag='newsletter' AND t.removed=0 AND t.confidence>=0.6)) "
        "AND NOT EXISTS (SELECT 1 FROM message_tags t WHERE t.message_id=m.id AND t.removed=0 "
        "AND t.tag IN ('receipt','payment','invoice','tax','statement') AND t.confidence>=0.6)"
    )
    params: list[Any] = [str(addr).lower()]
    if account:
        sql += " AND a.name=?"
        params.append(account)
    return [int(r["id"]) for r in store.conn.execute(sql + " ORDER BY m.id DESC LIMIT 1000", params)]
