"""Mail private to the owner: agents and models never see who wrote it.

Some mail carries a third person's address that the owner needs and nobody else may have: the
notification of a website contact form, for example, which names the visitor in its text and in
Reply-To. A ``[[private_rules]]`` entry in config.toml names such mail by stable properties (the
sender, the subject's shape, a header, the mailbox). What follows from a match:

* the message is stored with ``owner_private=1`` in the same INSERT, so there is no moment in
  which an agent could read it unmarked;
* every email address found in it (sender, recipients, Reply-To, subject, text, HTML) joins the
  list of private people. Mail from or to one of them, or naming one, is private as well, so the
  conversation that follows stays private too;
* an agent sees that a message exists, which rule matched, when it came and what the inbox says
  it needs; never the sender, recipients, subject, text, attachments or header facts. Searches
  by an agent never match it. Drafts and sent mail to a private person are refused or left out;
* no model is asked about it, local or hosted, automatically or on request.

Two nets stand behind those rules, for text nobody thought of (an old note, a quoted line in
another mail): :func:`mask` runs on every answer of the agent API, and :func:`check_outgoing` on
every request to a model. Both look for the private addresses in any common spelling
(:func:`spellings`) and withhold the text that holds one.

The owner's own screens are not touched by any of this.
"""

from __future__ import annotations

import base64
import binascii
import html
import logging
import re
import threading
import unicodedata
from typing import Any, Iterable
from urllib.parse import unquote

import httpx

from .triage.tags import _FREEMAIL, sender_domain

log = logging.getLogger(__name__)

WITHHELD = "[private to the owner]"
#: What an agent may do with a private message: see that it exists and sort it.
AGENT_OPS = frozenset({"get", "mark-read", "state", "archive", "trash", "flag", "notspam", "tag", "file",
                       "move", "note-add"})
REFUSAL = "this message is private to the owner; agents see only that it exists"

_ADDR = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~\-\u0080-￿]+@[a-z0-9\u0080-￿](?:[a-z0-9\-\u0080-￿]*\.)+"
                   r"[a-z0-9\-\u0080-￿]{2,}")
_ZERO = dict.fromkeys(map(ord, "​‌‍⁠﻿­‎‏"), None)
_AT = re.compile(r"\s*(?:[\[({<]\s*(?:at|@)\s*[\])}>]|\s(?:at|@)\s)\s*", re.I)
_DOT = re.compile(r"\s*(?:[\[({<]\s*(?:dot|\.)\s*[\])}>]|\sdot\s)\s*", re.I)
_ESC = re.compile(r"\\u([0-9a-fA-F]{4})|\\x([0-9a-fA-F]{2})")
_QP = re.compile(r"=([0-9A-F]{2})")
_B64 = re.compile(r"[A-Za-z0-9+/_\-]{12,}={0,2}")
_HEX = re.compile(r"(?:[0-9a-fA-F]{2}){8,}")


class OutgoingBlocked(httpx.HTTPError):
    """A request to a model held a private address and was not made. An ``HTTPError`` so every
    caller treats it as a model that did not answer."""

    def __init__(self) -> None:
        super().__init__("not sent: the text names a person who is private to the owner")


# --------------------------------------------------------------------------- reading an address
def _decode(text: str) -> str:
    """Undo the escapes text commonly travels in, a few times over."""
    out = str(text or "")
    for _ in range(4):
        before = out
        out = _ESC.sub(lambda m: chr(int(m.group(1) or m.group(2), 16)), out)
        out = html.unescape(unquote(out))
        out = unicodedata.normalize("NFKC", out).translate(_ZERO)
        if out == before:
            break
    return out.lower()


def spellings(text: str) -> list[str]:
    """``text`` as a reader, a browser or a decoder would see it: escapes undone, "name at host
    dot com" joined, white space removed, and base64 or hex runs decoded."""
    raw = str(text or "")
    plain = _decode(raw)
    out = [plain, _decode(_QP.sub(lambda m: chr(int(m.group(1), 16)), raw.replace("=\r\n", "").replace("=\n", "")))]
    joined = _DOT.sub(".", _AT.sub("@", f" {plain} "))
    out.append(joined)
    out.append(re.sub(r"[\s\"'<>*_`|]+", "", joined))
    for m in _B64.finditer(raw):
        run = m.group(0).replace("-", "+").replace("_", "/").rstrip("=")
        for shift in range(4):  # a run may start inside a longer one
            part = run[shift:]
            try:
                got = base64.b64decode(part + "=" * (-len(part) % 4), validate=False)
            except (binascii.Error, ValueError):
                continue
            if b"@" in got or b"%40" in got:
                out.append(_decode(got.decode("utf-8", "replace")))
    for m in _HEX.finditer(raw):
        got = bytes.fromhex(m.group(0))
        if b"@" in got:
            out.append(_decode(got.decode("utf-8", "replace")))
    return out


