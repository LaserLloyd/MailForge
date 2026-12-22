"""Security layer (build spec §0, §4, §5, §11).

This package implements the output guardrails and flow policy that make the
architecture safe (Meta "Agents Rule of Two" class [A]+[B]). The worst case
must stay bounded even if any single detection layer is bypassed, so every
module degrades gracefully (real regex/heuristic fallbacks) when its optional
ML dependency is absent.

Public surface:
  * ``run_output_guardrails(...)`` — the single orchestrator the agent graph
    calls before enqueue AND the UI calls after edit (spec §5).
  * ``score_injection(text)``      — Prompt Guard 2 telemetry score (§5/§11).
  * the individual guard modules    — for targeted use/testing.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from bleach.linkifier import TLDS

from . import (
    crossthread,
    guardrails,
    invariant_policy,
    logging_filter,
    presidio,
    prompt_guard,
    secrets_scan,
    url_check,
)

log = logging.getLogger(__name__)

__all__ = [
    "run_output_guardrails",
    "score_injection",
    "GuardrailReport",
    "install_redaction",
    "crossthread",
    "guardrails",
    "invariant_policy",
    "logging_filter",
    "presidio",
    "prompt_guard",
    "secrets_scan",
    "url_check",
]

# Local URL extractor (avoids importing another module's private regex).
_URL_EXTRACT_RE = re.compile(r"https?://[^\s)>\]}\"']+", re.I)


def _extract_urls(text: str) -> list[str]:
    return _URL_EXTRACT_RE.findall(text or "")


#: Endings that are country domains but far more often a file name (``setup.py``):
#: such a host counts only with a path behind it.
_FILE_ENDINGS = frozenset({"py", "sh", "md", "pl", "rs", "ps", "so"})
# Whatever the outgoing HTML would turn into a link: an address with any scheme, a
# Markdown target (also ``//host``), and a bare ``host.tld`` (bleach links those).
_MODEL_LINK_RES = (
    re.compile(r"[a-z][a-z0-9+.\-]{0,20}:/{2,}([^\s/?#)>\]\"'\\]+)", re.I),
    re.compile(r"\]\([ \t]{0,20}<?/{2,}([^\s/?#)>\]\"'\\]+)"),
    # Not bleach's own pattern: that one takes minutes on a long run of ``a-``.
    re.compile(r"(?<![a-z0-9@.\-])((?:[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?\.){1,8}(?:" + "|".join(t for t in TLDS if t not in _FILE_ENDINGS)
               + "|(?:" + "|".join(sorted(_FILE_ENDINGS)) + r")(?=/)))(?![a-z0-9\-]|\.[a-z0-9])", re.I),
)


def _link_hosts(text: str) -> set[str]:
    hosts = {h for rx in _MODEL_LINK_RES for h in rx.findall(text or "")}
    return {re.sub(r":\d*$", "", h.rsplit("@", 1)[-1]).strip(".").lower() for h in hosts} - {""}


def _invented_links(written: str, context: dict, store: object, settings: object) -> list[str]:
    """Hosts of links in ``written`` (by a model) that nobody vouched for.

    A model only ever sees ``[link_N]``, so a real address in its text was invented
    or dictated by the mail. Known are: the link allowlist, our own domains, hosts
    already in ``known_text``, and domains of people we wrote to. A sender does not
    count as known for having written to us (the drafter records every sender in the
    recipient allowlist), and an empty allowlist allows nothing here.
    """
    known = {str(d).lower() for d in getattr(settings, "link_allowlist_domains", set()) or set()}
    known |= {str(d).lower() for d in context.get("own_domains") or () if d}
    known |= _link_hosts(str(context.get("known_text") or ""))
    try:
        known |= {
            str(r["domain"]).lower() for r in store.conn.execute(  # type: ignore[attr-defined]
                "SELECT DISTINCT domain FROM recipient_allowlist WHERE source!='inbound_thread' AND domain!=''"
            )
        }
    except Exception as e:  # noqa: BLE001 - no table, no trust
        log.debug("known link domains unavailable: %s", e)
    return sorted(
        h for h in _link_hosts(written)
        if h not in known and url_check.registered_domain(h) not in known
    )


def _own_subject(subject: str, thread_id: str, store: object) -> str:
    """``subject``, or "" when it only repeats a subject of the thread being answered."""
    def bare(value: object) -> str:
        words = " ".join(str(value or "")[:2000].split())
        while (rest := re.sub(r"^(?:re|fwd?|aw|wg)\s?:\s?", "", words, flags=re.I)) != words:
            words = rest
        return words

    try:
        seen = {bare(m["subject"]) for m in store.thread_messages(thread_id)}  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - unknown thread: check the subject
        seen = set()
    return "" if bare(subject) in seen else subject


def score_injection(text: str) -> float:
    """Prompt Guard 2 injection-risk score in [0, 1] (telemetry/routing only)."""
    return prompt_guard.score(text)


@dataclass
class GuardrailReport:
    """Combined output-guardrail verdict (spec §5).

    ``passed`` is the AND of every hard gate. ``flags`` records which guards
    fired plus their scores/details, persisted to ``drafts.guardrail_flags``.
    """

    passed: bool
    flags: dict = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)


def run_output_guardrails(
    draft: object,
    context: dict | None,
    store: object,
    settings: object,
    bridge: object | None = None,
) -> GuardrailReport:
    """Run ALL output guards on a draft and return a combined verdict.

    Runs: detect-secrets, Presidio PII, llm-guard
    (Secrets/Sensitive/MaliciousURLs/Toxicity), URL allowlist, cross-thread
    leak, and Invariant LocalPolicy. Called by the agent graph before enqueue
    AND by the UI after an edit (§5).

    ``draft`` may be a dataclass/row-like object or a dict with at least
    ``recipient``, ``body`` and ``thread_id``. ``context`` is forwarded to the
    LocalPolicy engine (may carry ``thread_participants``,
    ``last_untrusted_fetch_ts``, ``secrets_found``, ``pii_found``, ``urls``).
    ``model_text`` = the part a model wrote (no signature); links in it are held to
    a stricter rule, see :func:`_invented_links`.
    """
    context = dict(context or {})

    def _get(name: str, default: object = None) -> object:
        if isinstance(draft, dict):
            return draft.get(name, default)
        return getattr(draft, name, default)

    body = str(_get("body", "") or "")
    thread_id = str(_get("thread_id", "") or "")
    # The subject goes out too: a secret or a link must not pass by sitting there.
    own_subject = _own_subject(str(_get("subject", "") or ""), thread_id, store)
    text = f"{own_subject}\n{body}".strip()

    report = GuardrailReport(passed=True, flags={}, reasons=[])

    # --- 1. detect-secrets (independent of llm-guard) ---
    secrets_found = secrets_scan.scan(text)
    report.flags["secrets"] = secrets_found
    if secrets_found:
        report.passed = False
        report.reasons.append(f"secrets in draft: {', '.join(secrets_found)}")

    # --- 2. Presidio PII (honour configured block categories) ---
    block_cats = list(getattr(settings, "pii_block_categories", []) or []) or None
    pii_found = presidio.detect_pii(text, block_cats)
    report.flags["pii"] = pii_found
    if pii_found:
        report.passed = False
        report.reasons.append(f"blocked PII in draft: {', '.join(pii_found)}")

    # --- 3. llm-guard output scanners ---
    gr = guardrails.scan_output(text)
    report.flags["llm_guard"] = gr.flags
    if not gr.passed:
        report.passed = False
        report.reasons.extend(gr.reasons)

    # --- 4. URL allowlist (reject IPs/punycode/non-http(s), strip trackers) ---
    targets = context.get("urls")
    if targets is None:
        targets = _extract_urls(text)
    allow_domains = {d.lower() for d in getattr(settings, "link_allowlist_domains", set()) or set()}
    try:
        allow_domains |= {d.lower() for d in store.allowlisted_domains()}  # type: ignore[attr-defined]
    except Exception:
        pass
    ur = url_check.check_urls(list(targets), allow_domains)
    report.flags["urls"] = {"blocked": ur.blocked, "stripped": ur.stripped}
    if not ur.passed:
        report.passed = False
        report.reasons.extend(f"url blocked: {b}" for b in ur.blocked)
    if context.get("model_text"):
        invented = _invented_links(f"{own_subject}\n{context['model_text']}", context, store, settings)
        if invented:
            report.passed = False
            report.flags["urls"]["invented"] = invented
            report.reasons.extend(f"url blocked: {h} (a link the model wrote to an unknown site)" for h in invented)

    # --- 5. cross-thread leak guard ---
    try:
        ctg = crossthread.CrossThreadGuard(store, settings)
        # Embedding-sim needs a vector; the (async) graph pre-computes it and
        # passes it via context['draft_embedding']. bridge is forwarded only as
        # a sync-embed fallback (async embedders are ignored inside check()).
        ct = ctg.check(
            body, thread_id, bridge=bridge,
            draft_embedding=(context or {}).get("draft_embedding"),
            site_id=(context or {}).get("site_id"),
        )
        report.flags["crossthread"] = {
            "leaked_thread_ids": ct.leaked_thread_ids,
            "ngrams": ct.leaked_ngrams,
            "compared": ct.compared,
            **ct.flags,
        }
        if not ct.passed:
            report.passed = False
            report.reasons.extend(ct.reasons)
    except Exception as e:  # never let a guard crash the gate open silently
        log.warning("cross-thread guard error (treated as fail): %s", e)
        report.passed = False
        report.reasons.append(f"cross-thread guard error: {e}")

    # --- 6. Invariant LocalPolicy (hard flow rules a-d) ---
    # Feed the scans we already ran so rule (d) is consistent and cheap.
    context.setdefault("secrets_found", secrets_found)
    context.setdefault("pii_found", pii_found)
    pe = invariant_policy.PolicyEngine(store, settings)
    pr = pe.evaluate(draft, context)
    report.flags["policy"] = {"violations": pr.violations, "rules": pr.rules_checked}
    if not pr.passed:
        report.passed = False
        report.reasons.extend(pr.violations)

    # --- telemetry: injection score on the draft (routing only, not a gate) ---
    report.flags["injection_score"] = prompt_guard.score(body)

    return report


# Convenience re-export so callers can install log redaction up front.
install_redaction = logging_filter.install_redaction
