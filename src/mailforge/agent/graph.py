"""Deterministic agent state machine (build spec §5).

LLM calls happen only at named nodes. The planner sees policy + symbolic refs
only; workers are quarantined (typed outputs, no tools). The graph never sends
mail — it only produces ``drafts`` rows in PENDING / BLOCKED / DEFERRED_NO_LLM.
The send path lives behind a human click in the UI.

Flow (per §5):
    fetch → (sanitize/normalize done at ingest) → spotlight_wrap
          → detect(PromptGuard score, telemetry only)
          → plan_freeze(planner; policy + symbolic refs only)
          → classify(worker → Category)
          → retrieve_context(thread-scoped)
          → draft(worker → body; recipient BOUND to thread participants)
          → output_guardrails → PASS:enqueue PENDING | FAIL:BLOCKED
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from typing import Any

from ..ai import health
from ..ai.registry import effective_ai, hosted_may_read
from ..audit.log import AuditLog
from ..config import Settings
from ..db.store import Store
from ..llm.frames import clip, defang, plain_domain
from ..mail.normalize import spotlight_wrap
from ..security import run_output_guardrails, score_injection
from ..security.inbound_screening import ai_may_read, sender_domain, spoofed_brand
from ..signatures import append_signature, signature_for
from ..triage import needs_ai
from . import tools, worker
from .planner import SymbolicRefs, freeze_plan

log = logging.getLogger(__name__)

# Categories that warrant a drafted reply.
_REPLYABLE = {"RESPOND", "MEETING"}
#: A deferred draft whose classification keeps failing is retried once a
#: minute; after this many failures it is retired for a human instead of
#: spending a rig LLM call every minute forever.
MAX_CLASSIFY_ATTEMPTS = 30
#: The same for a mail that classifies but never yields a draft body (a mail can
#: talk a model into an empty answer). Each round is three calls, so fewer rounds.
MAX_DRAFT_ATTEMPTS = 5
#: Rounds without any answer from the model service (days of them) before a mail is left alone.
MAX_DOWN_ATTEMPTS = 1000
#: Characters of one mail a prompt carries. The whole text was scored at ingest; a
#: longer prompt could push the system rules out of a small model's window.
MAX_PROMPT_CHARS = 24_000


async def _is_up(bridge) -> bool:
    """Non-blocking LM Studio probe: the sync ``is_up()`` is a 5 s HTTP call
    and these run inside the UI's event loop."""
    fn = getattr(bridge, "is_up_async", None)
    if fn is not None:
        return bool(await fn())
    import asyncio

    return bool(await asyncio.to_thread(bridge.is_up))


