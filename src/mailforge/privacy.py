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
from datetime import datetime, timezone
import hashlib
import html
import json
import logging
import re
import threading
import unicodedata
from functools import lru_cache
from typing import Any, Iterable
from urllib.parse import unquote

import httpx

from .triage.tags import _FREEMAIL, _extractor, sender_domain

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
_AT = re.compile(r" ?[\[({<\u3010\u300c] ?(?:at|@) ?[\])}>\u3011\u300d] ?| (?:at|@) | @|@ ")
_DOT = re.compile(r" ?[\[({<\u3010\u300c] ?(?:dot|\.) ?[\])}>\u3011\u300d] ?| dot |(?<=\w) \. ?(?=\w)")
_ESC = re.compile(r"\\u([0-9a-fA-F]{4})|\\x([0-9a-fA-F]{2})")
#: Switches of character set in Japanese mail text (ISO-2022): invisible, right beside an address.
_ISO2022 = re.compile(rb"\x1b(?:\$\(?|[(),\-.])[@-Z]")
#: "x@gmail. com": a blank after the last dot, only right behind an "@".
_LATE = re.compile(r"(@[a-z0-9\-]{1,63}(?:\.[a-z0-9\-]{1,63}){0,3})\. ([a-z]{2,10}\b)")
_BREAK = re.compile(r"\\[nrt]")
_QP = re.compile(r"=([0-9A-Fa-f]{2})")
_TAG = re.compile(r"<[^<>@]{0,300}>")
_FOLD = re.compile(r"\r?\n[ \t]?")
_SPREAD = re.compile(r"(?:(?<=\s)|^)(?:\S ){6,}\S(?=\s|$)")
_B64 = re.compile(r"[A-Za-z0-9+/_\-]{16,}(?:\r?\n[A-Za-z0-9+/_\-]+)*")
_HEX = re.compile(r"[0-9a-fA-F]{16,}")
_LOCAL = frozenset("abcdefghijklmnopqrstuvwxyz0123456789.!#$%&'*+/=?^_`{|}~-")
_GLUE = re.compile(r"[=/?&*{|`'#!]")
#: Without an "@", only text with one of these could still hide one.
_HINT = re.compile(r"[%&=\\\uff20\ufe6b]|\bat\b|[\[({<] ?at|[A-Za-z0-9+/_\-]{16}", re.I)
#: A string longer than this that is one encoded block (an attachment) is searched as bytes.
_BIG = 200_000
#: New addresses are read from at most this much of one encoded block.
_READ = 1_000_000
#: The largest file an agent may be given once somebody is private: all of it is checked first.
_FILE = 4_000_000


class OutgoingBlocked(httpx.HTTPError):
    """A request to a model held a private address and was not made. An ``HTTPError`` so every
    caller treats it as a model that did not answer."""

    def __init__(self) -> None:
        super().__init__("not sent: the text names a person who is private to the owner")


# --------------------------------------------------------------------------- reading an address
#: A real domain has far fewer labels; the rest of a longer run is not read.
_MAX_LABELS = 10


@lru_cache(maxsize=4096)
def _ascii(label: str) -> str:
    if label.isascii():
        return label
    try:
        return label.encode("idna").decode("ascii")
    except UnicodeError:
        return label


def canonical(local: str, domain: str) -> str:
    """One spelling per mailbox: lower case, no "+tag", the domain in its ASCII (IDNA) form."""
    labels = domain.lower().strip(".").split(".", _MAX_LABELS)[:_MAX_LABELS]
    return f"{local.lower().split('+', 1)[0]}@{'.'.join(_ascii(x) for x in labels)}"