def addresses_in(*texts: Any) -> set[str]:
    """Every email address in the texts, in any spelling except encoded runs."""
    found: set[str] = set()
    for text in texts:
        if isinstance(text, bytes):
            text = text.decode("utf-8", "replace")
        if not text:
            continue
        plain = _decode(str(text))
        for form in (plain, _DOT.sub(".", _AT.sub("@", f" {plain} "))):
            for m in _ADDR.finditer(form):
                found.add(m.group(0).strip(".'").removeprefix("mailto:"))
    return found


def holds(text: str, people: Iterable[str]) -> bool:
    """True when ``text`` names one of ``people`` in any spelling."""
    people = [p for p in people if p]
    if not people or not text:
        return False
    forms = spellings(text)
    return any(p in form for form in forms for p in people)


# --------------------------------------------------------------------------- the list of people
_lock = threading.Lock()
_known: dict[str, frozenset[str]] = {}  # database path -> private addresses, for the model net


def people(store: Any) -> frozenset[str]:
    """The private addresses in this store (always read fresh; also refreshes the model net)."""
    got = frozenset(str(r["addr"]) for r in store.conn.execute("SELECT addr FROM private_people"))
    with _lock:
        _known[str(getattr(store, "db_path", ""))] = got
    return got


def _own_addresses(settings: Any, rules: Iterable[Any]) -> tuple[set[str], set[str]]:
    """Never private: the owner's mailboxes, everything else at their domains (aliases, the
    site's own addresses; not for free-mail domains) and the sender a rule names (the form).
    Marking an address of the owner's private would hide all of his mail from his agents."""
    own = {str(a.username or "").lower() for a in getattr(settings, "imap_accounts", None) or []}
    smtp = getattr(settings, "smtp", None)
    if smtp is not None:
        own.add(str(smtp.username or "").lower())
    own |= {str(r.from_addr).lower() for r in rules if "@" in str(r.from_addr) and "*" not in str(r.from_addr)}
    own |= {str(x).lower() for r in rules for x in (r.own_addresses or ())}
    own.discard("")
    return own, {sender_domain(a) for a in own} - _FREEMAIL - {""}


def remember(store: Any, addresses: Iterable[str], why: str) -> None:
    for addr in addresses:
        store.conn.execute("INSERT OR IGNORE INTO private_people(addr,why) VALUES(?,?)",
                           (str(addr).lower(), str(why)[:80]))
    store.conn.commit()
    people(store)


# --------------------------------------------------------------------------- the rules
def _like(pattern: str, value: str) -> bool:
    """Only ``*`` is special: a "[" in a subject is just a bracket."""
    parts = [re.escape(p) for p in re.sub(r"\s+", " ", str(pattern).lower().strip()).split("*")]
    return re.fullmatch(".*".join(parts), " ".join(str(value or "").lower().split()), re.S) is not None


def rule_matches(rule: Any, *, mailbox: str, from_addr: str, subject: str,
                 headers: dict[str, Any] | None) -> bool:
    """All conditions a rule names must hold. ``headers`` None (mail already stored: its headers
    are gone) leaves the header condition out rather than letting the mail through."""
    if not rule.enabled or (rule.mailbox and rule.mailbox.lower() != str(mailbox or "").lower()):
        return False
    if rule.from_addr and not _like(rule.from_addr, from_addr):
        return False
    if rule.subject and not _like(rule.subject, subject):
        return False
    if rule.header:
        if headers is None:
            return bool(rule.from_addr or rule.subject)
        name, _sep, want = rule.header.partition(":")
        values = headers.get(name.strip().lower()) or ()
        values = (values,) if isinstance(values, str) else values
        if not any(_like(want.strip() or "*", v) for v in values):
            return False
    return True


