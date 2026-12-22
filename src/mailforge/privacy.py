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
(:func:`addresses_in`) and withhold the text that holds one.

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

_ZERO = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad\u200e\u200f"), None)
#: Every pattern here is linear: runs on text a stranger wrote, of any length. White space is
#: collapsed to single blanks before the "at"/"dot" patterns see it.
_SPACE = re.compile(r"\s+")
_AT = re.compile(r" ?[\[({<] ?(?:at|@) ?[\])}>] ?| (?:at|@) | @|@ ")
_DOT = re.compile(r" ?[\[({<] ?(?:dot|\.) ?[\])}>] ?| dot ")
_ESC = re.compile(r"\\u([0-9a-fA-F]{4})|\\x([0-9a-fA-F]{2})")
_BREAK = re.compile(r"\\[nrt]")
_QP = re.compile(r"=([0-9A-Fa-f]{2})")
_TAG = re.compile(r"<[^<>@]{0,300}>")
_FOLD = re.compile(r"\r?\n[ \t]?")
_SPREAD = re.compile(r"(?:(?<=\s)|^)(?:\S ){6,}\S(?=\s|$)")
_B64 = re.compile(r"[A-Za-z0-9+/_\-]{16,}(?:\r?\n[A-Za-z0-9+/_\-]{4,})*")
_HEX = re.compile(r"[0-9a-fA-F]{16,}")
_LOCAL = frozenset("abcdefghijklmnopqrstuvwxyz0123456789.!#$%&'*+/=?^_`{|}~-")
_GLUE = re.compile(r"[=/?&*{|`'#!]")
#: A string longer than this that is one encoded block (an attachment) is searched as bytes.
_BIG = 200_000


class OutgoingBlocked(httpx.HTTPError):
    """A request to a model held a private address and was not made. An ``HTTPError`` so every
    caller treats it as a model that did not answer."""

    def __init__(self) -> None:
        super().__init__("not sent: the text names a person who is private to the owner")


# --------------------------------------------------------------------------- reading an address
def canonical(local: str, domain: str) -> str:
    """One spelling per mailbox: lower case, no "+tag", the domain in its ASCII (IDNA) form."""
    labels = []
    for label in domain.lower().strip(".").split("."):
        if not label.isascii():
            try:
                label = label.encode("idna").decode("ascii")
            except UnicodeError:
                pass
        labels.append(label)
    return f"{local.lower().split('+', 1)[0]}@{'.'.join(labels)}"


def _decode(text: str) -> str:
    """Undo the escapes text commonly travels in, a few times over."""
    out = text
    for _ in range(4):
        before = out
        if "\\" in out:
            out = _BREAK.sub(" ", _ESC.sub(lambda m: chr(int(m.group(1) or m.group(2), 16)), out))
        if "&" in out:
            out = html.unescape(out)
        if "%" in out:
            out = unquote(out)
        if not out.isascii():
            out = unicodedata.normalize("NFKC", out).translate(_ZERO)
        if out == before:
            break
    return out.lower()


def _around(text: str, found: set[str]) -> None:
    """Add every address in ``text``, read outward from each "@". Text glued to it ("email=",
    "*x@y*", "x@y.example.Thanks") yields the address with and without the glue."""
    at = text.find("@")
    while at >= 0:
        lo = at
        if lo and text[lo - 1] == '"':  # "name"@host
            lo -= 1
        end = lo
        while lo > 0 and end - lo < 64 and (text[lo - 1] in _LOCAL or text[lo - 1] > "\x7f"):
            lo -= 1
        hi = at + 1
        while hi < len(text) and hi - at < 254 and (text[hi].isalnum() or text[hi] in ".-"):
            hi += 1
        local, domain = text[lo:end], text[at + 1:hi].strip(".-")
        if local and "." in domain:
            locals_ = {local, _GLUE.split(local)[-1]}
            locals_ |= {x.strip("_*-.'~") for x in tuple(locals_)}
            parts = [p.strip("-") for p in domain.split(".") if p.strip("-")]
            for name in locals_:
                if name:
                    for n in range(2, len(parts) + 1):
                        found.add(canonical(name, ".".join(parts[:n])))
        at = text.find("@", at + 1)


