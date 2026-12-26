"""Model passes for needs labels and one-line summaries, built to cost little.

* Rules label every mail first (:mod:`mailforge.triage.needs`); only mail whose
  rule label is a guess is ever sent to a model, and a mail is asked about at
  most :data:`needs.MAX_ASKS` times, answered or not. A mail that already has a
  model, agent or personal label is never asked again.
* Labels keep a small batch (up to :data:`BATCH` mails in one request), except
  that a ``junk`` label from a request about more than one mail is asked again
  alone before it is stored. Summaries travel one mail per request.
* Each feature has a daily cap on requests (``[ai.features] needs_daily_cap`` /
  ``summaries_daily_cap``). At the cap the rules carry on alone until tomorrow
  and the inbox says so quietly (:func:`cap_notices`).
* Only mail whose screening status allows an AI to read it is sent (``UNSCREENED``
  or ``CONTENT``; anything held, spam or questionable is not), and never quarantined
  mail. ``UNSCREENED`` mail goes to a model server of your own only: a hosted or
  platform backend waits until screening has run. The candidate query and the
  prompt builder both refuse the rest.
* Summaries are off unless ``[ai.features] summaries = true``; junk and mail
  that already has an extracted fact line are not summarised.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from ..llm.frames import defang
from . import needs as N

log = logging.getLogger(__name__)

BATCH = 8
SUMMARY_BATCH = 1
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


_CAP_FIELDS = {"needs": ("needs_daily_cap", 100), "summaries": ("summaries_daily_cap", 100),
               "arrival": ("arrival_daily_cap", 300), "learning": ("learning_daily_cap", 2)}


def cap_for(settings: Any, feature: str) -> int:
    name, default = _CAP_FIELDS[feature]
    return int(getattr(_features(settings), name, default))


def is_remote(settings: Any) -> bool:
    """True when the chosen level sends mail text off the machine (hosted or platform)."""
    from ..ai.registry import effective_ai

    return str(getattr(effective_ai(settings), "backend", "")) in ("hosted", "platform")


def spend_arrival_call(store: Any, settings: Any, *, leaves: bool = False) -> bool:
    """Ask for one model call while handling arriving mail. A model server of your own is
    always allowed and never counted; a hosted or platform call is counted, and refused
    once the day's ``arrival_daily_cap`` is used up. ``leaves`` = this one call goes to
    another machine although the level is local (the heavy-lift endpoint)."""
    if not leaves and not is_remote(settings):
        return True
    if cap_reached(store, settings, "arrival"):
        return False
    store.note_ai_calls("arrival", 1)
    return True


def cap_reached(store: Any, settings: Any, feature: str) -> bool:
    return store.ai_calls_today(feature) >= cap_for(settings, feature)


def cap_notices(store: Any, settings: Any) -> list[str]:
    """Quiet one-liners for the inbox when a daily cap has been reached."""
    out = []
    f = _features(settings)
    if is_remote(settings) and cap_reached(store, settings, "arrival"):
        out.append("Today's AI limit for new-mail handling is reached: new mail is labelled by rules "
                   "and drafts wait until tomorrow.")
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
            "excerpt": defang(" ".join(str(r["sanitized_text"] or "").split())[:EXCERPT_CHARS]),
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
    chain = chain or await asyncio.to_thread(_resolve, settings)  # it may wait for the password store
    if chain is None or chain.primary.level == "none":
        return PassResult("off")
    if chain.primary.level in ("hosted", "platform"):
        rows = store.needs_candidates(BATCH, allow_unscreened=_features(settings).hosted_unscreened)
        if not rows:
            return PassResult("idle")
    result, requests = await _run(store, settings, chain, "needs", "needs", rows)
    ids = [int(r["id"]) for r in rows]
    if not result.ok:
        if result.reason == "invalid":
            store.bump_asks("needs_asks", ids)
        return PassResult(_status(result), asked=len(ids), requests=requests)
    batch = len(ids) > 1
    labelled = 0
    junk_again: list[int] = []
    for item in result.data.get("items", []):
        mid = int(item["id"])
        if mid not in ids or float(item["confidence"]) < 0.5:
            continue  # unanswered or too unsure: the rule label stays
        if batch and item["label"] == "junk":
            # One hostile mail in the batch must not put "junk" on the others:
            # ask about this mail alone before storing that label.
            if mid not in junk_again:
                junk_again.append(mid)
            continue
        why = (str(item.get("reason") or "") or "model answer")[:160]
        if store.set_needs(mid, item["label"], float(item["confidence"]), "model", why, commit=False):
            labelled += 1
    store.conn.commit()
    store.bump_asks("needs_asks", ids)
    _audit(store, "needs", result.model or result.backend, len(ids))
    by_id = {int(r["id"]): r for r in rows}
    for mid in junk_again:
        if cap_reached(store, settings, "needs"):
            break  # at the cap the rule's label stays
        row = by_id.get(mid)
        if row is None:
            continue
        single, single_requests = await _run(store, settings, chain, "needs", "needs", [row])
        requests += single_requests
        if single.ok or single.reason == "invalid":
            store.bump_asks("needs_asks", [mid])
        if not single.ok:
            if single.reason == "invalid":
                continue
            # busy, plan limit and the like: no point in asking about the rest now
            store.conn.commit()
            return PassResult(_status(single), asked=len(ids), labelled=labelled, requests=requests)
        _audit(store, "needs", single.model or single.backend, 1)
        for item in single.data.get("items", []):
            if int(item["id"]) != mid or float(item["confidence"]) < 0.5:
                continue
            why = (str(item.get("reason") or "") or "model answer")[:160]
            if store.set_needs(mid, item["label"], float(item["confidence"]), "model", why, commit=False):
                labelled += 1
        store.conn.commit()
    return PassResult("done", asked=len(ids), labelled=labelled, requests=requests)


async def run_summary_pass(store: Any, settings: Any, chain: Any = None) -> PassResult:
    """The same for one-line summaries (off unless switched on)."""
    if not getattr(_features(settings), "summaries", False):
        return PassResult("off")
    if cap_reached(store, settings, "summaries"):
        return PassResult("cap")
    rows = store.summary_candidates(SUMMARY_BATCH)
    if not rows:
        return PassResult("idle")
    chain = chain or await asyncio.to_thread(_resolve, settings)  # it may wait for the password store
    if chain is None or chain.primary.level == "none":
        return PassResult("off")
    if chain.primary.level in ("hosted", "platform"):
        rows = store.summary_candidates(
            SUMMARY_BATCH, allow_unscreened=_features(settings).hosted_unscreened)
        if not rows:
            return PassResult("idle")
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
            while store.retag_outdated():  # after an upgrade changed the rules: batch by batch
                await asyncio.sleep(0.05)
            N.backfill_all(store)
            results = [await run_needs_pass(store, settings), await run_summary_pass(store, settings)]
            try:
                from ..drafting import learn_model

                await learn_model.run_learning_pass(store, settings)
            except Exception:  # noqa: BLE001 - learning is a nicety; the loop goes on
                log.exception("Model-assisted learning pass failed")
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
