"""Full-text search over the local index (SQLite FTS5), with filters.

Syntax (everything combines with AND)::

    plain words          each word must appear (sender, recipients, subject,
                         body text or attachment file names)
    "quoted phrase"      the exact phrase
    from:amazon          sender name or address contains it
    to:hello@            recipient contains it
    subject:invoice      subject contains it
    tag:receipt          has that tag (receipt, payment, invoice/to-pay, tax, ...)
    has:attachment       has a file attached (also has:pdf)
    before:2026-12-01    received before that day (after: likewise; YYYY or YYYY-MM work)
    is:new / is:later / is:done / is:starred / is:spam / in:saved / in:trash
    account:name         one mailbox

A plain word that names a tag (``receipt``, ``領収書``, ``taxes``...) also finds
mail with that tag that never uses the word. Search covers the inbox, Saved
and Spam; mail in Trash is left out unless the search says ``in:trash``.

The index uses the ``trigram`` tokenizer, which matches inside words and in
Japanese text (no spaces). Terms shorter than three characters fall back to a
plain substring match.
"""

from __future__ import annotations

import re
import shlex
import time
from dataclasses import dataclass, field
from typing import Any

from .tags import tag_key

HL_OPEN = "\x02"
HL_CLOSE = "\x03"

_DATE = re.compile(r"^(\d{4})(?:-(\d{1,2})(?:-(\d{1,2}))?)?$")
_KEYS = {"from", "to", "subject", "tag", "has", "before", "after", "is", "in", "account"}


@dataclass
class Query:
    words: list[str] = field(default_factory=list)
    phrases: list[str] = field(default_factory=list)
    fields: dict[str, list[str]] = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)
    has_attachment: bool = False
    has_pdf: bool = False
    starred: bool = False
    before: str = ""
    after: str = ""
    states: list[str] = field(default_factory=list)
    places: list[str] = field(default_factory=list)
    account: str = ""
    unknown: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.words or self.phrases or self.fields or self.tags or self.has_attachment
                    or self.has_pdf or self.starred or self.before or self.after or self.states or self.places
                    or self.account)


def _date_bound(value: str, *, end: bool) -> str:
    m = _DATE.match(value.strip())
    if not m:
        return ""
    y, mo, d = int(m.group(1)), m.group(2), m.group(3)
    if d:
        return f"{y:04d}-{int(mo):02d}-{int(d):02d}"
    if mo:
        mo_i = int(mo)
        if end:  # "before:2026-05" = before May 1st
            return f"{y:04d}-{mo_i:02d}-01"
        return f"{y:04d}-{mo_i:02d}-01"
    return f"{y:04d}-01-01"


def parse(text: str) -> Query:
    """Parse the search box. Never raises: unbalanced quotes are closed."""
    raw = str(text or "").strip()
    if raw.count('"') % 2:
        raw += '"'
    try:
        tokens = shlex.split(raw, posix=True)
    except ValueError:
        tokens = raw.replace('"', " ").split()
    # shlex drops which tokens were quoted: find phrases separately.
    quoted = set(re.findall(r'"([^"]+)"', raw))
    q = Query()
    for tok in tokens:
        if tok in quoted and " " in tok:
            q.phrases.append(tok)
            continue
        key, sep, value = tok.partition(":")
        key_l = key.lower()
        if sep and key_l in _KEYS and value:
            v = value.strip()
            if key_l in {"from", "to", "subject"}:
                q.fields.setdefault(key_l, []).append(v)
            elif key_l == "tag":
                k = tag_key(v)
                if k:
                    q.tags.append(k)
                else:
                    q.unknown.append(tok)
            elif key_l == "has":
                if v.lower() in {"attachment", "attachments", "file", "files"}:
                    q.has_attachment = True
                elif v.lower() == "pdf":
                    q.has_pdf = True
                else:
                    q.unknown.append(tok)
            elif key_l == "before":
                q.before = _date_bound(v, end=True) or q.before
            elif key_l == "after":
                q.after = _date_bound(v, end=False) or q.after
            elif key_l == "is":
                vl = v.lower()
                if vl in {"new", "later", "done"}:
                    q.states.append(vl)
                elif vl == "spam":
                    q.places.append("spam")
                elif vl in {"starred", "flagged"}:
                    q.starred = True
                elif vl in {"unread"}:
                    q.states.append("new")
                else:
                    q.unknown.append(tok)
            elif key_l == "in":
                vl = v.lower()
                if vl in {"saved", "archive", "archived"}:
                    q.places.append("saved")
                elif vl in {"trash", "deleted"}:
                    q.places.append("trash")
                elif vl in {"spam", "junk"}:
                    q.places.append("spam")
                elif vl == "inbox":
                    q.places.append("inbox")
                else:
                    q.unknown.append(tok)
            elif key_l == "account":
                q.account = v
            continue
        if tok.strip():
            q.words.append(tok.strip())
    return q


