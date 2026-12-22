"""Planner LLM (build spec §5, Plan-Then-Execute).

The planner sees ONLY the user's policy and SYMBOLIC references about the
message (sender domain, link count, attachment flag, whether the thread is
known). It NEVER sees raw email text. Its job is to FIX the plan — the choice
of actions — *before* any content is examined. Tool/worker outputs may later
affect draft *content*, never the *choice of actions* (the Plan-Then-Execute
invariant). This bounds prompt-injection: even a fully attacker-controlled
email cannot change what the agent decides to do.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from ..llm.frames import plain_domain
from ..llm.prompts import load
from .tools import ALLOWED_TOOLS

log = logging.getLogger(__name__)


@dataclass
class SymbolicRefs:
    """Non-content facts the planner is allowed to see."""

    sender_domain: str
    thread_known: bool
    link_count: int
    has_attachments: bool
    category_hint: str | None = None  # may be filled post-classify, never raw text


async def _is_up(bridge) -> bool:
    """Non-blocking LM Studio probe: the sync ``is_up()`` is a 5 s HTTP call
    and these run inside the UI's event loop."""
    fn = getattr(bridge, "is_up_async", None)
    if fn is not None:
        return bool(await fn())
    import asyncio

    return bool(await asyncio.to_thread(bridge.is_up))


@dataclass
class Plan:
    allowed_actions: list[str]
    should_draft: bool
    notes: str = ""
    decided_by: str = "policy"
    raw: dict = field(default_factory=dict)


# Categories that, per default policy, warrant a drafted reply. The planner can
# tighten this with user policy but the action set is always a subset of
# ALLOWED_TOOLS — the planner can never expand capabilities.
_REPLYABLE = {"RESPOND", "MEETING"}


def _policy_summary(security, style) -> str:
    return (
        f"tone={getattr(style, 'tone', 'professional')}; "
        f"require_human_approval={getattr(security, 'require_human_approval', True)}; "
        f"allowlist_domains={sorted(getattr(security, 'recipient_allowlist_domains', set()))}; "
        f"block_domains={sorted(getattr(security, 'recipient_block_domains', set()))}"
    )


async def freeze_plan(bridge, refs: SymbolicRefs, settings) -> Plan:
    """Produce a fixed plan from policy + symbolic refs ONLY.

    The plan is deterministic by default; the LLM is consulted only to make a
    policy-level go/no-go on drafting, and its answer is clamped to the allowed
    action catalog. If the bridge is down we fall back to a pure-policy plan.
    """
    security = getattr(settings, "security", settings)
    style = getattr(settings, "style", None)

    sender_blocked = refs.sender_domain.lower() in {
        d.lower() for d in getattr(security, "recipient_block_domains", set())
    }
    # Default policy decision (content-independent).
    should_draft = (not sender_blocked) and (
        refs.category_hint is None or refs.category_hint in _REPLYABLE
    )

    plan = Plan(
        allowed_actions=sorted(ALLOWED_TOOLS),
        should_draft=should_draft,
        notes=(
            f"sender_domain={refs.sender_domain}, thread_known={refs.thread_known}, "
            f"links={refs.link_count}, attachments={refs.has_attachments}, "
            f"blocked={sender_blocked}"
        ),
        decided_by="policy",
    )

    if bridge is None or not await _is_up(bridge):
        return plan

    # Optional LLM refinement — policy + symbolic refs only, no raw content.
    try:
        system = load("system_planner")
        user = (
            f"USER POLICY:\n{_policy_summary(security, style)}\n\n"
            f"SYMBOLIC MESSAGE FACTS (no content):\n"
            f"- sender_domain: {plain_domain(refs.sender_domain)}\n"
            f"- thread_known: {refs.thread_known}\n"
            f"- link_count: {refs.link_count}\n"
            f"- has_attachments: {refs.has_attachments}\n"
            f"- category_hint: {refs.category_hint}\n\n"
            "Decide ONLY whether a reply draft should be prepared. "
            'Respond with JSON: {"should_draft": true|false, "reason": "..."}'
        )
        schema = {
            "type": "object",
            "properties": {
                "should_draft": {"type": "boolean"},
                "reason": {"type": "string"},
            },
            "required": ["should_draft"],
            "additionalProperties": False,
        }
        out = await bridge.chat_structured(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            schema,
            schema_name="plan_decision",
        )
        if out and isinstance(out.get("should_draft"), bool):  # "false" is not a yes
            # Policy block always wins over an LLM "yes" (defence in depth).
            plan.should_draft = out["should_draft"] and not sender_blocked
            reason = str(out.get("reason") or "")[:120]
            plan.notes += f" | llm_reason={reason}"
            plan.decided_by = "policy+llm"
            plan.raw = {"should_draft": out["should_draft"], "reason": reason}
    except Exception as e:
        # Any planner failure → keep the conservative policy plan.
        log.warning("planner LLM refinement failed; keeping policy plan: %s", e)

    return plan
