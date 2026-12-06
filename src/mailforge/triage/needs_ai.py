"""Model passes for needs labels and one-line summaries, built to cost little.

* Rules label every mail first (:mod:`mailforge.triage.needs`); only mail whose
  rule label is a guess is ever sent to a model, and a mail is asked about at
  most :data:`needs.MAX_ASKS` times, answered or not. A mail that already has a
  model, agent or personal label is never asked again.
* Up to :data:`BATCH` mails travel in one request.
* Each feature has a daily cap on requests (``[ai.features] needs_daily_cap`` /
  ``summaries_daily_cap``). At the cap the rules carry on alone until tomorrow
  and the inbox says so quietly (:func:`cap_notices`).
* Held, quarantined and unscreened mail is never sent (the candidate query and
  the prompt builder both refuse it).
* Summaries are off unless ``[ai.features] summaries = true``; junk and mail
  that already has an extracted fact line are not summarised.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from ..mail.normalize import neutralize_delimiters
from . import needs as N

log = logging.getLogger(__name__)

BATCH = 8
EXCERPT_CHARS = 500
POLL_S = 120
CAP_POLL_S = 900


@dataclass
class PassResult:
    #: off | idle | cap | done | busy | failed
    status: str
    asked: int = 0
    labelled: int = 0
    requests: int = 0


def _features(settings: Any) -> Any:
    from ..ai.registry import effective_ai

    return effective_ai(settings).features


def cap_for(settings: Any, feature: str) -> int:
    f = _features(settings)
    return int(getattr(f, "needs_daily_cap" if feature == "needs" else "summaries_daily_cap", 100))


def cap_reached(store: Any, settings: Any, feature: str) -> bool:
    return store.ai_calls_today(feature) >= cap_for(settings, feature)


def cap_notices(store: Any, settings: Any) -> list[str]:
    """Quiet one-liners for the inbox when a daily cap has been reached."""
    out = []
    f = _features(settings)
    if getattr(f, "needs", False) and cap_reached(store, settings, "needs") and store.needs_candidates(1):
        out.append("Today's AI limit for 'what it needs' is reached: the rules label the rest until tomorrow.")
    if getattr(f, "summaries", False) and cap_reached(store, settings, "summaries") and store.summary_candidates(1):
        out.append("Today's AI limit for summaries is reached: rows show the fact or first sentence until tomorrow.")
    return out


def _items(store: Any, rows: list[Any]) -> list[dict[str, Any]]:
    out = []
    for r in rows:
        names = [str(a["filename"] or "") for a in store.conn.execute(
            "SELECT filename FROM attachments WHERE message_id=?", (int(r["id"]),))]
        out.append({
            "id": int(r["id"]),
            "from": r["from_addr"],
            "subject": r["subject"],
            "attachments": names[:10],
            "excerpt": neutralize_delimiters(" ".join(str(r["sanitized_text"] or "").split())[:EXCERPT_CHARS]),
            "screening_status": r["screening_status"],
            "quarantined": bool(r["quarantined"]),
        })
    return out


def _audit(store: Any, node: str, model: str, count: int) -> None:
    try:
        from ..audit.log import AuditLog

        AuditLog(store).llm_call({"node": node, "model": model, "mails": int(count)})
    except Exception:  # noqa: BLE001
        log.debug("%s audit failed", node, exc_info=True)


def _worth_counting(reason: str) -> bool:
    """A request that reached a model and got an answer (valid or not) is counted;
    one that never left (down, no key, plan spent, busy) is not."""
    return reason in ("ok", "invalid")


async def _run(store: Any, settings: Any, chain: Any, feature: str, task: str, rows: list[Any]) -> tuple[Any, int]:
    result = await chain.run_task(task, {"items": _items(store, rows)})
    requests = max(int(result.calls or 0), 1) if _worth_counting(result.reason) else 0
    if requests:
        store.note_ai_calls(feature, requests)
    return result, requests


def _status(result: Any) -> str:
    if result.reason in ("busy", "plan_limit", "refused"):
        return "busy"
    return "failed"


async def run_needs_pass(store: Any, settings: Any, chain: Any = None) -> PassResult:
    """Ask a model about one batch of unsure mail. No request at all unless
    there is unsure mail, the feature is on, a backend exists and the cap allows."""
    if not getattr(_features(settings), "needs", False):
        return PassResult("off")
    if cap_reached(store, settings, "needs"):
        return PassResult("cap")
    rows = store.needs_candidates(BATCH)
    if not rows:
        return PassResult("idle")
    chain = chain or _resolve(settings)
    if chain is None or chain.primary.level == "none":
        return PassResult("off")
    result, requests = await _run(store, settings, chain, "needs", "needs", rows)
    ids = [int(r["id"]) for r in rows]
    if not result.ok:
        if result.reason == "invalid":
            store.bump_asks("needs_asks", ids)
        return PassResult(_status(result), asked=len(ids), requests=requests)
    labelled = 0
    for item in result.data.get("items", []):
        mid = int(item["id"])
        if mid not in ids or float(item["confidence"]) < 0.5:
            continue  # unanswered or too unsure: the rule label stays
        why = (str(item.get("reason") or "") or "model answer")[:160]
        if store.set_needs(mid, item["label"], float(item["confidence"]), "model", why, commit=False):
            labelled += 1
    store.conn.commit()
    store.bump_asks("needs_asks", ids)
    _audit(store, "needs", result.model or result.backend, len(ids))
    return PassResult("done", asked=len(ids), labelled=labelled, requests=requests)


async def run_summary_pass(store: Any, settings: Any, chain: Any = None) -> PassResult:
    """The same for one-line summaries (off unless switched on)."""
    if not getattr(_features(settings), "summaries", False):
        return PassResult("off")
    if cap_reached(store, settings, "summaries"):
        return PassResult("cap")
    rows = store.summary_candidates(BATCH)
    if not rows:
        return PassResult("idle")
    chain = chain or _resolve(settings)
    if chain is None or chain.primary.level == "none":
        return PassResult("off")
    result, requests = await _run(store, settings, chain, "summaries", "summary", rows)
    ids = [int(r["id"]) for r in rows]
    if not result.ok:
        if result.reason == "invalid":
            store.bump_asks("summary_asks", ids)
        return PassResult(_status(result), asked=len(ids), requests=requests)
    labelled = 0
    for item in result.data.get("items", []):
        if int(item["id"]) in ids and N.clean_line(item.get("summary") or ""):
            store.set_summary(int(item["id"]), item["summary"])
            labelled += 1
    store.bump_asks("summary_asks", ids)
    _audit(store, "summary", result.model or result.backend, len(ids))
    return PassResult("done", asked=len(ids), labelled=labelled, requests=requests)


def _resolve(settings: Any) -> Any:
    from ..ai.registry import resolve

    try:
        return resolve(settings)
    except Exception:  # noqa: BLE001
        log.exception("AI backend could not be built")
        return None


async def run_forever(store: Any, settings: Any, stop_event: Any) -> None:
    """Background loop started by ``runtime.run_serve``: labels new mail by rule
    (no model), then asks a model about the unsure rest, gently."""
    await asyncio.sleep(45)
    delay = POLL_S
    while not stop_event.is_set():
        try:
            N.backfill_rule_needs(store)
            results = [await run_needs_pass(store, settings), await run_summary_pass(store, settings)]
            states = {r.status for r in results}
            if "done" in states:
                delay = 5
            elif "busy" in states or "failed" in states:
                delay = min(3600, max(POLL_S, delay * 2))
            elif "cap" in states:
                delay = CAP_POLL_S
            else:
                delay = POLL_S
        except Exception:  # noqa: BLE001 - never end the loop
            log.exception("Needs pass failed")
            delay = POLL_S
        for _ in range(int(delay)):
            if stop_event.is_set():
                return
            await asyncio.sleep(1)