def _fts_quote(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def _like(term: str) -> str:
    return "%" + re.sub(r"([\\%_])", r"\\\1", term) + "%"


@dataclass
class SearchResult:
    ids: list[int]
    snippets: dict[int, str]
    elapsed_ms: float
    query: Query
    truncated: bool = False


def search(
    store: Any,
    text: str,
    *,
    tag: str = "",
    account: str = "",
    state: str = "",
    place: str = "",
    after: str = "",
    before: str = "",
    has_attachment: bool = False,
    order: str = "relevance",
    limit: int = 300,
) -> SearchResult:
    """Run a search. ``order`` is ``relevance`` (best match first, newest
    first among equals) or ``newest``."""
    start = time.perf_counter()
    q = parse(text)
    if tag:
        q.tags.append(tag)
    if account:
        q.account = q.account or account
    if state:
        q.states.append(state)
    if place:
        q.places.append(place)
    q.after = q.after or after
    q.before = q.before or before
    q.has_attachment = q.has_attachment or has_attachment

    trigram = getattr(store, "fts_tokenizer", "trigram") == "trigram"
    min_len = 3 if trigram else 1
    conds: list[str] = ["m.purged_at IS NULL", "m.found_in_trash=0"]
    params: list[Any] = []
    rank_terms: list[str] = []

    def text_term(term: str, column: str | None, sql_cols: list[str]) -> str:
        if len(term) >= min_len:
            target = f"{column} : {_fts_quote(term)}" if column else _fts_quote(term)
            rank_terms.append(target)
            params.append(target)
            return "m.id IN (SELECT rowid FROM message_fts WHERE message_fts MATCH ?)"
        likes = " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in sql_cols)
        params.extend([_like(term)] * len(sql_cols))
        return f"({likes})"

    all_cols = ["m.from_addr", "m.from_name", "m.to_addrs", "m.subject", "m.sanitized_text"]
    for word in q.words:
        cond = text_term(word, None, all_cols)
        alias = tag_key(word)
        if alias:
            cond = (f"({cond} OR m.id IN (SELECT message_id FROM message_tags WHERE tag=? "
                    "AND removed=0))")
            params.append(alias)
        conds.append(cond)
    for phrase in q.phrases:
        conds.append(text_term(phrase, None, all_cols))
    for key, values in q.fields.items():
        column = {"from": "sender", "to": "recipients", "subject": "subject"}[key]
        sql_cols = {"from": ["m.from_addr", "m.from_name"], "to": ["m.to_addrs", "m.cc_addrs"],
                    "subject": ["m.subject"]}[key]
        for v in values:
            conds.append(text_term(v, column, sql_cols))
    for t in q.tags:
        conds.append("m.id IN (SELECT message_id FROM message_tags WHERE tag=? AND removed=0)")
        params.append(t)
    if q.has_attachment:
        conds.append("m.has_attachments=1")
    if q.starred:
        conds.append("m.starred=1")
    if q.has_pdf:
        conds.append("m.id IN (SELECT message_id FROM attachments WHERE lower(filename) LIKE '%.pdf')")
    if q.after:  # a day is a day of this machine, as the dates on screen are
        conds.append("datetime(m.received_at,'localtime') >= datetime(?)")
        params.append(q.after)
    if q.before:
        conds.append("datetime(m.received_at,'localtime') < datetime(?)")
        params.append(q.before)
    if q.states:
        conds.append("m.triage_state IN (" + ",".join("?" for _ in q.states) + ")")
        params.extend(q.states)
    place_sql = {
        "saved": "(m.archived=1 AND m.trashed=0)",
        "trash": "m.trashed=1",
        "spam": "(m.screening_status='SPAM' AND m.trashed=0)",
        "inbox": "(m.archived=0 AND m.trashed=0 AND m.screening_status!='SPAM')",
    }
    if "trash" not in q.places:
        conds.append("m.trashed=0")  # deleted mail only turns up with in:trash
    if q.places:
        conds.append("(" + " OR ".join(place_sql[p] for p in dict.fromkeys(q.places)) + ")")
    if q.account:
        conds.append("m.account_id IN (SELECT id FROM accounts WHERE name=?)")
        params.append(q.account)
    if q.unknown and not (q.words or q.phrases or q.fields or q.tags):
        # Only unknown operators: treat them as words rather than return everything.
        for tok in q.unknown:
            conds.append(text_term(tok, None, all_cols))

    where = " AND ".join(conds)
    rank_join = ""
    rank_params: list[Any] = []
    if rank_terms:
        expr = " OR ".join(rank_terms)
        rank_join = (
            "LEFT JOIN (SELECT rowid AS rid, bm25(message_fts, 4.0, 1.0, 6.0, 1.0, 3.0) AS score, "
            f"snippet(message_fts, 3, '{HL_OPEN}', '{HL_CLOSE}', '…', 14) AS snip "
            "FROM message_fts WHERE message_fts MATCH ?) r ON r.rid=m.id "
        )
        rank_params.append(expr)
    score = "COALESCE(r.score, 0.0)" if rank_terms else "0.0"
    snip = "r.snip" if rank_terms else "NULL"
    order_sql = (
        f"{score} ASC, datetime(m.received_at) DESC, m.id DESC" if order == "relevance"
        else "datetime(m.received_at) DESC, m.id DESC"
    )
    sql = (
        f"SELECT m.id, {snip} AS snip FROM messages m {rank_join}WHERE {where} "
        f"ORDER BY {order_sql} LIMIT ?"
    )
    rows = store.conn.execute(sql, (*rank_params, *params, int(limit) + 1)).fetchall()
    truncated = len(rows) > limit
    rows = rows[:limit]
    ids = [int(r["id"]) for r in rows]
    snippets = {int(r["id"]): str(r["snip"]) for r in rows if r["snip"]}
    return SearchResult(
        ids=ids,
        snippets=snippets,
        elapsed_ms=(time.perf_counter() - start) * 1000,
        query=q,
        truncated=truncated,
    )


def snippet_html(snippet: str) -> str:
    """Escape a snippet and turn the highlight markers into ``<mark>``."""
    from html import escape

    from ..mail.html_render import preview

    text = preview(snippet.replace(HL_OPEN, "\x10").replace(HL_CLOSE, "\x11"), 220)
    out = escape(text).replace("\x10", "<mark>").replace("\x11", "</mark>")
    # A marker cut off by the length limit must not leave an open element.
    if out.count("<mark>") > out.count("</mark>"):
        out += "</mark>"
    return out