@lru_cache(maxsize=4096)
def _readings(domain: str) -> tuple[str, ...]:
    """The domain, and its shorter readings when it does not end like a domain: the sentence
    glued to "x.example.Thanks". "firm.co.jp" ends properly and is never cut to "firm.co"."""
    parts = [p.strip("-") for p in domain.split(".", _MAX_LABELS)[:_MAX_LABELS] if p.strip("-")]
    if len(parts) < 2:
        return ()
    full = ".".join(parts)
    try:
        ends_well = bool(_extractor()(".".join(_ascii(x) for x in parts)).suffix)
    except Exception:  # noqa: BLE001 - an odd string: read it both ways
        ends_well = False
    return (full,) if ends_well else tuple(".".join(parts[:n]) for n in range(len(parts), 1, -1))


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


class _Found(set):
    """Addresses read, plus what holds() and learning need: the decoded texts, and shorter
    readings that end properly too ("x@example.com" in "x@example.com.My name is...")."""

    def __init__(self) -> None:
        super().__init__()
        self.texts: list[str] = []
        self.order: list[str] = []  # as they stand in the text, full readings only
        self.shorter: dict[str, str] = {}  # shorter reading -> the full one it was cut from


@lru_cache(maxsize=4096)
def _cuts(domain: str) -> tuple[str, ...]:
    parts = domain.split(".")
    out = []
    tries = [".".join(parts[:n]) for n in range(len(parts) - 1, 1, -1)]
    if len(parts) >= 2 and not _extractor()(domain).suffix:  # "gmail.comphone", "gmail.com-tokyo"
        last = parts[-1][:24]
        tries += [".".join([*parts[:-1], last[:k]]) for k in range(len(last) - 1, 1, -1)]
    for cut in tries:
        try:
            got = _extractor()(cut)
        except Exception:  # noqa: BLE001
            continue
        if got.domain and got.suffix:
            out.append(cut)
    return tuple(out)


#: What follows an address without a break, and the owner's own addresses (never withheld).
_AFTER = re.compile(r"[a-z0-9.\-]*")
_owner: set[str] = set()


@lru_cache(maxsize=4096)
def _ends_well(domain: str) -> bool:
    try:
        got = _extractor()(".".join(_ascii(x) for x in domain.split(".", _MAX_LABELS)[:_MAX_LABELS]))
    except Exception:  # noqa: BLE001
        return False
    return bool(got.domain and got.suffix)


def _around(text: str, found: _Found) -> None:
    """Add every address in ``text``, read outward from each "@". Text glued to it ("email=",
    "*x@y*", "x@y.example.Thanks") yields the address with and without the glue."""
    found.texts.append(text)
    at = text.find("@")
    while at >= 0:
        if at == 0 or at + 1 >= len(text) or text[at + 1] in "@ \n" or text[at - 1] in "@ \n":
            at = text.find("@", at + 1)
            continue
        end = at - 1 if at and text[at - 1] == '"' else at  # "name"@host
        # Each side is read twice: as far as an address may reach, and only over ASCII. Japanese
        # text, a curly quote or an arrow right beside an address is not part of it.
        starts, ends = set(), set()
        lo = end
        while lo > 0 and end - lo < 64:
            ch = text[lo - 1]
            if ch > "\x7f":
                starts.add(lo)
                if not ch.isalnum():
                    break
            elif ch not in _LOCAL:
                break
            lo -= 1
        starts.add(lo)
        hi = at + 1
        while hi < len(text) and hi - at < 254:
            ch = text[hi]
            if ch > "\x7f":
                ends.add(hi)
                if not ch.isalnum():
                    break
            elif not (ch.isalnum() or ch in ".-"):
                break
            hi += 1
        ends.add(hi)
        # the first and the last reading of each side are enough: all ASCII, or everything
        for a in {max(starts), min(starts)}:
            local = text[a:end]
            names = {local, _GLUE.split(local)[-1]}
            names |= {x.strip("_*-.'~") for x in tuple(names)}
            for b in {min(ends), max(ends)}:
                for domain in _readings(text[at + 1:b].strip(".-")):
                    for n in names:
                        if n:
                            full = canonical(n, domain)
                            if full not in found:
                                found.order.append(full)
                            found.add(full)
                            for cut in _cuts(domain):
                                found.shorter[canonical(n, cut)] = full
        at = text.find("@", at + 1)


