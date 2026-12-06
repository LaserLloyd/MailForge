"""What each mail needs from its reader: Reply, Pay, File, FYI or Junk.

Rules decide first and decide most mail (the tag rules already know a bill from
a receipt from a newsletter); a model is asked only about mail the rules are
unsure of (``confidence < SURE``), see :mod:`mailforge.triage.needs_ai`.
A label is a suggestion for the list: it never moves, hides or deletes mail
(Junk mail stays in New until the person says otherwise).

Who wrote a label ranks: the person's own (``user``) beats an agent's
(``agent:<name>``), which beats a model's (``model``), which beats a rule's
(``rule``). A lower source never overwrites a higher one.

Also here: the one line a row shows under the subject (``row_line``): a model
summary when one exists, else the extracted fact ("Invoice 12,000 JPY, due 20
Dec"), else the first sentence of the mail. Never empty.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable, Mapping

NEEDS = ("reply", "pay", "file", "fyi", "junk")

LABELS = {"reply": "Reply", "pay": "Pay", "file": "File", "fyi": "FYI", "junk": "Junk"}

HINTS = {
    "reply": "A person wrote and expects an answer.",
    "pay": "A bill or invoice you have to pay.",
    "file": "A receipt, statement or tax record to keep.",
    "fyi": "Information only; nothing to do.",
    "junk": "Advertising, newsletter noise or likely spam.",
}

#: At or above this a rule label is final; below it a model may be asked.
SURE = 0.7
#: A model is asked about one mail at most this many times (answered or not).
MAX_ASKS = 2
#: Model labels never reach rule-level confidence (same cap as model tags).
MODEL_MAX_CONFIDENCE = 0.79

_RANK = {"rule": 0, "model": 1, "agent": 2, "user": 3}


def source_rank(source: str | None) -> int:
    """0 rule, 1 model, 2 agent, 3 user; anything unknown ranks as a rule."""
    s = str(source or "rule")
    if s.startswith("agent:"):
        return _RANK["agent"]
    return _RANK.get(s, 0)


def valid_label(label: str) -> str | None:
    key = str(label or "").strip().lower()
    return key if key in LABELS else None


@dataclass(frozen=True)
class NeedsGuess:
    label: str
    confidence: float
    reason: str

    @property
    def unsure(self) -> bool:
        return self.confidence < SURE


# --------------------------------------------------------------------------- #
# The rules
# --------------------------------------------------------------------------- #
#: A person is asking or requesting something (English and Japanese).
_ASKS = re.compile(
    r"[?？]|\b(?:please|could you|can you|would you|will you|let me know|need you to|"
    r"are you able|when can|do you want|would it be possible|get back to me)\b|"
    r"お願い|ください|下さい|いただけ|頂け|でしょうか|ですか|ますか|教えて|ご確認|返信|連絡",
    re.I,
)
_INFO_TAGS = ("security", "shipping", "travel", "subscription")
_FILE_TAGS = ("receipt", "payment", "tax", "statement")


def _quoted_stripped(text: str) -> str:
    return "\n".join(ln for ln in str(text or "").splitlines() if not ln.lstrip().startswith(">"))


def asks_something(subject: str, text: str) -> bool:
    return bool(_ASKS.search(f"{subject}\n{_quoted_stripped(text)[:600]}"))


def rule_needs(tags: Mapping[str, float], *, subject: str = "", text: str = "") -> NeedsGuess:
    """The rule label for a mail from its tags (``{tag: confidence}``), subject and text.

    Order: spam, bill, record, person, junk, notice, anything else. An answer
    below :data:`SURE` is a guess a model may improve."""
    c = {k: float(v) for k, v in tags.items()}
    if c.get("spam", 0) >= 0.6:
        return NeedsGuess("junk", c["spam"], "Screened as spam")
    if "invoice" in c:
        return NeedsGuess("pay", c["invoice"], "Tagged as a bill or invoice")
    file_hits = {k: c[k] for k in _FILE_TAGS if k in c}
    if file_hits:
        top = max(file_hits, key=file_hits.get)
        return NeedsGuess("file", file_hits[top], f"Tagged as {top}: a record to keep")
    if c.get("personal", 0) >= 0.6:
        if asks_something(subject, text):
            return NeedsGuess("reply", 0.8, "A person wrote and asks or requests something")
        return NeedsGuess("fyi", 0.5, "A person wrote; no question or request found by rule")
    if c.get("newsletter", 0) >= 0.6:
        return NeedsGuess("junk", c["newsletter"], "Newsletter or promotion")
    if "compliance" in c:
        return NeedsGuess("fyi", 0.5, "Official or legal mail; may need action")
    for key in _INFO_TAGS:
        if key in c:
            return NeedsGuess("fyi", 0.75, f"Notice ({key})")
    return NeedsGuess("fyi", 0.4, "No rule matched")


def rule_needs_for_row(store: Any, message_id: int) -> NeedsGuess | None:
    """Rule label from what the store holds (tags, subject, text), or None."""
    row = store.conn.execute(
        "SELECT subject, sanitized_text, purged_at FROM messages WHERE id=?", (int(message_id),)
    ).fetchone()
    if row is None or row["purged_at"]:
        return None
    tags = {t["tag"]: float(t["confidence"]) for t in store.tags_for([int(message_id)])[int(message_id)]}
    return rule_needs(tags, subject=str(row["subject"] or ""), text=str(row["sanitized_text"] or ""))


def refresh_rule_needs(store: Any, message_id: int, *, commit: bool = True) -> NeedsGuess | None:
    """(Re)compute and store the rule label. Never replaces a model's, an
    agent's or the person's label."""
    guess = rule_needs_for_row(store, message_id)
    if guess is not None:
        store.set_needs(message_id, guess.label, guess.confidence, "rule", guess.reason, commit=commit)
    return guess


def backfill_rule_needs(store: Any, limit: int = 500) -> int:
    """Give mail that has no label yet its rule label (local, no model)."""
    ids = [int(r["id"]) for r in store.conn.execute(
        "SELECT id FROM messages WHERE needs IS NULL AND purged_at IS NULL ORDER BY id DESC LIMIT ?",
        (int(limit),),
    )]
    for mid in ids:
        refresh_rule_needs(store, mid, commit=False)
    store.conn.commit()
    return len(ids)


def backfill_all(store: Any, batch: int = 500) -> int:
    """Label every unlabelled mail by rule, batch after batch (a few milliseconds each):
    filters and counts read the stored label, so a big old mailbox must not wait for one
    batch per polling round. Returns how many mails were labelled."""
    def unlabelled() -> int:
        return int(store.conn.execute(
            "SELECT COUNT(*) FROM messages WHERE needs IS NULL AND purged_at IS NULL").fetchone()[0])

    total, left = 0, unlabelled()
    while left:
        backfill_rule_needs(store, batch)
        now = unlabelled()
        if now >= left:  # a mail that cannot be labelled must not make this spin
            break
        total += left - now
        left = now
    return total


def effective(row: Any, tags: Iterable[dict[str, Any]] | None = None) -> tuple[str, str, float, str]:
    """``(label, source, confidence, reason)`` for a list row: the stored label,
    or the rule label worked out on the spot for mail not yet backfilled."""
    def get(name: str, default: Any = None) -> Any:
        try:
            return row[name]
        except (KeyError, IndexError, TypeError):
            return default

    stored = valid_label(get("needs") or "")
    if stored:
        return stored, str(get("needs_source") or "rule"), float(get("needs_conf") or 0.0), str(get("needs_reason") or "")
    guess = rule_needs(
        {t["tag"]: float(t["confidence"]) for t in (tags or ())},
        subject=str(get("subject") or ""), text=str(get("sanitized_text") or "")[:700],
    )
    return guess.label, "rule", guess.confidence, guess.reason


def source_text(source: str, confidence: float) -> str:
    if source == "user":
        return "set by you"
    if source.startswith("agent:"):
        return f"set by agent {source[6:] or 'unknown'}"
    if source == "model":
        return f"suggested by a model, {round(confidence * 100)}% sure"
    return "found by a rule" + ("" if confidence >= SURE else " (unsure)")


# --------------------------------------------------------------------------- #
# The one line under the subject
# --------------------------------------------------------------------------- #
LINE_CHARS = 140
_URL = re.compile(r"(?i)\b(?:https?://|www\.)\S+")
_GREETING = re.compile(
    r"^(?:hi|hello|hey|dear|good\s+(?:morning|afternoon|evening)|greetings|thanks|thank you)\b[^.!?。]{0,40}[,:!、]?$"
    r"|様$|さん$|^お世話になっております|^こんにちは|^いつも",
    re.I,
)
_SENTENCE_END = re.compile(r"[.!?。！？]")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def clean_line(text: str, limit: int = LINE_CHARS) -> str:
    """One plain line: links removed, control characters dropped, capped."""
    t = _URL.sub("", str(text or ""))
    t = "".join(ch if ch.isprintable() else " " for ch in t)
    return " ".join(t.split())[:limit].strip()


def first_sentence(text: str, limit: int = LINE_CHARS) -> str:
    """The first sentence of a mail's text, skipping greetings and quoted lines."""
    for raw in _quoted_stripped(text).splitlines():
        line = raw.strip()
        if not line or _GREETING.search(line) or set(line) <= set("-_=*# |"):
            continue
        line = _URL.sub("", line).strip()
        if not line:
            continue
        m = _SENTENCE_END.search(line)
        if m and m.end() >= 8:
            line = line[: m.end()]
        return clean_line(line, limit)
    return ""


