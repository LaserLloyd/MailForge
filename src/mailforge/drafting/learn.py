"""The deterministic part of learning from edits. No model, no network.

``features(offered, sent)`` describes ONE edit (greeting, sign-off, sentences cut or added,
length, exclamation marks and emoji, language). ``analyse(pairs, min_pairs)`` turns the
features of many edits into candidate notes. ``refresh_*`` reconciles the stored notes with
them: it adds or strengthens notes, removes derived notes that lost their support, and never
touches a note the owner wrote, edited or deleted.

Thresholds (plan section 4): per recipient 2 edits, per domain 2, per kind of mail 3,
everywhere 3. A note beyond a single recipient needs edits to at least two different people,
so a habit with one person stays a note about that person.
"""

from __future__ import annotations

import difflib
import json
import logging
import re
import statistics
from dataclasses import dataclass
from typing import Any

from ..security.prompt_guard import _heuristic_score
from .notes import clean_note, has_private_detail, own_words

log = logging.getLogger(__name__)

FEATURES_VERSION = 1
THRESHOLDS = {"recipient": 2, "domain": 2, "kind": 3, "global": 3}
#: Pairs read per scope (newest): keeps one refresh cheap whatever the history holds.
SCOPE_PAIR_LIMIT = 60
#: Mail providers whose domain says nothing about a person.
PUBLIC_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "yahoo.com", "yahoo.co.jp",
    "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com", "gmx.com", "gmx.de", "web.de",
    "mail.com", "qq.com", "163.com", "naver.com", "yandex.ru", "mail.ru",
})
SINGLETON_RULES = frozenset({"greeting", "signoff", "length", "plain", "language"})

_GREET_RX = re.compile(
    r"^\s*(hi|hello|hey|dear|good\s+(?:morning|afternoon|evening)|greetings|hallo|bonjour|hola|ciao|salut)"
    r"\b[ \t]*([^\n]*)$", re.I)
_SIGNOFF_WORDS = re.compile(
    r"^\s*(best|kind|warm|many|all the best|regards|thanks|thank you|cheers|sincerely|yours|cordially|"
    r"take care|talk soon|with thanks|warmly|respectfully|mit freundlichen|viele gr|cordialement|saludos|"
    r"atentamente|cheerio|ciao|bye|see you|speak soon|br\b|rgds)", re.I)
_SPLIT = re.compile(r"(?<=[.!?。！？])\s+|\n+")
_EMOJI = re.compile("[\U0001F300-\U0001FAFF☀-➿⭐⭕]")
_WORDS = re.compile(r"\w+", re.U)


# ------------------------------------------------------------------------- one edit
def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", str(text or "").lower(), flags=re.U).split())


def _paragraphs(body: str) -> list[str]:
    return [p for p in re.split(r"\n\s*\n", str(body or "").strip()) if p.strip()]


def greeting_template(body: str) -> str | None:
    first = next((ln for ln in str(body or "").strip().splitlines() if ln.strip()), "")
    m = _GREET_RX.match(first)
    if not m or len(first.strip()) > 60:
        return None
    word = " ".join(m.group(1).split()).capitalize()
    rest = m.group(2).strip()
    core = rest.rstrip(",!.: ").strip()
    end = "," if rest.endswith(",") else "!" if rest.endswith("!") else ""
    return word + (" [name]" if core else "") + end


def signoff_tail(body: str) -> str | None:
    """The closing block: the last paragraph when it is at most 3 short lines, lines joined by " / "."""
    paras = _paragraphs(body)
    if len(paras) < 2:
        return None
    lines = [ln.strip() for ln in paras[-1].splitlines() if ln.strip()]
    if not lines or len(lines) > 3 or any(len(ln) > 60 for ln in lines):
        return None
    return " / ".join(lines)


def _is_signoff(tail: str | None) -> bool:
    return bool(tail and _SIGNOFF_WORDS.match(tail))


def _core(body: str) -> str:
    """The body without its greeting line and its sign-off block."""
    paras = _paragraphs(body)
    if paras and greeting_template(paras[0]) and len(paras[0].splitlines()) == 1:
        paras = paras[1:]
    if len(paras) >= 2 and signoff_tail(body) is not None:
        paras = paras[:-1]
    return "\n\n".join(paras)