def _in_binary(data: bytes, found: _Found) -> None:
    """Addresses standing as plain text in any bytes (a file with a binary head)."""
    if b"@" in data:
        data = _ISO2022.sub(b" ", data).replace(b"\x00", b"")  # Japanese mail text; UTF-16
        text = data.decode("ascii", "replace").lower()
        _around(text[:_READ], found)
        if len(text) > _READ:
            found.texts.append(text)  # known people are still looked for in all of it


def addresses_in(*texts: Any, _depth: int = 0, _found: _Found | None = None) -> _Found:
    """Every email address in the texts, in any common spelling: escaped, "name at host dot
    com", spread out, broken over lines or by markup, quoted-printable, base64 or hex."""
    found = _Found() if _found is None else _found
    for text in texts:
        if isinstance(text, bytes):
            text = _ISO2022.sub(b" ", text)
            if b"\x00" in text:
                _in_binary(text, found)  # UTF-16 anywhere in it
            if b"\x00" in text[:200]:
                for wide in ("utf-16-le", "utf-16-be"):
                    addresses_in(text.decode(wide, "ignore"), _depth=_depth, _found=found)
            text = text.decode("utf-8", "replace")
        raw = str(text or "")
        if not raw:
            continue
        if "@" not in raw and not _HINT.search(raw):
            continue  # nothing in it could be an address in any spelling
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
                late = _LATE.sub(r"\1.\2", joined)
                if late != joined:
                    _around(late, found)
            for m in _SPREAD.finditer(flat):
                _around(_DOT.sub(".", _AT.sub("@", m.group(0))).replace(" ", ""), found)
        if _depth >= 2:
            continue
        for m in _B64.finditer(raw):
            run = re.sub(r"\s", "", m.group(0)).replace("-", "+").replace("_", "/")
            # The encoded part may start inside a longer run; a very long run is a file, read once.
            for shift in range(4 if len(run) < _BIG // 4 else 1):
                part = run[shift:]
                part = part[: len(part) // 4 * 4] if len(part) % 4 == 1 else part + "=" * (-len(part) % 4)
                try:
                    got = base64.b64decode(part)
                except (binascii.Error, ValueError):
                    continue
                if len(got) <= _READ and _mentions(got):  # larger: as it stands only
                    addresses_in(got, _depth=_depth + 1, _found=found)
                _in_binary(got, found)
        for m in _HEX.finditer(raw):
            run = m.group(0)
            for shift in (0, 1):
                got = bytes.fromhex(run[shift: shift + (len(run) - shift) // 2 * 2])
                if _mentions(got):
                    addresses_in(got, _depth=_depth + 1, _found=found)
    return found


def _mentions(data: bytes) -> bool:
    """Whether decoded bytes could name an address at all (most binary data does not). Text only:
    a block with many control bytes is not a message."""
    try:
        data[:_READ].decode("utf-8")
        return True  # text: read it, whatever it says
    except UnicodeDecodeError:
        pass
    low = data.replace(b"\x00", b"").lower()
    if not any(x in low for x in (b"\xef\xbc\xa0", b"\x81\x97", "\u3010at".encode(), b"@", b"%40", b"=40", b"&#", b"\\u0040", b" at ", b"[at]", b"(at)")):
        return False
    sample = data[:400].replace(b"\x00", b"")
    odd = sum(1 for b in sample if b < 9 or 13 < b < 32)
    return odd * 25 <= len(sample)


def holds(text: str, people: Iterable[str], *, wide: bool = False) -> bool:
    """True when ``text`` names one of ``people`` in any spelling. Whole addresses only:
    "johnsmith@" does not name "smith@". ``wide`` (the two nets: what goes to an agent or a
    model) also takes text stuck to the front, "Contact.smith@", at the price of now and then
    withholding a "john.smith@" too."""
    people = {canonical(*p.rsplit("@", 1)) for p in people if p and "@" in p}
    text = str(text or "")
    if not people or not text:
        return False
    found = addresses_in(text)
    return bool(found & people) or _glued(found.texts, people, wide)


def file_holds(data: bytes, people: Iterable[str]) -> bool:
    """Whether a file an agent asks for names one of ``people``, or cannot be vouched for (too
    large to read in full). Text is read in every spelling :func:`holds` knows, as UTF-8 and as
    Japanese; in a binary file only text standing in it as it is can be found."""
    known = {canonical(*p.rsplit("@", 1)) for p in people if p and "@" in p}
    if not known:
        return False
    if len(data) > _FILE:
        return True
    found = _Found()
    _in_binary(data, found)
    if found & known or _glued(found.texts, known, True):
        return True
    texts = []
    if b"\x1b" in data or not data.isascii():
        for name in ("iso2022_jp", "euc_jp", "cp932"):
            try:
                texts.append(data.decode(name))
            except (UnicodeDecodeError, ValueError):
                pass
    if data[:2] in (b"\xff\xfe", b"\xfe\xff") or data.count(b"\x00") * 10 > len(data):
        for name in ("utf-16-le", "utf-16-be"):
            wide = data.decode(name, "replace")
            if wide.count("\ufffd") * 20 < len(wide):
                texts.append(wide)
    if any(holds(t, known, wide=True) for t in texts if len(t) <= _READ or "@" in t or "\uff20" in t):
        return True
    plain = _ISO2022.sub(b" ", data)
    sample = (plain[:4096] + plain[-4096:]).replace(b"\x00", b"")
    if sum(1 for b in sample if b < 9 or 13 < b < 32) * 50 > len(sample):
        return False  # a picture, a PDF, an archive: nothing more to decode
    return holds(plain.replace(b"\x00", b"").decode("utf-8", "replace"), known, wide=True)


def _glued(texts: Iterable[str], people: Iterable[str], wide: bool = False) -> bool:
    """A known address with anything at all stuck to its end ("...@example.com" + "Phone: 1",
    "x@example.com.It is urgent"). Never the owner's own address, whose beginning a stranger may
    have typed into a form. Without ``wide`` (marking mail) a longer reading that ends like a
    domain is somebody else's: "info@shop.example.org" is not "info@shop.example"."""
    by_domain: dict[str, set[str]] = {}
    for p in people:
        name, _at, domain = p.partition("@")
        by_domain.setdefault(domain, set()).add(name)
        if "xn--" in domain:
            try:
                by_domain.setdefault(domain.encode("ascii").decode("idna"), set()).add(name)
            except UnicodeError:
                pass
    for text in texts:
        if "@" not in text:
            continue
        for domain, names in by_domain.items():
            at = text.find("@" + domain)
            while at >= 0:
                end = at - 1 if at and text[at - 1] == '"' else at
                lo = end
                while lo > 0 and end - lo < 64 and text[lo - 1] in _LOCAL:
                    lo -= 1
                local = text[lo:end]
                hi = at + 1 + len(domain)
                rest = _AFTER.match(text, hi).group(0).rstrip(".-")  # type: ignore[union-attr]
                full = domain + rest
                mine = any(canonical(x, d) in _owner for x in (local, _GLUE.split(local)[-1]) if x
                           for d in {full, domain})
                if mine or rest:
                    if mine or (not wide and _ends_well(full)):
                        at = text.find("@" + domain, at + 1)
                        continue
                for x in (local, _GLUE.split(local)[-1]):
                    if x.strip("_*-.'~").split("+", 1)[0] in names or x.split("+", 1)[0] in names:
                        return True
                if wide and any(local.endswith(n) and not local[: len(local) - len(n)][-1:].isalnum() for n in names):
                    return True
                if wide and "+" in local:  # "smith+tag@" with something before it
                    stem = local.rsplit("+", 1)[0]
                    if any(stem.endswith(n) and not stem[: len(stem) - len(n)][-1:].isalnum() for n in names):
                        return True
                at = text.find("@" + domain, at + 1)
    return False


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
    _owner.update(own)
    return own, {sender_domain(a) for a in own} - _FREEMAIL - {""}


#: One mail makes at most this many people private: a form filled with a thousand addresses
#: must not keep the service busy, nor hide a thousand strangers.
_LEARN = 20
_LABEL = re.compile(r"(?im)^.{0,20}?(?:e-?mail(?: address)?|mail|reply-?to|address|\u30e1\u30fc\u30eb\S{0,8})"
                    r"[ \t]{0,3}(?:[:=\uff1a].{0,300})?$")


def _strangers(found: _Found, own: set[str], domains: set[str], first: Iterable[str] = (),
               only: bool = False) -> list[str]:
    """Who to keep, ``first`` before the others. ``only``: the form has a line for the
    visitor's address and it holds one, so others merely named in the message are left alone (a
    visitor could hide anybody's mail by naming them). In doubt everyone is kept: a stranger
    hidden by mistake can be undone, an address given away cannot. Never the owner. A shorter
    reading that also ends like a domain is kept beside the full one."""
    def theirs(a: str) -> bool:
        # nor the beginning of an address of his (his own with the end missing, typed into a form), nor one of
        # his with the next word read as its ending ("me@firm.example. Email ...")
        host = sender_domain(a)
        return host not in domains and not any(host.startswith(d + ".") for d in domains) and not any(
            o.startswith(a) or a.startswith(o) for o in own)

    given = [a for a in dict.fromkeys(first) if a in found and theirs(a)]
    rest = [] if only and given else [a for a in found.order if theirs(a) and a not in given]
    ranked = (given + rest)[:_LEARN]
    chosen = set(ranked)
    return ranked + [short for short, full in found.shorter.items() if full in chosen and theirs(short)]


def _field(texts: Iterable[str]) -> list[str]:
    """The address on the first line of each text that calls itself one ("Your email: ...", or
    the address on the line after it)."""
    out: list[str] = []
    for text in texts:
        plain = _TAG.sub("", text[:_BIG])
        for m in list(_LABEL.finditer(plain))[:20]:
            got = addresses_in(m.group(0)).order
            if not got and ":" not in m.group(0)[-300:].rstrip()[:-1]:
                after = plain[m.end(): m.end() + 300].strip().split("\n", 1)[0]
                got = addresses_in(after).order
            if got:
                out += got
                break
    return out


def remember(store: Any, addresses: Iterable[str], why: str) -> None:
    """Add people, and in the same step make their mail that is already stored private."""
    known = people(store)
    fresh = {canonical(*a.rsplit("@", 1)) for a in addresses if "@" in a} - known
    if not fresh:
        return
    # Search first, write after: the search may take a moment and must not hold the write lock.
    ids = _sweep(store, fresh)
    # One transaction: a busy database undoes both, and the mail that brought them is read again.
    now = datetime.now(timezone.utc).isoformat()
    try:
        for addr in fresh:
            store.conn.execute("INSERT OR IGNORE INTO private_people(addr,why,added_at) VALUES(?,?,?)",
                               (addr, str(why)[:80], now))
        for mid in ids:
            mark(store, mid, "conversation", commit=False)
        store.conn.commit()
    except BaseException:
        store.conn.rollback()
        raise
    people(store)


def _sweep(store: Any, fresh: set[str]) -> set[int]:
    """Stored mail from, to or naming ``fresh``. SQL narrows it to mail that holds a word of the
    name AND one of the domain; each is then read once. Unusual spellings in old mail are left
    to :func:`scan_rest` (and until then to the two nets)."""
    cols = ("from_addr", "from_name", "to_addrs", "cc_addrs", "reply_to_addrs", "subject", "sanitized_text", "raw_html")
    maybe: set[int] = set()
    for addr in fresh:
        local, _at, domain = addr.partition("@")
        where, args = [], []
        for part in (local, domain.rpartition(".")[0]):
            word = max(re.split(r"[^a-z0-9]+", part), key=len)
            if len(word) >= 3 and not word.startswith("xn"):  # too short, or stored in another script
                where.append("(" + " OR ".join(f"CAST({c} AS TEXT) LIKE ?" for c in cols) + ")")
                args += [f"%{word}%"] * len(cols)
        maybe |= {int(r["id"]) for r in store.conn.execute(
            "SELECT id FROM messages WHERE owner_private=0 AND purged_at IS NULL"
            + "".join(f" AND {w}" for w in where), args)}
    ids: set[int] = set()
    for mid in maybe:
        r = store.conn.execute(f"SELECT {', '.join(cols)} FROM messages WHERE id=?", (mid,)).fetchone()
        texts = [_decode(_text(v)) for v in tuple(r)]
        texts += [_DOT.sub(".", _AT.sub("@", f" {_SPACE.sub(' ', t)} ")) for t in texts]
        if _glued(texts, fresh):
            ids.add(mid)
    return ids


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


    if rule is not None:
        # Not the To line: that is the owner, often under an alias. A visitor never stands there.
        # Reply-To is where an answer goes; Return-Path, Sender and Cc are the machinery's.
        reply = [str(x) for key in ("reply-to", "x-original-sender")
                 for x in (lambda v: [v] if isinstance(v, str) else v)((headers or {}).get(key) or ())]
        field = _field(texts)
        named = _strangers(addresses_in(*party, from_addr, subject, *texts), own, domains,
                           [*addresses_in(*reply).order, *field], only=bool(field))
        if not named:
            log.warning("A mail matched the private rule %r but no address was found in it; it is kept private, "
                        "but later mail from the same person cannot be recognised", rule.name)
        remember(store, named, rule.name)
        return rule.name
    known = people(store)
    # Read as text, not parsed: a malformed address list must not hide a person.
    if known and any(holds(t, known) for t in (from_addr, to_addrs, subject, *texts, *party)):
        return "conversation"
    # A conversation that BEGAN with a private mail; one a private person joined later stays public.
    first = None if not thread_id or str(thread_id).startswith("subj:") else store.conn.execute(
        "SELECT owner_private FROM messages WHERE thread_id=? ORDER BY id LIMIT 1", (thread_id,)).fetchone()
    if first is not None and is_private(first):
        # Only this mail: whoever else takes part (a partner the owner forwarded it to) is no
        # private person, and learning him here would hide all of his other mail.
        return "conversation"
    return ""


def settle(store: Any, message_id: int, before: frozenset[str]) -> None:
    """After storing a mail as public: judge it once more when another mailbox's listener
    added a person between the decision and the INSERT."""
    now = people(store)
    if now - before:
        r = store.conn.execute("SELECT from_addr, from_name, to_addrs, cc_addrs, reply_to_addrs, subject, sanitized_text, raw_html "
                               "FROM messages WHERE id=?", (int(message_id),)).fetchone()
        if r is not None and any(holds(_text(v), now) for v in tuple(r)):
            mark(store, message_id, "conversation")


def mark(store: Any, message_id: int, why: str, *, commit: bool = True) -> None:
    """Make a stored mail private and drop what models made of it."""
    mid = int(message_id)
    c = store.conn
    c.execute("UPDATE messages SET owner_private=1, private_rule=?, summary=NULL WHERE id=?", (str(why)[:80], mid))
    c.execute("DELETE FROM message_translations WHERE message_id=?", (mid,))
    c.execute("DELETE FROM tag_queue WHERE message_id=?", (mid,))
    c.execute("UPDATE classifications SET rationale='' WHERE message_id=?", (mid,))
    c.execute("DELETE FROM chunks WHERE source_kind='thread_history' AND source_id=?", (str(mid),))
    if commit:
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
    own, domains = _own_addresses(settings, rules)
    for r in store.conn.execute(
        "SELECT m.id, m.from_addr, m.from_name, m.subject, a.name AS mailbox FROM messages m "
        "JOIN accounts a ON a.id=m.account_id "
        "WHERE (m.owner_private=0 OR m.private_rule='check failed') AND m.purged_at IS NULL").fetchall():
        rule = next((x for x in rules if rule_matches(x, mailbox=r["mailbox"], from_addr=r["from_addr"] or "",
                                                      subject=r["subject"] or "", headers=None)), None)
        if rule is None:
            continue  # "check failed" without a matching rule stays private: only the owner can judge it
        mid = int(r["id"])
        body = store.conn.execute("SELECT sanitized_text, raw_html, reply_to_addrs FROM messages WHERE id=?", (mid,)).fetchone()
        names = [str(a["filename"] or "") for a in store.conn.execute(
            "SELECT filename FROM attachments WHERE message_id=?", (mid,))]
        found = addresses_in(_text(body[2]), r["from_addr"], r["from_name"], r["subject"], _text(body[0]), _text(body[1]),
                             *names)
        field = _field([_text(body[0]), _text(body[1])])
        mark(store, mid, rule.name)
        remember(store, _strangers(found, own, domains, [*addresses_in(_text(body[2])).order, *field],
                                    only=bool(field)), rule.name)
    done = count() - before
    if done:
        log.info("%d stored message(s) are now private to the owner", done)
    return done


def scan_rest(store: Any, *, pause: float = 0.0, stop: Any = None) -> int:
    """Mark stored mail that names a private person in a spelling SQL cannot search for: all
    mail once for every change of the list, later only mail that is new since (each was judged
    when it arrived). Slow on a large store, so the service runs it in a thread with its own
    connection and ``pause`` between mails. Returns how many were marked."""
    import time

    known = people(store)
    if not known:
        return 0
    digest = hashlib.sha256("\n".join(sorted(known)).encode()).hexdigest()[:16]
    done_for, _sep, upto = str(store.triage_meta("private_scan") or "").partition("|")
    top = int(upto or 0) if done_for == digest else 0
    marked = 0
    ids = [int(r["id"]) for r in store.conn.execute(
        "SELECT id FROM messages WHERE owner_private=0 AND purged_at IS NULL AND id>? ORDER BY id", (top,))]
    for mid in ids:
        if stop is not None and stop.is_set():
            return marked
        r = store.conn.execute("SELECT from_addr, from_name, to_addrs, cc_addrs, reply_to_addrs, subject, sanitized_text, raw_html "
                               "FROM messages WHERE id=?", (mid,)).fetchone()
        if r is not None and any(holds(_text(v), known) for v in tuple(r)):
            mark(store, mid, "conversation")
            marked += 1
        top = mid
        time.sleep(pause)
    store.set_triage_meta("private_scan", f"{digest}|{top}")
    return marked


def forget_person(store: Any, address: str) -> int:
    """Take one person off the list (someone named by mistake or out of spite) and make public
    again the mail that was private only because of them. Mail a rule matched stays private.
    Returns how many mails became public; raises ValueError when the address is not listed."""
    if "@" not in address:
        raise ValueError("that is not an email address")
    addr = canonical(*address.strip().rsplit("@", 1))
    if store.conn.execute("DELETE FROM private_people WHERE addr=?", (addr,)).rowcount != 1:
        store.conn.commit()
        raise ValueError("that address is not on the list")
    store.conn.commit()
    known = people(store)
    freed = 0
    for r in store.conn.execute("SELECT id, thread_id, from_addr, from_name, to_addrs, cc_addrs, reply_to_addrs, subject, "
                                "sanitized_text, raw_html FROM messages WHERE private_rule='conversation'").fetchall():
        first = store.conn.execute("SELECT id, owner_private FROM messages WHERE thread_id=? ORDER BY id LIMIT 1",
                                   (r["thread_id"],)).fetchone()
        if (first["id"] != r["id"] and is_private(first)) or any(holds(_text(v), known) for v in tuple(r)[2:]):
            continue
        store.conn.execute("UPDATE messages SET owner_private=0, private_rule=NULL WHERE id=?", (int(r["id"]),))
        freed += 1
    store.conn.commit()
    return freed


# --------------------------------------------------------------------------- questions callers ask
def is_private(row: Any) -> bool:
    """For a message row. A row that lacks the column (a narrower SELECT) is a programming
    error, not a public mail: it raises."""
    return bool(int(row["owner_private"] or 0))


def draft_private(store: Any, draft: Any, *, actor: str = "") -> bool:
    """A draft on a private mail, or to a private person. A draft the asking agent
    (``actor``) wrote itself and nobody touched since is its own text, whoever it is to: a
    refusal for some recipients only would confirm a guess."""
    if draft["message_id"] is not None:
        row = store.conn.execute("SELECT owner_private FROM messages WHERE id=?", (draft["message_id"],)).fetchone()
        if row is not None and is_private(row):
            return True
    # Compose text with a private mail in it (a forward, a quoted answer), named or not.
    if store.conn.execute("SELECT 1 FROM drafts d JOIN messages m ON m.id=d.about_message_id "
                          "WHERE d.id=? AND m.owner_private!=0", (draft["id"],)).fetchone():
        return True
    if own_words(store, draft, actor):
        return False
    known = people(store)
    return bool(known) and any(
        holds(str(draft[k] or ""), known) for k in ("recipient", "cc", "bcc", "subject", "body"))


def own_words(store: Any, draft: Any, actor: str) -> bool:
    """A draft the agent wrote and nobody touched, and none of it from a time when it could
    still read who the person was."""
    return bool(actor) and str(draft["author"] or "") == actor and not draft["human_opened_at"] \
        and not int(draft["human_edited"] or 0) \
        and _own_guess(store, f"{draft['recipient']} {draft['cc'] or ''} {draft['bcc'] or ''} {draft['subject']} {draft['body']}",
                       draft["created_at"])


def _own_guess(store: Any, text: str, written_at: Any) -> bool:
    """Whether an agent's text can only name a private person by its own guess: it was written
    after that person became private, when no answer named them any more."""
    named = {p for p in people(store) if holds(text, [p], wide=True)}
    if not named:
        return True
    ph = ",".join("?" for _ in named)
    since = store.conn.execute(f"SELECT MAX(COALESCE(added_at,'9999')) FROM private_people WHERE addr IN ({ph})",
                               tuple(named)).fetchone()[0]
    return str(written_at or "") > str(since)


def free_own_notes(store: Any, data: Any, agent_id: str) -> Any:
    """Notes in an answer that the asking agent wrote itself go back as written, wherever they
    are listed; notes from before a person became private do not."""
    if isinstance(data, dict):
        if {"id", "kind", "title"} <= data.keys():  # a note, in whichever list; its author from the store
            row = store.conn.execute("SELECT author, title, body, created_at FROM agent_notes WHERE id=? AND title=?",
                                     (data["id"], data["title"])).fetchone()
            if row is not None and row["author"] == agent_id and _own_guess(store, f"{row['title']} {row['body']}", row["created_at"]):
                return as_written(data)
        return {k: free_own_notes(store, v, agent_id) for k, v in data.items()}
    if isinstance(data, list):
        return [free_own_notes(store, v, agent_id) for v in data]
    return data


def mask_refusal(store: Any, message: str, payload: Any) -> str:
    """An error text, masked, except for what the request itself said: withholding an echo would
    confirm a guess."""
    known = people(store)
    if not known:
        return message
    return str(mask(message, known - addresses_in(json.dumps(payload, ensure_ascii=False, default=str))))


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
        return WITHHELD if holds(value, known, wide=True) else value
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
            return holds(v, known, wide=True)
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