def addresses_in(*texts: Any, _depth: int = 0) -> set[str]:
    """Every email address in the texts, in any common spelling: escaped, "name at host dot
    com", spread out, broken over lines or by markup, quoted-printable, base64 or hex."""
    found: set[str] = set()
    for text in texts:
        if isinstance(text, bytes):
            if b"\x00" in text[:200]:
                for wide in ("utf-16-le", "utf-16-be"):
                    found |= addresses_in(text.decode(wide, "ignore"), _depth=_depth)
            text = text.decode("utf-8", "replace")
        raw = str(text or "")
        if not raw:
            continue
        forms = [raw]
        if "\n" in raw:
            forms.append(_FOLD.sub("", raw))
        if "<" in raw:
            forms.append(_TAG.sub("", raw))
        if "=" in raw:
            forms.append(_QP.sub(lambda m: chr(int(m.group(1), 16)), re.sub(r"=\r?\n", "", raw)))
        for form in forms:
            plain = _decode(form)
            _around(plain, found)
            flat = " " + _SPACE.sub(" ", plain) + " "
            joined = _DOT.sub(".", _AT.sub("@", flat))
            if "@" in joined:
                _around(joined, found)
            for m in _SPREAD.finditer(flat):
                _around(_DOT.sub(".", _AT.sub("@", m.group(0))).replace(" ", ""), found)
        if _depth >= 2:
            continue
        for m in _B64.finditer(raw):
            run = re.sub(r"\s", "", m.group(0)).replace("-", "+").replace("_", "/")
            for shift in range(4):  # the encoded part may start inside a longer run
                part = run[shift:]
                part = part[: len(part) // 4 * 4] if len(part) % 4 == 1 else part + "=" * (-len(part) % 4)
                try:
                    got = base64.b64decode(part)
                except (binascii.Error, ValueError):
                    continue
                if _mentions(got):
                    found |= addresses_in(got, _depth=_depth + 1)
        for m in _HEX.finditer(raw):
            run = m.group(0)
            for shift in (0, 1):
                got = bytes.fromhex(run[shift: shift + (len(run) - shift) // 2 * 2])
                if _mentions(got):
                    found |= addresses_in(got, _depth=_depth + 1)
    return found


def _mentions(data: bytes) -> bool:
    """Whether decoded bytes could name an address at all (most binary data does not). Text only:
    a block with many control bytes is not a message."""
    low = data.lower()
    if not any(x in low for x in (b"@", b"%40", b"=40", b"&#", b"\\u0040", b" at ", b"[at]", b"(at)")):
        return b"\x00@" in low or b"@\x00" in low
    sample = data[:400].replace(b"\x00", b"")
    odd = sum(1 for b in sample if b < 9 or 13 < b < 32)
    return odd * 10 <= len(sample)


def _in_bytes(data: bytes, people: Iterable[str]) -> bool:
    """A whole file (an attachment): the plain, UTF-16 and URL spellings, fast at any size."""
    low = data.lower()
    for p in people:
        for form in (p, p.replace("@", "%40"), p.replace("@", "&#64;")):
            if form.encode() in low or form.encode("utf-16-le") in low:
                return True
    return False


def holds(text: str, people: Iterable[str]) -> bool:
    """True when ``text`` names one of ``people`` in any spelling. Whole addresses only:
    "johnsmith@" does not name "smith@"."""
    people = {canonical(*p.rsplit("@", 1)) for p in people if p and "@" in p}
    text = str(text or "")
    if not people or not text:
        return False
    if len(text) > _BIG and not re.search(r"\s", text[:2000]):
        try:
            return _in_bytes(base64.b64decode(text, validate=True), people)
        except (binascii.Error, ValueError):
            pass
    return bool(addresses_in(text) & people)


class AsWritten(str):
    """Text the asking agent wrote itself, or its own question. It goes back unchanged: to
    withhold it only when it names a private person would confirm a guess."""


# --------------------------------------------------------------------------- the list of people
_lock = threading.Lock()
_known: dict[str, frozenset[str]] = {}  # database path -> private addresses, for the model net


_rules_seen: dict[int, tuple[Any, float]] = {}


def current_rules(settings: Any) -> list[Any]:
    """The rules in force. A rule added from a terminal while the service runs is read from
    config.toml as soon as the file changes, so it holds for the next mail."""
    from .config import PrivateRule, config_file

    if settings is None:
        return []
    try:
        path = config_file()
        stamp = path.stat().st_mtime_ns if path.is_file() else 0
    except OSError:
        return list(getattr(settings, "private_rules", None) or [])
    seen = _rules_seen.get(id(settings))
    if seen is None or seen[0] is not settings:
        _rules_seen[id(settings)] = (settings, stamp)
    elif stamp != seen[1]:
        import tomllib

        try:
            raw = tomllib.loads(path.read_text(encoding="utf-8")).get("private_rules") or []
            settings.private_rules = [PrivateRule.model_validate(r) for r in raw]
            _rules_seen[id(settings)] = (settings, stamp)
        except (OSError, ValueError) as e:  # keep what is in force; try again at the next mail
            log.warning("config.toml changed but its private rules could not be read: %s", type(e).__name__)
    return list(getattr(settings, "private_rules", None) or [])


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
    own = {canonical(*a.rsplit("@", 1)) for a in own if "@" in a}
    return own, {sender_domain(a) for a in own} - _FREEMAIL - {""}


def remember(store: Any, addresses: Iterable[str], why: str) -> None:
    """Add people, and in the same step make their mail that is already stored private."""
    known = people(store)
    fresh = {canonical(*a.rsplit("@", 1)) for a in addresses if "@" in a} - known
    if not fresh:
        return
    for addr in fresh:
        store.conn.execute("INSERT OR IGNORE INTO private_people(addr,why) VALUES(?,?)", (addr, str(why)[:80]))
    store.conn.commit()
    people(store)
    _sweep(store, fresh)


def _sweep(store: Any, fresh: set[str]) -> None:
    """Mark stored mail from, to or naming ``fresh``. SQL narrows it to mail that holds a word of
    the name or the domain; :func:`holds` decides."""
    cols = ("from_addr", "from_name", "to_addrs", "cc_addrs", "subject", "sanitized_text", "raw_html")
    ids: set[int] = set()
    for addr in fresh:
        local, _at, domain = addr.partition("@")
        for part in (local, domain.rpartition(".")[0]):
            word = max(re.split(r"[^a-z0-9]+", part), key=len)
            if len(word) < 3:
                word = part  # nothing long enough to be selective: the whole part
            like = "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            for r in store.conn.execute(
                f"SELECT id, {', '.join(cols)} FROM messages WHERE owner_private=0 AND purged_at IS NULL AND ("
                + " OR ".join(f"CAST({c} AS TEXT) LIKE ? ESCAPE '\\'" for c in cols) + ")", [like] * len(cols)):
                if int(r["id"]) not in ids and any(holds(_text(r[c]), fresh) for c in cols):
                    ids.add(int(r["id"]))
    for mid in ids:
        mark(store, mid, "conversation")


def _text(value: Any) -> str:
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value or "")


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
           texts: Iterable[Any], headers: dict[str, Any] | None = None, thread_id: str = "") -> str:
    """The reason a mail is private ("" = it is not), remembering the people it names. Called
    BEFORE the mail is stored. ``texts`` = everything else of the mail that anyone could be
    shown: display name, bodies, attachment names."""
    rules = [r for r in current_rules(settings) if r.enabled]
    rule = next((r for r in rules if rule_matches(r, mailbox=mailbox, from_addr=from_addr, subject=subject,
                                                  headers=headers)), None)
    texts = [_text(t) for t in texts]
    party: list[str] = []
    for key in ("reply-to", "from", "sender", "return-path", "cc", "x-original-sender"):
        got = (headers or {}).get(key) or ()
        party += [got] if isinstance(got, str) else [str(x) for x in got]
    own, domains = _own_addresses(settings, rules)

    def others(found: set[str]) -> set[str]:
        return {a for a in found if a not in own and sender_domain(a) not in domains}

    if rule is not None:
        # Not the To line: that is the owner, often under an alias. A visitor never stands there.
        named = others(addresses_in(from_addr, subject, *texts, *party))
        if not named:
            log.warning("A mail matched the private rule %r but no address was found in it; it is kept private, "
                        "but later mail from the same person cannot be recognised", rule.name)
        remember(store, named, rule.name)
        return rule.name
    known = people(store)
    # Read as text, not parsed: a malformed address list must not hide a person.
    if known and any(holds(t, known) for t in (from_addr, to_addrs, subject, *texts, *party)):
        return "conversation"
    if thread_id and not str(thread_id).startswith("subj:") and store.conn.execute(
            "SELECT 1 FROM messages WHERE thread_id=? AND owner_private=1 LIMIT 1", (thread_id,)).fetchone():
        remember(store, others(addresses_in(from_addr, *party)), "conversation")  # a second address of theirs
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


