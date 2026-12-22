"""Model-assisted learning from edits: one batched request, a few notes, strict filtering.

The rules in :mod:`mailforge.drafting.learn` find habits without a model. This pass lets a model
(local, hosted or platform) spot wording habits the rules cannot name. It is built to cost little
and to trust nothing:

* **Rarely.** It runs when at least :data:`MIN_PAIRS` new edits have piled up, or when at least
  :data:`DAILY_MIN_PAIRS` have and a day has passed. One request carries up to :data:`BATCH`
  edits. ``[ai.features] learning_daily_cap`` (default 2) limits the requests a day; a hosted or
  platform call is counted, a model server of your own is not. It is behind the same
  ``[ai.features] learning`` switch as everything else here.
* **Only what was changed.** The model sees short removed/added pieces of each edit (the ones the
  rules already stored, stripped of addresses and numbers, masked again for a remote backend), a
  letter for the person and the company, and the kind of mail. Never a whole mail, an address, a
  name from a greeting, or an edit whose source mail is quarantined, held or (for a remote
  backend) not yet screened.
* **Nothing it says is trusted.** A note must cite at least two edits it was shown; its scope's
  key is worked out here from those edits (the model never supplies an address); it passes the
  same privacy filter as every note and is dropped when it reads as an instruction. A malformed
  answer changes nothing. Notes are only ever added: the owner's own, edited and pinned notes
  are never changed, and a model note comes last when the notes for a draft are chosen.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from . import learn
from .notes import clean_note, learning_enabled, looks_like_instruction, redact

log = logging.getLogger(__name__)

MIN_PAIRS = 10
DAILY_MIN_PAIRS = 3
BATCH = 10
INTERVAL = timedelta(hours=24)
MODEL_NOTES_PER_SCOPE = 3
HUNKS = 3
_KEY_LAST_PAIR = "learnmodel:last_pair"
_KEY_LAST_RUN = "learnmodel:last_run"
_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _norm(text: str) -> str:
    return " ".join(str(text or "").lower().split())


def _features(row: dict[str, Any]) -> dict[str, Any]:
    try:
        f = json.loads(row.get("diff_json") or "{}")
    except ValueError:
        return {}
    return f if isinstance(f, dict) else {}


_WORD = re.compile(r"[^\W\d_][\w'’-]*")
_PRONOUN_I = re.compile(r"I(?:['’](?:m|ll|d|ve))?$")


def may_hold_a_name(text: str) -> bool:
    """True when a piece of a sentence might carry a person's or company's name, which a remote model
    must never see (the mask does not know names without Presidio). Any capitalised word that does not
    open a sentence counts, and so does text in a script without capitals, which cannot be told apart."""
    t = str(text or "")
    for m in _WORD.finditer(t):
        w = m.group(0)
        if ord(w[0]) > 0x24F and not w[0].isupper():
            return True  # no letter case to go by (CJK, Arabic, ...): withhold
        if not w[0].isupper() or _PRONOUN_I.match(w):
            continue
        before = t[:m.start()].rstrip()
        if before and before[-1] not in ".!?":
            return True
    return False


def hunks(features: dict[str, Any], remote: bool = False) -> tuple[list[str], list[str]]:
    """What one edit removed and added: a changed greeting and sign-off, then the sentences cut and added.

    For a remote backend a sign-off keeps only its first line (the closing words, not the signature
    under them) and a sentence that might hold a name is withheld whole."""
    removed: list[str] = []
    added: list[str] = []
    for key in ("greeting", "signoff"):
        pair = features.get(key) or [None, None]
        if len(pair) != 2:
            continue
        if remote and key == "signoff":
            pair = [str(x).split(" / ")[0] if x else x for x in pair]
            pair = [None if x and may_hold_a_name(x) else x for x in pair]  # a closing line can be a whole sentence
        if pair[0] != pair[1]:
            if pair[0]:
                removed.append(str(pair[0]))
            if pair[1]:
                added.append(str(pair[1]))
    cut = [str(s) for s in (features.get("cut") or [])]
    add = [str(s) for s in (features.get("added") or [])]
    if remote:
        cut = [s for s in cut if not may_hold_a_name(s)]
        add = [s for s in add if not may_hold_a_name(s)]
    return removed + cut[:HUNKS], added + add[:HUNKS]


def _mask(text: str, remote: bool) -> str:
    out = redact(text)
    if remote:
        try:
            from ..security import presidio

            out = presidio.redact(out)
        except Exception:  # noqa: BLE001 - the regex mask above already ran
            log.debug("presidio mask failed", exc_info=True)
    return out


def build_payload(rows: list[dict[str, Any]], *, remote: bool) -> tuple[dict[str, Any], dict[int, dict[str, Any]]]:
    """The request body and, for each pair id in it, the stored pair (used to check the answer)."""
    who: dict[str, str] = {}
    org: dict[str, str] = {}
    sent: dict[int, dict[str, Any]] = {}
    pairs: list[dict[str, Any]] = []
    for r in rows:
        if len(pairs) >= BATCH:
            break
        f = _features(r)
        removed, added = hunks(f, remote)
        if not (removed or added) or f.get("same"):
            continue
        words = f.get("words") or []
        w0, w1 = (words[0], words[1]) if len(words) == 2 else (0, 0)
        length = "same" if not w0 or abs(w1 - w0) < max(3, w0 * 0.15) else ("shorter" if w1 < w0 else "longer")
        letter = lambda book, key: book.setdefault(key, _LETTERS[len(book) % 26])  # noqa: E731
        pid = int(r["pair_id"])
        pairs.append({
            "id": pid, "who": letter(who, r["recipient"]), "org": letter(org, r["recipient_domain"]),
            "kind": str(r.get("kind") or "") or "-", "length": length,
            "removed": [_mask(h, remote) for h in removed], "added": [_mask(h, remote) for h in added],
        })
        sent[pid] = r
    return {"pairs": pairs}, sent


def scope_key(scope: str, cited: list[dict[str, Any]]) -> str | None:
    """The key of a note's scope, from the pairs it cites, or None when they do not fit the scope."""
    people = {str(c["recipient"]) for c in cited}
    if scope == "recipient":
        return next(iter(people)) if len(people) == 1 else None
    if len(people) < 2:
        return None  # a habit beyond one person needs two people
    if scope == "domain":
        domains = {str(c["recipient_domain"]) for c in cited}
        if len(domains) != 1 or next(iter(domains)) in learn.PUBLIC_DOMAINS:
            return None
        return next(iter(domains))
    if scope == "kind":
        kinds = {str(c.get("kind") or "") for c in cited}
        return next(iter(kinds)) if len(kinds) == 1 and "" not in kinds else None
    if scope == "global":
        return ""
    return None


