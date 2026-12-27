"""What needs you today: the first screen of the inbox.

Built from what the store already holds, by rule, with no model and no timer:

* ``reply``   a person wrote and expects an answer (New or Later, not answered yet);
* ``pay``     a bill that is overdue, due within :data:`PAY_WINDOW_DAYS` days, or carries no date;
* ``back``    mail you put away until today or earlier ("Later until Friday");
* ``check``   official or legal mail (a city office, a contract) nobody has dealt with;
* ``waiting`` mail you sent from here that asks something and got no answer.

A mail is listed once, in the first section that fits. Mail put away until a later day is in
none of them. Nothing here moves, hides or sends anything: Done, Save, Delete or an answer
takes a mail off the list.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from .needs import asks_something, due_label
from .tags import _FREEMAIL, sender_domain

PAY_WINDOW_DAYS = 14
#: An unanswered mail of yours is worth a look after this many days, and no longer after MAX.
WAIT_MIN_DAYS = 3
WAIT_MAX_DAYS = 45
WAIT_LIMIT = 10
LIST_LIMIT = 300

SECTIONS: dict[str, str] = {
    "back": "Back today",
    "pay": "Pay",
    "reply": "Reply",
    "check": "Check",
}


@dataclass(frozen=True)
class Need:
    """Why one mail is on the list. ``late`` = past its date, ``why`` is shown on the row."""

    message_id: int
    section: str
    why: str
    late: bool = False


@dataclass(frozen=True)
class Waiting:
    """A mail you sent that got no answer."""

    sent_id: int
    to: str
    subject: str
    days: int


@dataclass
class Today:
    needs: list[Need] = field(default_factory=list)
    rest: list[int] = field(default_factory=list)  # other New mail, newest first
    bulk: list[int] = field(default_factory=list)  # New newsletters and ads, newest first
    waiting: list[Waiting] = field(default_factory=list)
    rows: dict[int, Any] = field(default_factory=dict)

    @property
    def why(self) -> dict[int, Need]:
        return {n.message_id: n for n in self.needs}


def _utc(value: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _days(n: int) -> str:
    return "1 day" if n == 1 else f"{n} days"


def days_since(value: Any, today: date) -> int:
    dt = _utc(value)
    return max(0, (today - dt.astimezone().date()).days) if dt else 0


def pay_reason(due_iso: str | None, today: date) -> tuple[str, bool, int] | None:
    """``(why, late, days left)`` for a bill, or None when it is not due yet."""
    try:
        due = date.fromisoformat(str(due_iso))
    except (TypeError, ValueError):
        return "No due date found", False, PAY_WINDOW_DAYS
    left = (due - today).days
    if left < 0:
        return f"Overdue {_days(-left)}", True, left
    if left == 0:
        return "Due today", True, left
    if left > PAY_WINDOW_DAYS:
        return None
    return ("Due tomorrow" if left == 1 else f"Due in {left} days, {due_label(str(due_iso))}"), False, left


def reply_reason(received_at: Any, today: date) -> str:
    n = days_since(received_at, today)
    return "Wrote today" if n == 0 else f"Waiting {_days(n)}"


def collect(store: Any, account: str | None = None, *, now: datetime | None = None) -> Today:
    """Everything the Today view shows, for one mailbox or all of them."""
    today = (now or datetime.now()).astimezone().date()
    stamp = today.isoformat()
    out = Today()
    # Whatever may need the owner is found by what it is, never by how recent it is: a bill or a
    # reminder under three hundred newer mails still counts. Only the plain rest of New is capped.
    wanted = [int(r["id"]) for r in store.conn.execute(
        "SELECT m.id FROM messages m WHERE m.triage_state IN ('new','later') AND m.archived=0 AND m.trashed=0 "
        "AND m.purged_at IS NULL AND (m.remind_on IS NOT NULL OR m.needs IN ('pay','reply') OR EXISTS ("
        "SELECT 1 FROM message_tags t WHERE t.message_id=m.id AND t.tag='compliance' AND t.removed=0))")]
    rows = list(store.list_received(limit=LIST_LIMIT, account_name=account or None, triage_state="new"))
    have = {int(r["id"]) for r in rows}
    rows += [r for r in store.list_received(limit=len(wanted) + 1, account_name=account or None, id_in=wanted)
             if int(r["id"]) not in have]
    ids = [int(r["id"]) for r in rows]
    tags = store.tags_for(ids)
    facts = store.facts_for(ids)
    ranked: list[tuple[tuple[Any, ...], Need]] = []
    order = list(SECTIONS)
    for row in rows:
        mid = int(row["id"])
        out.rows[mid] = row
        is_new = row["triage_state"] == "new"
        need = _need_of(row, tags.get(mid, []), facts.get(mid) or {}, today, stamp)
        if need is not None:
            left = 0
            if need.section == "pay":
                got = pay_reason((facts.get(mid) or {}).get("due_date"), today)
                left = got[2] if got else 0
            # bills by date; people and the rest by who has waited longest
            ranked.append(((order.index(need.section), left, str(row["received_at"] or "")), need))
        elif is_new and str(row["remind_on"] or "") <= stamp:
            quiet = str(row["needs"] or "") == "junk" and not int(row["quarantined"] or 0)
            (out.bulk if quiet else out.rest).append(mid)
    out.needs = [n for _key, n in sorted(ranked, key=lambda x: x[0])]
    out.waiting = unanswered(store, account, today=today)
    return out


def _need_of(row: Any, tags: list[dict[str, Any]], facts: dict[str, Any], today: date,
             stamp: str) -> Need | None:
    mid = int(row["id"])
    back = str(row["remind_on"] or "")
    if back > stamp:
        return None  # put away until a later day
    if back:
        n = (today - date.fromisoformat(back)).days
        return Need(mid, "back", "You asked for it today" if n <= 0 else f"Back since {due_label(back)}")
    label = str(row["needs"] or "")
    if label == "pay":
        got = pay_reason(facts.get("due_date"), today)
        return Need(mid, "pay", got[0], got[1]) if got else None
    if label == "reply":
        if str(row["draft_state"] or "") in {"SENT", "APPROVED"} or row["answered_at"]:
            return None
        return Need(mid, "reply", reply_reason(row["received_at"], today))
    if label == "fyi" and not row["unsubscribe"] and any(
            t["tag"] == "compliance" and (float(t["confidence"]) >= 0.8 or t["source"] == "user")
            for t in tags):
        n = days_since(row["received_at"], today)
        return Need(mid, "check", "Official mail, " + ("came today" if n == 0 else f"{_days(n)} old"))
    return None


# --------------------------------------------------------------------------- #
# Mail you sent that nobody answered
# --------------------------------------------------------------------------- #
def _addresses(raw: Any) -> list[str]:
    from email.utils import getaddresses

    return [a.strip().lower() for _n, a in getaddresses([str(raw or "")]) if "@" in a]


#: What Compose puts above the text of a mail that is passed on.
FORWARD_MARK = "---------- Forwarded message ----------"


def unanswered(store: Any, account: str | None = None, *, today: date | None = None) -> list[Waiting]:
    """Mail sent from MailForge that asks something and had no answer since.

    "Answered" is generous: any later mail from the person, or from their company's domain,
    ends the wait. Mail written in another program is not known here."""
    today = today or datetime.now().astimezone().date()
    floor = (datetime.now(timezone.utc) - timedelta(days=WAIT_MAX_DAYS + 1)).isoformat()
    username = ""
    if account:
        got = store.conn.execute("SELECT username FROM accounts WHERE name=?", (account,)).fetchone()
        username = str(got["username"] or "") if got else ""
    out: list[Waiting] = []
    seen: set[str] = set()
    for r in store.conn.execute(
        "SELECT id, from_addr, to_addrs, cc_addrs, bcc_addrs, subject, body, completed_at, created_at "
        "FROM sent_messages "
        "WHERE outcome='SENT' AND followup_off=0 AND created_at>=? ORDER BY created_at DESC", (floor,)
    ).fetchall():
        if username and username.lower() not in str(r["from_addr"] or "").lower():
            continue
        to = _addresses(r["to_addrs"])
        if not to or to[0] in seen:
            continue
        seen.add(to[0])  # the newest mail to a person decides
        sent_at = str(r["completed_at"] or r["created_at"])
        days = days_since(sent_at, today)
        if not WAIT_MIN_DAYS <= days <= WAIT_MAX_DAYS:
            continue
        # A question in a mail passed on is not one of yours: only what stands above it counts.
        own, forward, _rest = str(r["body"] or "").partition(FORWARD_MARK)
        if not asks_something("" if forward else str(r["subject"] or ""), own):
            continue
        # An answer from anybody it went to ends the wait.
        if _answered(store, to + _addresses(r["cc_addrs"]) + _addresses(r["bcc_addrs"]), sent_at):
            continue
        out.append(Waiting(int(r["id"]), str(r["to_addrs"] or ""), str(r["subject"] or ""), days))
        if len(out) >= WAIT_LIMIT:
            break
    return out


def _answered(store: Any, to: list[str], sent_at: str) -> bool:
    for addr in to:
        dom = sender_domain(addr)
        same = [addr]
        sql = "lower(from_addr)=?"
        if dom and dom not in _FREEMAIL:
            sql, same = "(lower(from_addr)=? OR lower(from_addr) LIKE ? ESCAPE '\\')", [
                addr, "%@" + dom.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")]
        if store.conn.execute(
            f"SELECT 1 FROM messages WHERE {sql} AND datetime(received_at)>datetime(?) LIMIT 1",
            (*same, sent_at)).fetchone():
            return True
    return False


# --------------------------------------------------------------------------- #
# Later, until a day
# --------------------------------------------------------------------------- #
def remind_choices(today: date | None = None) -> list[tuple[str, date]]:
    """The dates offered with one tap: tomorrow, the weekend, next Monday, in a month."""
    d = today or datetime.now().astimezone().date()
    sat = d + timedelta(days=(5 - d.weekday()) % 7)
    mon = d + timedelta(days=7 - d.weekday())
    out = [("Tomorrow", d + timedelta(days=1))]
    if sat > d + timedelta(days=1):
        out.append(("This weekend", sat))
    if mon > d + timedelta(days=1):
        out.append(("Next week", mon))
    out.append(("In a month", d + timedelta(days=30)))
    return out