def apply_rules(store: Any, settings: Any, *, added: Any = None) -> int:
    """Run the rules over stored mail: at every start, and for ``added``, a rule that is new.
    Headers of stored mail are gone, so a rule with a header condition is applied to it only
    once, when it is added (on its other conditions). Returns how many mails became private."""
    people(store)

    def count() -> int:
        return int(store.conn.execute("SELECT COUNT(*) FROM messages WHERE owner_private=1").fetchone()[0])

    before = count()
    rules = [r for r in current_rules(settings) if r.enabled and (r is added or not r.header)]
    for r in store.conn.execute(
        "SELECT m.id, m.from_addr, m.from_name, m.to_addrs, m.cc_addrs, m.subject, m.sanitized_text, m.raw_html, "
        "m.private_rule, a.name AS mailbox FROM messages m JOIN accounts a ON a.id=m.account_id "
        "WHERE (m.owner_private=0 OR m.private_rule='check failed') AND m.purged_at IS NULL").fetchall():
        rule = next((x for x in rules if rule_matches(x, mailbox=r["mailbox"], from_addr=r["from_addr"] or "",
                                                      subject=r["subject"] or "", headers=None)), None)
        if rule is not None:
            own, domains = _own_addresses(settings, rules)
            names = [str(a["filename"] or "") for a in store.conn.execute(
                "SELECT filename FROM attachments WHERE message_id=?", (int(r["id"]),))]
            found = addresses_in(r["from_addr"], r["from_name"], r["subject"], _text(r["sanitized_text"]),
                                 _text(r["raw_html"]), *names)
            mark(store, int(r["id"]), rule.name)
            remember(store, {a for a in found if a not in own and sender_domain(a) not in domains}, rule.name)
        # "check failed" without a matching rule stays private: only the owner can judge it.
    known = people(store)
    if known:  # and whatever names one of them in a spelling SQL cannot search for
        for r in store.conn.execute(
            "SELECT id, from_addr, from_name, to_addrs, cc_addrs, subject, sanitized_text, raw_html FROM messages "
            "WHERE owner_private=0 AND purged_at IS NULL").fetchall():
            if any(holds(_text(v), known) for v in tuple(r)[1:]):
                mark(store, int(r["id"]), "conversation")
    done = count() - before
    if done:
        log.info("%d stored message(s) are now private to the owner", done)
    return done