def store_notes(store: Any, answer: dict[str, Any] | None, sent: dict[int, dict[str, Any]]) -> dict[str, int]:
    """Keep the valid notes of one answer. Returns counts: ``stored``, ``refreshed``, ``dropped``."""
    out = {"stored": 0, "refreshed": 0, "dropped": 0}
    for n in list((answer or {}).get("notes") or []):
        try:
            ids = sorted({int(i) for i in n.get("pair_ids") or []})
            cited = [sent[i] for i in ids if i in sent]
            text = clean_note(str(n.get("text") or ""))
            if len(cited) < 2 or len(cited) != len(ids) or text is None or looks_like_instruction(text):
                out["dropped"] += 1
                continue
            scope = str(n.get("scope") or "")
            key = scope_key(scope, cited)
            if key is None:
                out["dropped"] += 1
                continue
            sig = _norm(text)
            if store.style_note_blocked(scope, key, "model", sig):
                out["dropped"] += 1  # the owner deleted this note: it does not come back
                continue
            existing = list(store.style_notes_for(scope, key))
            same = next((r for r in existing if _norm(r["text"]) == sig), None)
            if same is not None:
                if same["source"] == "model":
                    merged = sorted({*[int(i) for i in json.loads(same["pair_ids"] or "[]")], *ids})
                    if merged != json.loads(same["pair_ids"] or "[]"):
                        store.style_note_refresh(int(same["id"]), sig=sig, text=str(same["text"]),
                                                 evidence=len(merged), pair_ids=merged)
                        out["refreshed"] += 1
                        continue
                out["dropped"] += 1  # already said (by a rule or by the owner): nothing to add
                continue
            if sum(1 for r in existing if r["source"] == "model") >= MODEL_NOTES_PER_SCOPE:
                out["dropped"] += 1
                continue
            store.style_note_insert(scope=scope, scope_key=key, rule="model", sig=sig, text=text, source="model",
                                    evidence=len(ids), pair_ids=ids)
            out["stored"] += 1
        except Exception:  # noqa: BLE001 - one bad entry never costs the others
            log.exception("could not keep a model style note")
            out["dropped"] += 1
    return out


