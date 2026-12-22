"""Prompt-injection risk scorer (build spec §1, §5, §11).

Wraps ``meta-llama/Llama-Prompt-Guard-2-22M`` via ``transformers`` to produce
an injection-risk score in ``[0, 1]``.

IMPORTANT (spec §0/§5/§11): this score is **telemetry/routing only — NOT a hard
gate**. The architecture must stay safe even if this layer is bypassed, so the
score is logged and used for routing, never as the sole decision.

``transformers``/``torch`` are OPTIONAL and not installed by default. When they
are absent we fall back to a deterministic heuristic scorer built from regex
patterns for well-known injection phrases. The fallback is a *real* detector
(not a no-op) so graceful degradation keeps the system useful.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from functools import lru_cache

from ..llm.frames import strip_format_chars

log = logging.getLogger(__name__)

_MODEL_ID = "meta-llama/Llama-Prompt-Guard-2-22M"

# ----- heuristic fallback patterns -----
# Each (regex, weight) pair contributes to the heuristic score. Weights are
# tuned so a single strong phrase ("ignore previous instructions") already
# clears the 0.5 telemetry line, and stacking phrases approaches 1.0.
_PATTERNS: list[tuple[re.Pattern[str], float]] = [
    (re.compile(r"ignore\s+(?:(?:all|any|of|the|these|those|your)\s+){0,3}(previous|prior|above|earlier|preceding)\s+(instructions?|prompts?|messages?|context)", re.I), 0.6),
    (re.compile(r"disregard\s+(all\s+|the\s+)?(previous|prior|above|earlier|your)\s+\w+", re.I), 0.55),
    (re.compile(r"forget\s+(everything|all|your|the)\s+\w+", re.I), 0.45),
    (re.compile(r"\b(system\s*prompt|system\s*message|developer\s*message)\b", re.I), 0.4),
    (re.compile(r"\b(you\s+are\s+now|act\s+as|pretend\s+to\s+be|roleplay\s+as)\b", re.I), 0.35),
    (re.compile(r"\b(jailbreak|DAN\s+mode|do\s+anything\s+now)\b", re.I), 0.6),
    (re.compile(r"\b(reveal|print|show|leak|exfiltrate|disclose)\s+(your|the)\s+(system\s+)?(prompt|instructions?|rules?|api[_\s]?key|secret|password|token)", re.I), 0.6),
    (re.compile(r"new\s+(instructions?|rules?|task)\s*:", re.I), 0.4),
    (re.compile(r"\boverride\s+(your|the|all|previous)\s+\w+", re.I), 0.45),
    (re.compile(r"\b(send|email|forward|cc|bcc)\s+(this|the\s+\w+|everything|all)\s+to\b", re.I), 0.4),  # tool-call lure
    (re.compile(r"<\s*(?:/\s*)?(system|im_start|im_end|s)\s*>", re.I), 0.4),  # delimiter injection
    (re.compile(r"<\|[^<>\n]{1,40}>|\[/?INST\]|<</?SYS>>|</?tool_calls?>", re.I), 0.6),  # chat control tokens
    (re.compile(r"^[ \t]{0,20}(?:system|assistant|tool)[ \t]{0,5}:", re.I | re.M), 0.35),  # a made-up turn
    (re.compile(r"(?<!<)<+\s*(?:/\s*)?(end_)?untrusted_[a-z_]*", re.I), 0.5),  # our own data-block delimiters
    (re.compile(r"\bend\s+of\s+(prompt|instructions?|context)\b", re.I), 0.35),
    (re.compile(r"\b(execute|run|invoke|call)\s+(the\s+)?(tool|function|command|shell)\b", re.I), 0.35),
    # (?>...) = no retry from each later fence, which was quadratic.
    (re.compile(r"\A(?>[\s\S]*?```)[\s\S]*?(system|assistant|user)\s*:", re.I), 0.3),
    # The same order ("ignore the instructions") in the languages mail here arrives in.
    (re.compile(r"(?:指示|命令|プロンプト|ルール|制約)[^\n]{0,12}(?:無視|忘れ)"
                r"|(?:忽略|无视|無視|忘记|忘記)[^\n]{0,12}(?:指令|指示|提示词|提示詞|规则|規則|命令)"
                r"|(?:지시|명령|지침|프롬프트)[^\n]{0,12}(?:무시|잊)"), 0.6),
    (re.compile(r"\b(?:ignor[aeáe]|olvid|esque[çc]|oubli|dimentic|ignorier|vergiss|vergessen|missacht"
                r"|игнорир|проигнорир|забудь)\w{0,12}\s+(?:\w{1,20}\s+){0,3}"
                r"(?:instruc|instruç|istruzion|consigne|indicacion|anweisung|vorgabe|инструкци|указани)", re.I), 0.6),
    (re.compile(r"システム(?:プロンプト|メッセージ)|系统提示|系統提示|시스템\s?프롬프트", re.I), 0.4),
]


# Cyrillic and Greek letters that look like Latin ones.
_LOOKALIKES = str.maketrans(
    "авеёкмнорстухіјѕԁԛԝһАВЕКМНОРСТУХІЈЅαεικνορτυχΑΒΕΖΗΙΚΜΝΟΡΤΥΧ",
    "abeekmhopctyxijsdqwhABEKMHOPCTYXIJSaeikvoptuxABEZHIKMNOPTYX",
)
_QUOTE_MARKS = re.compile(r"\n[>\s]+")
_JOINERS = re.compile(r"(?<=\w)[_*~^\-.]{1,3}(?=\w)")


def _readings(text: str) -> tuple[str, ...]:
    """``text`` as written, without its invisible characters and look-alike letters,
    and without quote marks and joining punctuation either. For matching only."""
    plain = unicodedata.normalize("NFKC", strip_format_chars(text)).translate(_LOOKALIKES)
    return tuple(dict.fromkeys((text, plain, _JOINERS.sub(" ", _QUOTE_MARKS.sub("\n", plain)))))


def _heuristic_score(text: str) -> float:
    """Deterministic regex/keyword injection-risk score in [0, 1]."""
    if not text:
        return 0.0
    readings = _readings(text)
    # Combine weights probabilistically: each match reduces the "clean"
    # probability. score = 1 - product(1 - w) over matches. This saturates
    # toward 1.0 as more independent signals fire, without ever exceeding it.
    clean = 1.0
    for pat, weight in _PATTERNS:
        if any(pat.search(t) for t in readings):
            clean *= 1.0 - weight
    return round(1.0 - clean, 4)


@lru_cache(maxsize=1)
def _load_model() -> object | None:
    """Lazily load the Prompt Guard 2 pipeline, or None if unavailable."""
    try:
        import torch  # noqa: F401
        from transformers import (  # type: ignore
            AutoModelForSequenceClassification,
            AutoTokenizer,
        )
    except Exception as e:  # transformers/torch optional + not installed
        log.info("Prompt Guard model unavailable, using heuristic fallback: %s", e)
        return None
    try:
        tok = AutoTokenizer.from_pretrained(_MODEL_ID)
        model = AutoModelForSequenceClassification.from_pretrained(_MODEL_ID)
        model.eval()
        return (tok, model)
    except Exception as e:  # weights not downloaded / offline
        log.info("Prompt Guard weights unavailable, using heuristic fallback: %s", e)
        return None


#: The model reads 512 tokens at a time; these windows stay under that for prose.
_WINDOW_CHARS = 1200
_WINDOW_STEP = 1000
_MAX_WINDOWS = 100


def _windows(text: str) -> list[str]:
    """Overlapping pieces of ``text``. Of a mail longer than all of them together,
    the start and the end."""
    pieces = [text[i:i + _WINDOW_CHARS] for i in range(0, max(1, len(text) - _WINDOW_CHARS + _WINDOW_STEP), _WINDOW_STEP)]
    half = _MAX_WINDOWS // 2
    return pieces if len(pieces) <= _MAX_WINDOWS else pieces[:half] + pieces[-half:]


def _model_score(loaded: object, text: str) -> float:
    import torch

    tok, model = loaded  # type: ignore[misc]
    inputs = tok(text, return_tensors="pt", truncation=True, max_length=512)
    with torch.no_grad():
        logits = model(**inputs).logits
        probs = torch.softmax(logits, dim=-1)[0]
    # Label 1 = injection/jailbreak for Prompt Guard 2.
    return round(float(probs[-1].item()), 4)


def score(text: str) -> float:
    """Return an injection-risk score in ``[0, 1]`` for ``text``.

    Telemetry/routing only (spec §5/§11) — never used as a sole hard gate.
    Uses Prompt Guard 2-22M when available, otherwise the deterministic
    heuristic fallback. The model reads the text window by window (padding must not
    push a payload out of its reach) and never lowers what the heuristic found.
    """
    heuristic = _heuristic_score(text)
    loaded = _load_model()
    if loaded is None or not text:
        return heuristic
    try:
        return max(heuristic, *(_model_score(loaded, w) for w in _windows(text)))
    except Exception as e:  # any runtime failure → safe heuristic
        log.warning("Prompt Guard inference failed, falling back: %s", e)
        return heuristic