class AgentGraph:
    def __init__(self, store: Store, settings: Settings, bridge=None):
        self.store = store
        self.settings = settings
        self.bridge = bridge
        self.audit = AuditLog(store)

    # ----- recipient binding (§0.4) -----
    def _thread_participants(self, thread_id: str) -> set[str]:
        parts: set[str] = set()
        for m in self.store.thread_messages(thread_id):
            for col in ("from_addr", "to_addrs", "cc_addrs"):
                v = m[col]
                if v:
                    parts |= {a.strip().lower() for a in str(v).split(",") if a.strip()}
        return parts

    def _deferred_draft(self, message_id: int):
        try:
            existing = self.store.latest_draft_for_message(message_id)
        except Exception:  # noqa: BLE001
            return None
        if existing is not None and existing["state"] == "DEFERRED_NO_LLM":
            return existing
        return None

    def _spend(self, *, leaves: bool = False) -> bool:
        """One model call for arriving mail, counted against ``arrival_daily_cap`` when the
        backend is hosted or platform (a local model is never counted or refused)."""
        from ..triage import needs_ai

        try:
            return needs_ai.spend_arrival_call(self.store, self.settings, leaves=leaves)
        except Exception:  # noqa: BLE001 - a broken meter must not stop mail handling
            log.exception("Arrival call meter failed; allowing the call")
            return True

    def _capped(self) -> bool:
        from ..triage import needs_ai

        try:
            return needs_ai.is_remote(self.settings) and needs_ai.cap_reached(self.store, self.settings, "arrival")
        except Exception:  # noqa: BLE001
            return False

    def _defer_for_cap(self, message_id: int, msg: Any, thread_id: str, injection_risk: float | None = None) -> int | None:
        """The day's arrival cap is used up: leave the mail to the rules (it still lands,
        labelled, in New) and park it as deferred; the once-a-minute resume picks it up
        when the cap resets. No model is called and no draft is written."""
        existing = self._deferred_draft(message_id)
        if existing is not None:
            return int(existing["id"])
        recipient = self._bind_recipient(msg, thread_id) or (msg["from_addr"] or "")
        flags = {"reason": "arrival_cap"}
        if injection_risk is not None:
            flags["injection_risk"] = injection_risk
        did = tools.propose_draft(
            self.store, message_id, thread_id, recipient,
            subject=f"Re: {msg['subject'] or ''}", body="", state="DEFERRED_NO_LLM", guardrail_flags=flags,
        )
        log.info("Arrival AI limit reached — message %s left to the rules until tomorrow.", message_id)
        return did

    def _file_model_spam(self, message_id: int, msg: Any, rationale: str) -> None:
        """Move model-classified spam out of the Inbox into the spam view.

        Never overrides a human decision (screening_source USER). A sender the
        operator has written to before only becomes POTENTIAL_SPAM, so a model
        mistake on a known correspondent stays visible.
        """
        try:
            if str(msg["screening_source"] or "").upper() == "USER":
                return
            sender = str(msg["from_addr"] or "").strip().lower()
            known = bool(sender) and self.store.is_allowlisted(sender)
            status = "POTENTIAL_SPAM" if known else "SPAM"
            reason = " ".join(str(rationale or "").split())[:120]
            self.store.set_message_screening(
                message_id, status, f"model classified as spam: {reason}", source="LLM"
            )
            log.info("Message %s classified SPAM by the model — screened %s.", message_id, status)
        except Exception:  # noqa: BLE001 — classification already stored
            log.exception("Could not file model-classified spam for message %s", message_id)

    def _retire_deferred(self, message_id: int, reason: str) -> None:
        """Move a DEFERRED_NO_LLM draft out of the once-a-minute resume loop.

        Without this, every early return below left the draft deferred, and
        the resumer re-ran it (and its LLM calls / audit rows) every minute.
        """
        existing = self._deferred_draft(message_id)
        if existing is None:
            return
        self.store.update_draft_state(
            existing["id"], "REJECTED", expect_states=["DEFERRED_NO_LLM"],
            guardrail_flags={"reason": reason},
        )

    def _classify_attempts(self, message_id: int) -> int:
        return self._attempts(message_id)["classify_attempts"]

    def _attempts(self, message_id: int) -> dict[str, int]:
        """Failed rounds so far, kept in the deferred draft's flags."""
        none = {"classify_attempts": 0, "draft_attempts": 0, "down_attempts": 0}
        existing = self._deferred_draft(message_id)
        if existing is None:
            return none
        try:
            import json

            flags = json.loads(existing["guardrail_flags"] or "{}")
            return {
                "classify_attempts": int(
                    flags.get("classify_attempts", 1 if flags.get("reason") == "classify_failed" else 0)
                ),
                "draft_attempts": int(flags.get("draft_attempts", 0)),
                "down_attempts": int(flags.get("down_attempts", 0)),
            }
        except (TypeError, ValueError, AttributeError):
            return none

    @staticmethod
    def _count_down(so_far: dict[str, int]) -> dict[str, int]:
        """No answer at all (plan spent, rate limit, timeout) is the service's trouble, not
        this mail's: counted apart, with a far higher limit."""
        return {**so_far, "down_attempts": so_far["down_attempts"] + 1} if health.service_failed() else so_far

    def _style_block(self, message_id: int, recipient: str) -> str:
        """Learned style notes for this recipient, framed as data ("" when learning is off)."""
        from ..drafting import notes
        from ..drafting.offers import kind_of

        ctx = notes.draft_context(self.store, self.settings, recipient=recipient,
                                  kind=kind_of(self.store, message_id, recipient))
        return notes.prompt_block(ctx)

    def _record_offer(self, draft_id: int | None, body: str) -> None:
        from ..drafting.offers import record_offer

        record_offer(self.store, self.settings, draft_id=draft_id, source="model", body=body,
                     backend=str(getattr(getattr(self.settings, "ai", None), "backend", "") or ""))

    def _mailbox_signature(self, message_id: int) -> str:
        """Signature of the mailbox that received the message (else the shared one)."""
        username = ""
        try:
            account = self.store.get_account_for_message(message_id)
            username = str(account["username"] or "") if account is not None else ""
        except Exception as e:  # noqa: BLE001
            log.debug("mailbox signature lookup failed: %s", e)
        return signature_for(self.settings, username, reply=True)

    def _bind_recipient(self, msg, thread_id: str) -> str | None:
        """A draft recipient MUST come from thread participants / contacts /
        allowlist (§0.4). Default reply target is the inbound sender; we accept
        it only if it is a bound participant or allowlisted."""
        candidate = (msg["from_addr"] or "").strip().lower()
        if not candidate:
            return None
        participants = self._thread_participants(thread_id)
        if candidate in participants:
            # Persist the exact observed sender. This satisfies the downstream
            # domain policy without weakening recipient binding: unrelated
            # addresses at the same domain still fail rule (a). This does NOT
            # make the address "known": the pre-send first-contact warning
            # reads our sent history, not the allowlist.
            if not self.store.is_allowlisted(candidate):
                self.store.record_allowlist(candidate, source="inbound_thread")
            return candidate
        if self.store.is_allowlisted(candidate):
            return candidate
        return None

    async def process_message(self, message_id: int) -> int | None:
        """Run the full graph for one ingested message. Returns the draft id
        (or None if no draft was produced)."""
        msg = self.store.get_message(message_id)
        if msg is None:
            return None
        if not self.store.message_is_live(message_id):
            log.info("Message %s is trashed/archived/purged — no AI work.", message_id)
            return None
        account = self.store.get_account_for_message(message_id)
        if account is None or account["site_id"] not in self.settings.sites:
            log.error("Message %s has no valid site-bound source account; refusing AI work.", message_id)
            return None

        # --- quarantine gate: contained mail never reaches any LLM ---
        try:
            quarantined = bool(msg["quarantined"])
        except (IndexError, KeyError):
            quarantined = False
        if int(msg["owner_private"] or 0):
            log.info("Message %s is private to the owner: no model reads it.", message_id)
            self._retire_deferred(message_id, "owner_private")
            return None
        if quarantined:
            self.audit.block(
                {"reason": "quarantined", "detail": str(msg["quarantine_reason"] or "")},
                subject_table="messages", subject_id=message_id,
            )
            log.warning(
                "Message %s is QUARANTINED — refusing all AI work until a human "
                "releases it in the UI.", message_id,
            )
            self._retire_deferred(message_id, "quarantined")
            return None

        # Cynical site screening is a policy gate, separate from prompt-
        # injection quarantine. Questionable/spam mail remains available only
        # to the operator's sanitized local reader until it is marked content-related.
        screening_status = str(msg["screening_status"] or "UNSCREENED").upper()
        if not ai_may_read(screening_status):
            self.audit.block(
                {
                    "reason": "inbound_screening",
                    "status": screening_status,
                    "detail": str(msg["screening_reason"] or "")[:300],
                },
                subject_table="messages", subject_id=message_id,
            )
            log.info(
                "Message %s screened %s — refusing AI work until human review.",
                message_id, screening_status,
            )
            self._retire_deferred(message_id, f"screened_{screening_status.lower()}")
            return None

        ai = effective_ai(self.settings)
        if needs_ai.is_remote(self.settings) and not hosted_may_read(self.settings, screening_status):
            log.info("Message %s was not screened as content: the rules handle it, no hosted model "
                     "reads it (Settings, AI).", message_id)
            self._retire_deferred(message_id, "not_for_hosted")
            return None

        site_id = account["site_id"]
        thread_id = msg["thread_id"]
        text = msg["sanitized_text"] or ""

        # --- the day's arrival cap (hosted/platform only): rules carry on alone ---
        if self._capped():
            return self._defer_for_cap(message_id, msg, thread_id)

        # --- spotlight wrap (untrusted content is DATA, never instructions) ---
        spotlighted = spotlight_wrap(defang(clip(text, MAX_PROMPT_CHARS)), str(message_id))

        # --- detect: Prompt Guard 2 score (telemetry/routing, NOT a gate) ---
        injection_risk = score_injection(text)
        self.audit.llm_call(
            {"node": "detect", "injection_risk": injection_risk},
            subject_table="messages", subject_id=message_id,
        )

        # --- LLM down? defer, never lose mail (§5) ---
        if self.bridge is None or not await _is_up(self.bridge):
            recipient = self._bind_recipient(msg, thread_id) or (msg["from_addr"] or "")
            did = tools.propose_draft(
                self.store, message_id, thread_id, recipient,
                subject=f"Re: {msg['subject'] or ''}", body="",
                state="DEFERRED_NO_LLM",
                guardrail_flags={"injection_risk": injection_risk, **self._attempts(message_id)},
            )
            self.audit.record("agent", "block", "drafts", did, {"reason": "DEFERRED_NO_LLM"})
            log.info("LM Studio down — message %s deferred (draft %s).", message_id, did)
            return did

        # --- plan_freeze: planner sees policy + symbolic refs ONLY ---
        refs = SymbolicRefs(
            sender_domain=(msg["from_addr"] or "@").split("@")[-1].lower(),
            thread_known=len(self.store.thread_messages(thread_id)) > 1,
            link_count=msg["link_count"] or 0,
            has_attachments=bool(msg["has_attachments"]),
        )
        plan = None  # no plan, no draft: only the category is asked for
        if ai.features.auto_drafts:
            if not self._spend():
                return self._defer_for_cap(message_id, msg, thread_id, injection_risk)
            plan = await freeze_plan(self.bridge, refs, self.settings)
            self.audit.llm_call(
                {"node": "plan_freeze", **asdict(plan)},
                subject_table="messages", subject_id=message_id,
            )

        # --- classify (quarantined worker → typed Category) ---
        # A boolean only: the display name itself is attacker text and stays
        # out of the symbolic metadata.
        brand_mismatch = bool(
            spoofed_brand(
                str(msg["from_name"] or ""), refs.sender_domain,
                getattr(self.settings.security, "impersonated_brands", None),
            )
        )
        meta = (
            f"sender_domain={plain_domain(refs.sender_domain)}; links={refs.link_count}; "
            f"attachments={refs.has_attachments}; injection_risk={injection_risk:.2f}; "
            f"display_name_brand_mismatch={brand_mismatch}"
        )
        if not self._spend():
            return self._defer_for_cap(message_id, msg, thread_id, injection_risk)
        try:
            classification = await worker.classify(
                self.bridge,
                spotlighted,
                meta,
                triage_rule=self.settings.site_triage_guidance(site_id),
            )
            category = (
                classification.category.value
                if hasattr(classification.category, "value")
                else str(classification.category)
            )
            priority, rationale = classification.priority, classification.rationale
        except Exception as e:
            # Weak/unavailable model returned unparseable output. Defer rather
            # than guess — no mail is lost and no draft is fabricated.
            log.warning("Classification failed for message %s: %s — deferring.", message_id, e)
            self.audit.error(
                {"node": "classify", "error": str(e)[:200]},
                subject_table="messages", subject_id=message_id,
            )
            recipient = self._bind_recipient(msg, thread_id) or (msg["from_addr"] or "")
            so_far = self._attempts(message_id)
            so_far = self._count_down(so_far)
            attempts = so_far["classify_attempts"] + (0 if health.service_failed() else 1)
            if attempts >= MAX_CLASSIFY_ATTEMPTS or so_far["down_attempts"] >= MAX_DOWN_ATTEMPTS:
                log.error(
                    "Classification failed %d times for message %s — leaving it for a human.",
                    attempts, message_id,
                )
                self._retire_deferred(message_id, "classify_failed_repeatedly")
                return None
            did = tools.propose_draft(
                self.store, message_id, thread_id, recipient,
                subject=f"Re: {msg['subject'] or ''}", body="",
                state="DEFERRED_NO_LLM",
                guardrail_flags={
                    "injection_risk": injection_risk,
                    "reason": "classify_failed",
                    **so_far,
                    "classify_attempts": attempts,
                },
            )
            return did
        tools.propose_label(
            self.store, message_id,
            category=category, priority=priority,
            rationale=rationale, injection_risk=injection_risk,
            model_used=self.settings.llm.chat_model,
        )
        self.audit.tool_call(
            {"tool": "propose_label", "category": category},
            subject_table="messages", subject_id=message_id,
        )
        if str(category).upper() == "SPAM":
            self._file_model_spam(message_id, msg, rationale)

        # --- decide whether to draft (action choice fixed by plan, not content) ---
        should_draft = plan is not None and plan.should_draft
        if not should_draft or category not in _REPLYABLE:
            existing = self.store.latest_draft_for_message(message_id)
            if existing is not None and existing["state"] == "DEFERRED_NO_LLM":
                self.store.update_draft_state(
                    existing["id"],
                    "REJECTED",
                    expect_states=["DEFERRED_NO_LLM"],
                    guardrail_flags={"reason": "classification_no_reply" if plan is not None else "auto_drafts_off",
                                     "category": category},
                )
            log.info("Message %s classified %s — no draft (plan=%s).", message_id, category, should_draft)
            return None

        # --- recipient binding (§0.4) ---
        recipient = self._bind_recipient(msg, thread_id)
        if not recipient:
            log.warning("Message %s has no bindable recipient — skipping draft.", message_id)
            self._retire_deferred(message_id, "no_bindable_recipient")
            return None

        # --- retrieve thread-scoped context (§4/§5: same thread only) ---
        context_chunks: list[str] = []
        try:
            from ..rag.retriever import retrieve

            context_chunks = await retrieve(
                self.store, self.bridge, query=msg["subject"] or text[:200],
                k=5, thread_id=thread_id, site_id=site_id,
            )
        except Exception as e:
            log.info("Context retrieval skipped: %s", e)

        # --- draft (quarantined worker → body; recipient bound) ---
        # The heavy-lift endpoint is another machine: the same rule as a hosted model.
        far = bool(getattr(self.bridge, "heavy_leaves_machine", False))
        heavy = not far or hosted_may_read(self.settings, screening_status)
        if far and heavy and not needs_ai.is_remote(self.settings) and not self._spend(leaves=True):
            heavy = False  # the day's limit is used up: the chosen model writes it
        if not self._spend():
            return self._defer_for_cap(message_id, msg, thread_id, injection_risk)
        try:
            mailbox_sig = self._mailbox_signature(message_id)
            style_block = self._style_block(message_id, recipient)
            proposed = await worker.draft_reply(
                self.bridge,
                spotlighted,
                context_chunks,
                recipient,
                self.settings.style.model_copy(update={"signature": mailbox_sig}),
                site_id=site_id,
                site_rule=self.settings.site_guidance(site_id),
                style_block=style_block,
                heavy=heavy,
            )
            body = model_text = (proposed.body or "").strip()
            if body:
                body = append_signature(body, mailbox_sig)
            subject = proposed.subject or f"Re: {msg['subject'] or ''}"
        except Exception as e:
            log.warning("Draft generation failed for message %s: %s — deferring.", message_id, e)
            self.audit.error(
                {"node": "draft", "error": str(e)[:200]},
                subject_table="messages", subject_id=message_id,
            )
            body, subject = "", f"Re: {msg['subject'] or ''}"
        if not body:
            # Model produced no usable body — defer for the human rather than
            # enqueue an empty PENDING draft.
            so_far = self._attempts(message_id)
            so_far = self._count_down(so_far)
            attempts = so_far["draft_attempts"] + (0 if health.service_failed() else 1)
            if attempts >= MAX_DRAFT_ATTEMPTS or so_far["down_attempts"] >= MAX_DOWN_ATTEMPTS:
                log.error("No usable draft after %d tries for message %s — leaving it for a human.",
                          attempts, message_id)
                self._retire_deferred(message_id, "draft_failed_repeatedly")
                return None
            did = tools.propose_draft(
                self.store, message_id, thread_id, recipient, subject, "",
                state="DEFERRED_NO_LLM",
                guardrail_flags={"injection_risk": injection_risk, "reason": "empty_draft",
                                 **so_far, "draft_attempts": attempts},
            )
            log.info("Empty draft for message %s — deferred (draft %s).", message_id, did)
            return did
        self.audit.llm_call(
            {"node": "draft", "recipient": recipient},
            subject_table="messages", subject_id=message_id,
        )

        # --- output guardrails (run BEFORE enqueue; re-run after edit in UI) ---
        draft_dict = {
            "recipient": recipient,
            "subject": subject,
            "body": body,
            "thread_id": thread_id,
        }
        # Pre-compute the draft embedding here (async) so the synchronous
        # cross-thread leak guard can use it without touching the event loop.
        draft_embedding = None
        try:
            vecs = await self.bridge.embed([body])
            draft_embedding = vecs[0] if vecs else None
        except Exception as e:
            log.debug("draft embedding skipped: %s", e)
        context = {
            "thread_participants": self._thread_participants(thread_id),
            "contacts": self.store.allowlisted_domains(),
            "last_untrusted_fetch_ts": None,
            "draft_embedding": draft_embedding,
            "site_id": site_id,
            "model_text": model_text,
            "own_domains": {sender_domain(account["username"])},
        }
        report = run_output_guardrails(
            draft_dict, context, self.store, self.settings.security, self.bridge
        )
        flags = {"injection_risk": injection_risk, **report.flags, "reasons": report.reasons}

        # The owner may have trashed the mail during the LLM awaits above.
        if not self.store.message_is_live(message_id):
            log.info("Message %s was put away mid-run — discarding its draft.", message_id)
            return None

        if report.passed:
            did = tools.propose_draft(
                self.store, message_id, thread_id, recipient, subject, body,
                state="PENDING", guardrail_flags=flags,
            )
            self.audit.tool_call(
                {"tool": "propose_draft", "state": "PENDING"},
                subject_table="drafts", subject_id=did,
            )
            log.info("Draft %s enqueued PENDING for message %s.", did, message_id)
            self._record_offer(did, body)
            return did

        did = tools.propose_draft(
            self.store, message_id, thread_id, recipient, subject, body,
            state="BLOCKED", guardrail_flags=flags,
        )
        self.audit.block({"reasons": report.reasons}, subject_table="drafts", subject_id=did)
        log.warning("Draft %s BLOCKED for message %s: %s", did, message_id, report.reasons)
        self._record_offer(did, body)
        return did