def _sentences(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for s in _SPLIT.split(str(text or "")):
        s = " ".join(s.split())
        if 12 <= len(s) <= 200:
            out.setdefault(_norm(s), s)
    return out


def _has_expressive(text: str) -> bool:
    return "!" in text or "！" in text or bool(_EMOJI.search(text))


_STOP = {
    "en": "the and to of you for that this with have are your will can please thank thanks would from",
    "es": "el la los las que de para con por una este gracias hola por favor usted como",
    "fr": "le la les des pour avec vous nous une est merci bonjour votre dans que cordialement",
    "de": "der die das und ist nicht mit ich sie wir für vielen dank bitte ihre eine auf",
    "pt": "o os as que de para com uma este obrigado olá você não por favor sua em",
    "it": "il lo gli che di per con una questo grazie ciao lei non sono vostro cordiali",
    "nl": "de het een en van voor met jij u niet dank bedankt hallo graag uw zijn",
}
_STOPSETS = {k: set(v.split()) for k, v in _STOP.items()}
LANGUAGE_NAMES = {"en": "English", "es": "Spanish", "fr": "French", "de": "German", "pt": "Portuguese",
                  "it": "Italian", "nl": "Dutch", "ja": "Japanese", "zh": "Chinese", "ko": "Korean",
                  "ru": "Russian", "ar": "Arabic"}


def detect_language(text: str) -> str | None:
    t = str(text or "")
    if len(t) < 20:
        return None
    n = len(t)
    counts = {
        "ja": len(re.findall("[぀-ヿ]", t)),
        "ko": len(re.findall("[가-힯]", t)),
        "ru": len(re.findall("[Ѐ-ӿ]", t)),
        "ar": len(re.findall("[؀-ۿ]", t)),
        "han": len(re.findall("[一-鿿]", t)),
    }
    for lang in ("ja", "ko", "ru", "ar"):
        if counts[lang] > 0.2 * n:
            return lang
    if counts["han"] > 0.2 * n:
        return "zh"
    words = [w.lower() for w in _WORDS.findall(t)]
    if len(words) < 5:
        return None
    scores = {lang: sum(1 for w in words if w in stop) for lang, stop in _STOPSETS.items()}
    best, second = sorted(scores.items(), key=lambda kv: -kv[1])[:2]
    if best[1] < 3 or best[1] - second[1] < 2:
        return None
    return best[0]


def features(offered: str, sent: str, source: str = "") -> dict[str, Any]:
    """What this one edit changed. Stored with the pair; sentences carrying a web address,
    email address, phone or account-like number are left out, and so are sentences of the
    mail being answered (``source``) and any that read as a prompt injection: a note is
    about the owner's words, and the other side must not be able to write one."""
    offered, sent = own_words(offered), own_words(sent)
    theirs = f" {_norm(source)} "
    off_sents, sent_sents = _sentences(_core(offered)), _sentences(_core(sent))

    def similar(norm: str, pool: dict[str, str]) -> bool:
        if norm in pool:
            return True
        sm = difflib.SequenceMatcher(None, norm, "")
        for other in pool:
            sm.set_seq2(other)
            if sm.real_quick_ratio() >= 0.8 and sm.quick_ratio() >= 0.8 and sm.ratio() >= 0.8:
                return True
        return False

    def owners(norm: str, s: str) -> bool:
        return not has_private_detail(s) and f" {norm} " not in theirs and not _heuristic_score(s)

    cut = [s for n, s in off_sents.items() if not similar(n, sent_sents) and owners(n, s)]
    added = [s for n, s in sent_sents.items() if not similar(n, off_sents) and owners(n, s)]
    o_tail, s_tail = signoff_tail(offered), signoff_tail(sent)
    o_tail = None if o_tail and _heuristic_score(o_tail) else o_tail
    s_tail = None if s_tail and _heuristic_score(s_tail) else s_tail
    # a closing block with an address, number or link is the owner's signature, not a habit: never kept
    o_tail = None if o_tail and has_private_detail(o_tail) else o_tail
    s_tail = None if s_tail and has_private_detail(s_tail) else s_tail
    return {
        "v": FEATURES_VERSION,
        "greeting": [greeting_template(offered), greeting_template(sent)],
        "signoff": [o_tail if _is_signoff(o_tail) or _is_signoff(s_tail) else None,
                    s_tail if _is_signoff(o_tail) or _is_signoff(s_tail) else None],
        "cut": cut[:10],
        "added": added[:10],
        "words": [len(_WORDS.findall(offered)), len(_WORDS.findall(sent))],
        "expressive": [_has_expressive(offered), _has_expressive(sent)],
        "lang": [detect_language(offered), detect_language(sent)],
        "same": _norm(offered) == _norm(sent),
    }


def similarity(offered: str, sent: str) -> float:
    return round(difflib.SequenceMatcher(None, _norm(offered), _norm(sent)).ratio(), 3)


# ------------------------------------------------------------------- many edits -> notes
@dataclass(frozen=True)
class Candidate:
    rule: str
    sig: str
    text: str
    pair_ids: tuple[int, ...]

    @property
    def ident(self) -> str:
        return self.rule if self.rule in SINGLETON_RULES else f"{self.rule}|{self.sig}"


def _quote(prefix: str, s: str, tail: str = "") -> str:
    room = 140 - len(prefix) - len(tail) - 2
    if len(s) > room:
        s = s[: max(room - 3, 1)].rstrip() + "..."
    return f'{prefix}"{s}"{tail}'


def _best(counter: dict[str, list[int]], threshold: int, ok: Any = None) -> tuple[str, list[int]] | None:
    """The most supported entry with at least ``threshold`` edits that ``ok(key)`` allows."""
    ranked = sorted(counter.items(), key=lambda kv: (-len(kv[1]), -max(kv[1])))
    for key, ids in ranked:
        if len(ids) < threshold:
            return None
        if ok is None or ok(key):
            return key, ids
    return None


def analyse(pairs: list[dict[str, Any]], threshold: int, blocked: Any = None) -> list[Candidate]:
    """Candidate notes from the features of ``pairs`` (each: ``pair_id`` and ``features``).
    ``blocked(rule, sig)`` = a note the owner deleted: the next best habit is offered instead."""
    blocked = blocked or (lambda rule, sig: False)
    out: list[Candidate] = []
    greet: dict[str, list[int]] = {}
    sign: dict[str, list[int]] = {}
    cuts: dict[str, list[int]] = {}
    cut_text: dict[str, str] = {}
    adds: dict[str, list[int]] = {}
    add_text: dict[str, str] = {}
    ratios: list[tuple[float, int]] = []
    plain: list[int] = []
    langs: dict[str, list[int]] = {}
    for p in pairs:
        f, pid = p["features"], int(p["pair_id"])
        if not f or f.get("v") != FEATURES_VERSION:
            continue
        go, gs = f.get("greeting") or [None, None]
        if go and (gs or "").lower() != go.lower():
            greet.setdefault(gs or "", []).append(pid)
        so, ss = f.get("signoff") or [None, None]
        if ss and _norm(ss) != _norm(so or ""):
            sign.setdefault(ss, []).append(pid)
        for s in f.get("cut") or ():
            cuts.setdefault(_norm(s), []).append(pid)
            cut_text.setdefault(_norm(s), s)
        for s in f.get("added") or ():
            adds.setdefault(_norm(s), []).append(pid)
            add_text.setdefault(_norm(s), s)
        wo, ws = f.get("words") or [0, 0]
        if wo >= 15:
            ratios.append((ws / wo, pid))
        eo, es = f.get("expressive") or [False, False]
        if eo and not es:
            plain.append(pid)
        lo, ls = f.get("lang") or [None, None]
        if lo and ls and lo != ls:
            langs.setdefault(ls, []).append(pid)

    if (g := _best(greet, threshold, lambda k: not blocked("greeting", k.lower()))) is not None:
        tmpl, ids = g
        text = f'Open with "{tmpl}" as the greeting.' if tmpl else "Start with no greeting line."
        out.append(Candidate("greeting", tmpl.lower(), text, tuple(ids)))
    if (s := _best(sign, threshold, lambda k: not blocked("signoff", _norm(k)))) is not None:
        tail, ids = s
        out.append(Candidate("signoff", _norm(tail), _quote("Sign off with ", tail, " (a / is a new line)."), tuple(ids)))
    for n, ids in sorted(cuts.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:2]:
        if len(ids) >= threshold:
            out.append(Candidate("cut", n, _quote("Leave out sentences like ", cut_text[n], "."), tuple(ids)))
    for n, ids in sorted(adds.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:2]:
        if len(ids) >= threshold:
            out.append(Candidate("added", n, _quote("Often add ", add_text[n], "."), tuple(ids)))
    if len(ratios) >= threshold:
        med = statistics.median(r for r, _ in ratios)
        if med <= 0.75:
            ids = [pid for r, pid in ratios if r <= 0.9]
            if len(ids) >= threshold:
                out.append(Candidate("length", "shorter",
                                     f"Keep replies shorter: you usually cut about {round((1 - med) * 100)}% of a draft.",
                                     tuple(ids)))
        elif med >= 1.35:
            ids = [pid for r, pid in ratios if r >= 1.1]
            if len(ids) >= threshold:
                out.append(Candidate("length", "longer",
                                     f"Write fuller replies: you usually add about {round((med - 1) * 100)}% to a draft.",
                                     tuple(ids)))
    if len(plain) >= threshold:
        out.append(Candidate("plain", "plain", "Avoid exclamation marks and emoji.", tuple(plain)))
    if (lg := _best(langs, threshold, lambda k: not blocked("language", k))) is not None:
        lang, ids = lg
        out.append(Candidate("language", lang, f"Reply in {LANGUAGE_NAMES.get(lang, lang)}.", tuple(ids)))
    return out


# --------------------------------------------------------------------- stored notes
def _with_features(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for r in rows:
        try:
            f = json.loads(r.get("diff_json") or "{}")
        except ValueError:
            f = {}
        out.append({**r, "features": f})
    return out


def refresh_scope(store: Any, scope: str, key: str, pairs: list[dict[str, Any]]) -> None:
    """Make the derived notes of one scope match what its pairs support."""
    threshold = THRESHOLDS[scope]
    cands = analyse(pairs, threshold, lambda rule, sig: store.style_note_blocked(scope, key, rule, sig))
    who = {int(p["pair_id"]): str(p["recipient"]) for p in pairs}
    if scope != "recipient":  # a habit across people, not one person's
        cands = [c for c in cands if len({who.get(i) for i in c.pair_ids}) >= 2]
    existing = list(store.style_notes_for(scope, key))
    by_ident = {(r["rule"] if r["rule"] in SINGLETON_RULES else f"{r['rule']}|{r['sig']}"): r
                for r in existing if r["rule"]}
    keep: set[int] = set()
    for c in cands:
        text = clean_note(c.text)
        if text is None or store.style_note_blocked(scope, key, c.rule, c.sig):
            continue
        row = by_ident.get(c.ident)
        if row is not None:
            keep.add(int(row["id"]))
            if row["source"] == "user":
                continue  # the owner's wording wins
            if (row["text"], row["sig"], int(row["evidence"])) != (text, c.sig, len(c.pair_ids)) or \
                    sorted(json.loads(row["pair_ids"] or "[]")) != sorted(c.pair_ids):
                store.style_note_refresh(int(row["id"]), sig=c.sig, text=text, evidence=len(c.pair_ids),
                                         pair_ids=list(c.pair_ids))
        else:
            keep.add(store.style_note_insert(scope=scope, scope_key=key, rule=c.rule, sig=c.sig, text=text,
                                             source="derived", evidence=len(c.pair_ids),
                                             pair_ids=list(c.pair_ids)))
    for row in existing:
        if row["rule"] and row["source"] == "derived" and not int(row["pinned"]) and int(row["id"]) not in keep:
            store.style_note_delete(int(row["id"]), block=False)  # lost its support: not a deletion by the owner


def refresh_for(store: Any, *, recipient: str, kind: str = "") -> None:
    """Re-derive every scope an edit to ``recipient`` can change."""
    recipient = str(recipient or "").strip().lower()
    domain = recipient.rsplit("@", 1)[1] if "@" in recipient else ""
    if recipient:
        refresh_scope(store, "recipient", recipient,
                      _with_features(store.learning_pairs(recipient=recipient, limit=SCOPE_PAIR_LIMIT)))
    if domain and domain not in PUBLIC_DOMAINS:
        refresh_scope(store, "domain", domain,
                      _with_features(store.learning_pairs(domain=domain, limit=SCOPE_PAIR_LIMIT)))
    if kind:
        refresh_scope(store, "kind", kind, _with_features(store.learning_pairs(kind=kind, limit=SCOPE_PAIR_LIMIT)))
    refresh_scope(store, "global", "", _with_features(store.learning_pairs(limit=SCOPE_PAIR_LIMIT)))