def decide(store: Any, settings: Any, *, mailbox: str, from_addr: str, to_addrs: str, subject: str,
           texts: Iterable[Any], headers: dict[str, Any] | None = None) -> str:
    """The reason a mail is private ("" = it is not), remembering the people it names. Called
    BEFORE the mail is stored."""
    rules = [r for r in getattr(settings, "private_rules", None) or [] if r.enabled]
    rule = next((r for r in rules if rule_matches(r, mailbox=mailbox, from_addr=from_addr, subject=subject,
                                                  headers=headers)), None)
    texts = list(texts)
    if rule is not None:
        # Not the To line: that is the owner, often under an alias. A visitor never stands there.
        named = addresses_in(from_addr, subject, *texts)
        if headers:
            for key in ("reply-to", "from", "sender", "return-path", "cc", "x-original-sender"):
                got = headers.get(key) or ()
                named |= addresses_in(*((got,) if isinstance(got, str) else got))
        own, domains = _own_addresses(settings, rules)
        remember(store, {a for a in named if a not in own and sender_domain(a) not in domains}, rule.name)
        return rule.name
    known = people(store)
    if known:
        # Read as text, not parsed: a malformed address list must not hide a person.
        if any(holds(t if isinstance(t, str) else (t or b"").decode("utf-8", "replace"), known)
               for t in (from_addr, to_addrs, subject, *texts)):
            return "conversation"
    return ""


def mark(store: Any, message_id: int, why: str) -> None:
    """Make a stored mail private and drop what models made of it."""
    mid = int(message_id)
    c = store.conn
    c.execute("UPDATE messages SET owner_private=1, private_rule=?, summary=NULL WHERE id=?", (str(why)[:80], mid))
    c.execute("DELETE FROM message_translations WHERE message_id=?", (mid,))
    c.execute("DELETE FROM tag_queue WHERE message_id=?", (mid,))
    c.execute("UPDATE classifications SET rationale='' WHERE message_id=?", (mid,))
    c.execute("DELETE FROM chunks WHERE source_kind='thread_history' AND source_id=?", (str(mid),))
    c.commit()


def apply_rules(store: Any, settings: Any) -> int:
    """Run the rules over stored mail: at every start and after a rule is added. Two rounds, as
    the people of a matching mail make their other mail private. Returns how many were marked."""
    people(store)
    if not (getattr(settings, "private_rules", None) or _known.get(str(getattr(store, "db_path", "")))):
        return 0
    done = 0
    for _round in range(2):
        rows = store.conn.execute(
            "SELECT m.id, m.from_addr, m.to_addrs, m.cc_addrs, m.subject, m.sanitized_text, m.raw_html, "
            "a.name AS mailbox FROM messages m JOIN accounts a ON a.id=m.account_id "
            "WHERE m.owner_private=0 AND m.purged_at IS NULL").fetchall()
        for r in rows:
            why = decide(store, settings, mailbox=r["mailbox"], from_addr=r["from_addr"] or "",
                         to_addrs=f"{r['to_addrs'] or ''},{r['cc_addrs'] or ''}", subject=r["subject"] or "",
                         texts=(r["sanitized_text"], r["raw_html"]))
            if why:
                mark(store, int(r["id"]), why)
                done += 1
    if done:
        log.info("%d stored message(s) are now private to the owner", done)
    return done


# --------------------------------------------------------------------------- questions callers ask
def is_private(row: Any) -> bool:
    """For a message row. A row that lacks the column (a narrower SELECT) is a programming
    error, not a public mail: it raises."""
    return bool(int(row["owner_private"] or 0))


def draft_private(store: Any, draft: Any) -> bool:
    """A draft on a private mail, or to a private person."""
    if draft["message_id"] is not None:
        row = store.conn.execute("SELECT owner_private FROM messages WHERE id=?", (draft["message_id"],)).fetchone()
        if row is not None and is_private(row):
            return True
    known = people(store)
    return bool(known) and any(holds(str(draft[k] or ""), known) for k in ("recipient", "subject", "body"))


def mask(value: Any, known: Iterable[str]) -> Any:
    """The answer with every string that names a private person withheld (keys included)."""
    known = [k for k in known if k]
    if not known:
        return value
    if isinstance(value, str):
        return WITHHELD if holds(value, known) else value
    if isinstance(value, dict):
        return {mask(k, known): mask(v, known) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [mask(v, known) for v in value]
    return value


def check_outgoing(body: Any) -> None:
    """Raise :class:`OutgoingBlocked` when a model request names a private person."""
    with _lock:
        known = frozenset().union(*_known.values()) if _known else frozenset()
    if not known:
        return

    def walk(v: Any) -> bool:
        if isinstance(v, str):
            return holds(v, known)
        if isinstance(v, dict):
            return any(walk(x) for x in v.values())
        return isinstance(v, (list, tuple)) and any(walk(x) for x in v)

    if walk(body):
        log.warning("A model request was not sent: its text names a person who is private to the owner")
        raise OutgoingBlocked()


def redacted_row(row: Any) -> dict[str, Any]:
    """What an agent gets for a private message, in place of the usual fields."""
    label = str(row["private_rule"] or "")
    return {"private": True, "private_rule": label if label != "conversation" else "conversation"}