def due_label(iso: str | None) -> str:
    try:
        d = date.fromisoformat(str(iso))
    except (TypeError, ValueError):
        return ""
    return f"{d.day} {_MONTHS[d.month - 1]}"


def fact_line(label: str, facts: Mapping[str, Any] | None, tags: Iterable[str] = ()) -> str:
    """"Invoice 12,000 JPY, due 20 Dec" from extracted facts, or ''."""
    if not facts or not facts.get("amount"):
        return ""
    amount = str(facts.get("amount") or "").strip()
    cur = str(facts.get("currency") or "").strip()
    if cur and cur.lower() not in amount.lower() and not re.search(r"[$¥￥€£円]", amount):
        amount = f"{amount} {cur}"
    tagset = set(tags)
    kind = "Invoice" if label == "pay" or "invoice" in tagset else (
        "Receipt" if "receipt" in tagset else "Payment" if "payment" in tagset else "")
    vendor = clean_line(facts.get("vendor") or "", 40)
    if kind and vendor:
        line = f"{kind} from {vendor}: {amount}"
    elif kind:
        line = f"{kind} {amount}"
    else:
        line = f"{vendor}: {amount}" if vendor else amount
    due = due_label(facts.get("due_date"))
    return clean_line(line + (f", due {due}" if due else ""))


def row_line(row: Any, label: str, facts: Mapping[str, Any] | None, tags: Iterable[str] = ()) -> str:
    """The "why" line of a list row; never empty. A model summary wins, then the
    extracted fact, then the first sentence, then the preview and the subject."""
    def get(name: str) -> Any:
        try:
            return row[name]
        except (KeyError, IndexError, TypeError):
            return None

    if int(get("quarantined") or 0):
        return "Held for your review: the text is not shown here."
    summary = clean_line(get("summary") or "")
    if summary:
        return summary
    fact = fact_line(label, facts, tags)
    if fact:
        return fact
    return (
        first_sentence(str(get("sanitized_text") or ""))
        or clean_line(get("preview") or "")
        or clean_line(get("subject") or "")
        or "(no text)"
    )
