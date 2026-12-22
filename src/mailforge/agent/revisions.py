"""Human-feedback draft revision service; proposes text and never sends mail."""

from __future__ import annotations

import json
from typing import Any

from ..ai.registry import hosted_may_read
from ..security import run_output_guardrails
from ..security.inbound_screening import ai_may_read, sender_domain
from ..triage.needs_ai import is_remote
from . import worker


_REVISABLE = {"PENDING", "BLOCKED", "DEFERRED_NO_LLM"}


async def _is_up(bridge) -> bool:
    """Non-blocking LM Studio probe: the sync ``is_up()`` is a 5 s HTTP call
    and these run inside the UI's event loop."""
    fn = getattr(bridge, "is_up_async", None)
    if fn is not None:
        return bool(await fn())
    import asyncio

    return bool(await asyncio.to_thread(bridge.is_up))


async def revise_draft(
    store: Any,
    settings: Any,
    bridge: Any,
    draft_id: int,
    feedback: str,
    *,
    site_id: str,
    revised_by: str | None = None,
) -> dict[str, Any]:
    """``revised_by`` set = an agent or bridge caller is rewriting the draft: the
    rewrite is marked (``guardrail_flags.revised_by``) and is discarded when the
    owner opened or edited the draft while the model was working."""
    draft = store.get_draft_for_site(int(draft_id), site_id)
    if draft is None:
        raise ValueError("draft not found for site")
    if draft["message_id"] is None:
        raise ValueError("AI revision requires an inbound-message draft")
    if store.is_quarantined(int(draft["message_id"])):
        raise ValueError(
            "source message is quarantined — release it in the local UI first"
        )
    source = store.get_message(int(draft["message_id"]))
    from .. import privacy

    if privacy.draft_private(store, draft):
        raise ValueError("this mail is private to the owner, so no model may read it")
    if source is not None and not ai_may_read(source["screening_status"]):
        raise ValueError(
            "source message is withheld by inbound screening — mark it content-related first"
        )
    if source is not None and is_remote(settings) and not hosted_may_read(settings, source["screening_status"]):
        raise ValueError(
            "the model is a hosted service and the owner did not open ordinary mail to it (Settings, AI)"
        )
    if draft["state"] not in _REVISABLE:
        raise ValueError(
            f"draft state {draft['state']} is immutable"
            if draft["state"] != "DRAFT"
            else "the owner has already edited this reply, so an agent cannot rewrite it"
        )
    feedback = str(feedback or "").strip()
    if not feedback:
        raise ValueError("feedback is required")
    if len(feedback) > 10_000:
        raise ValueError("feedback is too long")
    if bridge is None or not await _is_up(bridge):
        raise RuntimeError("model is unavailable")

    store.create_ai_revision(
        draft_id, feedback=feedback, body=draft["body"] or "", model_used="user", role="user"
    )
    from ..rag.retriever import retrieve

    context = await retrieve(
        store,
        bridge,
        query=f"{draft['subject'] or ''} {feedback}",
        k=5,
        site_id=site_id,
        reference_only=True,
    )
    allowed = source is None or hosted_may_read(settings, source["screening_status"])
    proposed = await worker.revise_reply(
        bridge,
        draft["subject"] or "",
        draft["body"] or "",
        feedback,
        context,
        draft["recipient"],
        site_id=site_id,
        site_rule=getattr(settings, "site_guidance", lambda _s: None)(site_id),
        heavy=allowed or not getattr(bridge, "heavy_leaves_machine", False),
    )
    body = (proposed.body or "").strip()
    if not body:
        raise RuntimeError("model returned an empty revision")
    subject = proposed.subject or draft["subject"] or ""
    thread = store.thread_messages(draft["thread_id"])
    participants: set[str] = set()
    # The source mail's own people count even when the draft sits on another
    # thread id (the UI's working draft falls back to ``message:<id>``).
    for message in [*thread, *([source] if source is not None else [])]:
        for column in ("from_addr", "to_addrs", "cc_addrs"):
            participants.update(
                a.strip().lower()
                for a in str(message[column] or "").split(",")
                if a.strip()
            )
    report = run_output_guardrails(
        {
            "recipient": draft["recipient"],
            "subject": subject,
            "body": body,
            "thread_id": draft["thread_id"],
        },
        {
            "thread_participants": participants, "site_id": site_id,
            "model_text": body,
            # Links the draft already had, or that the feedback asked for, are not new.
            "known_text": f"{draft['body'] or ''}\n{feedback}",
            "own_domains": {sender_domain(draft["sender_addr"])},
        },
        store,
        settings.security,
        bridge,
    )
    state = "PENDING" if report.passed else "BLOCKED"
    flags = {**report.flags, "reasons": report.reasons, "revision": True}
    try:
        old_flags = json.loads(draft["guardrail_flags"] or "{}")
    except ValueError:
        old_flags = {}
    if isinstance(old_flags, dict):  # ownership survives a revision
        for key in ("agent_written", "author"):
            if key in old_flags:
                flags[key] = old_flags[key]
    if revised_by:
        flags["revised_by"] = str(revised_by)[:80]
    # Compare-and-swap: the owner may have sent, rejected or edited this draft
    # while the model was thinking. Never resurrect or clobber it.
    if not store.update_draft_state(
        draft_id, state, expect_states=_REVISABLE, body=body, subject=subject,
        guardrail_flags=flags, expect_body=draft["body"] or "",
        expect_unopened=bool(revised_by),
    ):
        raise ValueError("the draft changed while the model was revising it; revision discarded")
    store.create_ai_revision(
        draft_id,
        feedback=feedback,
        body=body,
        model_used=getattr(bridge, "model_id", settings.llm.chat_model),
        role="assistant",
    )
    from ..drafting.offers import record_offer

    record_offer(store, settings, draft_id=int(draft_id), source="model", body=body,
                 backend=str(getattr(getattr(settings, "ai", None), "backend", "") or ""),
                 model=str(getattr(bridge, "model_id", "") or ""))
    return {
        "draft_id": int(draft_id),
        "state": state,
        "subject": subject,
        # A guardrail-failing body is never echoed back to the caller — it may
        # contain the very secrets/PII the guard just flagged. Humans can still
        # inspect the BLOCKED draft in the local UI.
        "body": body if report.passed else "",
        "guardrail_passed": bool(report.passed),
        "guardrail_reasons": report.reasons,
    }