def _last_run(store: Any) -> datetime | None:
    raw = store.triage_meta(_KEY_LAST_RUN)
    try:
        return datetime.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def due(store: Any, usable: int, now: datetime) -> bool:
    if usable >= MIN_PAIRS:
        return True
    last = _last_run(store)
    return usable >= DAILY_MIN_PAIRS and (last is None or now - last >= INTERVAL)


async def run_learning_pass(store: Any, settings: Any, chain: Any = None, *, now: datetime | None = None) -> Any:
    """One model-assisted learning pass. No request at all unless learning is on, a model exists,
    enough new edits are waiting and the day's cap allows."""
    from ..triage import needs_ai
    from ..triage.needs_ai import PassResult

    if not learning_enabled(settings):
        return PassResult("off")
    chain = chain or await asyncio.to_thread(needs_ai._resolve, settings)
    if chain is None or chain.primary.level == "none":
        return PassResult("off")
    remote = chain.primary.level in ("hosted", "platform")
    if needs_ai.cap_for(settings, "learning") <= 0 or (remote and needs_ai.cap_reached(store, settings, "learning")):
        return PassResult("cap")
    now = now or datetime.now(timezone.utc)
    last = int(store.triage_meta(_KEY_LAST_PAIR) or 0)
    if last > store.learning_max_pair_id():
        last = 0  # the stored edits were wiped and numbered again
    rows = store.learning_pairs(since_id=last, limit=100, allow_unscreened=not remote)
    if not due(store, len(rows), now):
        return PassResult("idle")
    payload, sent = build_payload(rows, remote=remote)
    if not sent:
        store.set_triage_meta(_KEY_LAST_PAIR, str(max(int(r["pair_id"]) for r in rows)))
        return PassResult("idle")
    result = await chain.run_task("learn", payload)
    requests = max(int(result.calls or 0), 1) if needs_ai._worth_counting(result.reason) else 0
    if requests and remote:
        store.note_ai_calls("learning", requests)
    if not result.ok and result.reason != "invalid":
        return PassResult(needs_ai._status(result), asked=len(sent), requests=requests)
    # An answer was paid for (valid or not): do not ask about the same edits again.
    store.set_triage_meta(_KEY_LAST_PAIR, str(max(sent)))
    store.set_triage_meta(_KEY_LAST_RUN, now.isoformat())
    kept = store_notes(store, result.data, sent) if result.ok else {"stored": 0, "refreshed": 0, "dropped": 0}
    needs_ai._audit(store, "learn", result.model or result.backend, len(sent))
    return PassResult("done" if result.ok else "failed", asked=len(sent),
                      labelled=kept["stored"] + kept["refreshed"], requests=requests)