# --------------------------------------------------------------------------- questions callers ask
def is_private(row: Any) -> bool:
    """For a message row. A row that lacks the column (a narrower SELECT) is a programming
    error, not a public mail: it raises."""
    return bool(int(row["owner_private"] or 0))


def draft_private(store: Any, draft: Any, *, actor: str = "") -> bool:
    """A draft on a private mail, or to a private person. A new mail the asking agent
    (``actor``) wrote itself and nobody touched since is its own text, whoever it is to: a
    refusal for some recipients only would confirm a guess."""
    if draft["message_id"] is not None:
        row = store.conn.execute("SELECT owner_private FROM messages WHERE id=?", (draft["message_id"],)).fetchone()
        if row is not None and is_private(row):
            return True
    elif own_words(draft, actor):
        return False
    known = people(store)
    return bool(known) and any(holds(str(draft[k] or ""), known) for k in ("recipient", "subject", "body"))


def own_words(draft: Any, actor: str) -> bool:
    return bool(actor) and draft["message_id"] is None and str(draft["author"] or "") == actor \
        and not draft["human_opened_at"] and not int(draft["human_edited"] or 0)


def as_written(value: Any) -> Any:
    """Every string in ``value`` marked :class:`AsWritten`."""
    if isinstance(value, str):
        return AsWritten(value)
    if isinstance(value, dict):
        return {k: as_written(v) for k, v in value.items()}
    return [as_written(v) for v in value] if isinstance(value, (list, tuple)) else value


def mask(value: Any, known: Iterable[str]) -> Any:
    """The answer with every string that names a private person withheld (keys included)."""
    known = [k for k in known if k]
    if not known:
        return value
    if isinstance(value, AsWritten):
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
