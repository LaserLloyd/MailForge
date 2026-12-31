"""Draft detail + human-approval page (build spec §5, §9, §11, §0.1, §0.4).

Chat-style review screen. Shows everything a human needs to decide on a draft:
  * the ORIGINAL email as an inbound bubble, with symbolic ``[link_N]``
    references left inert. Account/security actions must be verified by opening
    the provider's known site directly;
  * the DRAFTED reply as an editable outbound bubble;
  * the GUARDRAIL flags persisted on the draft (``drafts.guardrail_flags``);
  * PROVENANCE — "agent saw these emails" — the same-thread messages.

Actions (spec §5):
  * Approve — write an approval record (state APPROVED, approved_by/at), then
    send via SMTP, then mark SENT. Explicit runtime checks require a human
    approval record even when Python optimizations are enabled.
  * Edit    — edit the body in a textarea; on save RE-RUN ``run_output_guardrails``
    (spec §5 "edit: re-run output_guardrails -> send"). Pass -> send; fail ->
    show the flags and BLOCK.
  * Reject  — audit only; state REJECTED. No send.

Recipient binding (spec §0.4 / §11): if the recipient is a NEW external address
(``not store.is_allowlisted(recipient)``), the pre-send popup shows the address
prominently and raises an overridable "you haven't emailed this address before"
warning (no typing).

Approvals are rate-limited per hour via ``settings.security.approvals_per_hour``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any

from nicegui import run, ui

from ...db.draft_work_store import DraftConflict
from ...mail.markdown import markdown_to_safe_html
from ...security import run_output_guardrails
from ...security.inbound_screening import ai_may_read
from .. import format_bar, settings_kit as kit, signature_menu, theme
from ... import signatures
from ...signatures import append_signature, signature_for
from .. import links as links_ui
from .. import markdown as markdown_ui
from ..interrupt import ApprovalRecord
from .. import draft_files, presend
from ..autosave import Autosave, EditorPart
from ..confirm import ask_first
from . import assistant

log = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# --- approvals/hour rate limiter (spec §9) ---------------------------------
# Sliding window of approval timestamps (monotonic seconds), process-wide.
_approval_times: list[float] = []


def _rate_limit_ok(settings: object) -> tuple[bool, int]:
    """Return ``(allowed, limit)`` for the approvals/hour window (spec §9)."""
    limit = int(getattr(getattr(settings, "security", None), "approvals_per_hour", 60))
    now = time.monotonic()
    cutoff = now - 3600.0
    _approval_times[:] = [t for t in _approval_times if t >= cutoff]
    return (len(_approval_times) < limit, limit)


def _record_approval_time() -> None:
    _approval_times.append(time.monotonic())


def _audit(store: object, actor: str, event: str, draft_id: int, detail: dict[str, Any]) -> None:
    """Best-effort audit append via AuditLog (chained hash + PII redaction, §7)."""
    try:
        from ...audit.log import AuditLog

        AuditLog(store).record(
            actor=actor,
            event=event,
            subject_table="drafts",
            subject_id=draft_id,
            detail=detail,
        )
    except Exception as e:
        log.warning("audit append failed: %s", e)


def _resolve_body_links(store: object, message_id: int | None, text: str) -> str:
    """Replace symbolic ``[link_N]`` refs with real targets for the human (§4)."""
    if message_id is None or not text:
        return text or ""
    try:
        mapping = store.resolve_links(message_id)  # type: ignore[attr-defined]
    except Exception as e:
        log.debug("resolve_links failed: %s", e)
        return text
    out = text
    for symbol, target in mapping.items():
        token = str(symbol)
        if not (token.startswith("[") and token.endswith("]")):
            token = f"[{token}]"
        resolved = f"{token[:-1]} -> {target}]"
        out = out.replace(token, resolved)
    return out


def _value(row: Any, name: str, default: Any = None) -> Any:
    try:
        return row[name]
    except (KeyError, IndexError, TypeError):
        return getattr(row, name, default)


#: Draft states a person may still edit, save or reject. A page opened earlier
#: can be looking at a draft that has since been sent (or rejected) elsewhere.
EDITABLE = frozenset({"DRAFT", "PENDING", "BLOCKED", "DEFERRED_NO_LLM"})
REJECTABLE = EDITABLE


def stale_reason(store: object, draft_id: int, allowed: frozenset[str]) -> str | None:
    """Why a click on an old page must do nothing, or ``None`` when it may go ahead.

    Compares the draft's state *now* with what the action needs, so a draft
    that was sent in another tab is never flipped back to Rejected or Pending.
    """
    current = store.get_draft(int(draft_id))  # type: ignore[attr-defined]
    if current is None:
        return "This draft no longer exists."
    state = str(_value(current, "state", "") or "").upper()
    if state not in allowed:
        return (
            f"This draft is {state.lower() or 'gone'} now, so nothing was changed. "
            "Reload the page."
        )
    return None


def source_account_for_draft(store: object, draft: Any) -> Any:
    """Resolve the persisted receiving account; fail closed if it is ambiguous."""
    message_id = _value(draft, "message_id")
    if message_id is None:
        raise RuntimeError("This draft is not linked to a source mailbox.")
    method = getattr(store, "get_account_for_message", None)
    if not callable(method):
        raise RuntimeError("Source mailbox lookup is unavailable; send is blocked.")
    account = method(int(message_id))
    username = str(_value(account, "username", "") or "").strip()
    site_id = str(_value(account, "site_id", "") or "").strip().lower()
    from ...db.store import validate_site_id

    try:
        validate_site_id(site_id)
    except ValueError:
        site_id = ""
    if not username or not site_id:
        raise RuntimeError("Source mailbox has no confirmed sending identity/site assignment.")
    return account


def _do_send(
    store: object,
    settings: object,
    draft: Any,
    body: str,
    approval: ApprovalRecord,
    files=(),
) -> int | None:
    """Privileged SMTP transmit — gated by an explicit human-approval record.

    Mirrors invariant §0.1 / §11: verify a human-approval record exists and
    autosend is NOT enabled before calling ``send_email``. This function is only
    ever reached from an explicit Approve/Edit-save click handler.
    """
    # --- INVARIANT §0.1 / §11: human-approval record must exist; no autosend ---
    if not isinstance(approval, ApprovalRecord) or not approval.approved_by:
        raise PermissionError("Send blocked: no explicit human-approval record")
    sec = getattr(settings, "security", None)
    if not bool(getattr(sec, "require_human_approval", False)):
        raise PermissionError("Send blocked: human approval is not required by configuration")
    if bool(getattr(sec, "autosend_allowed", False)):
        raise PermissionError("Send blocked: autosend must stay disabled")
    if draft["message_id"] is not None:
        is_quarantined = getattr(store, "is_quarantined", None)
        if callable(is_quarantined) and is_quarantined(int(draft["message_id"])):
            raise PermissionError("Send blocked: source message is quarantined")
        get_message = getattr(store, "get_message", None)
        source = get_message(int(draft["message_id"])) if callable(get_message) else None
        if source is not None and not ai_may_read(
            _value(source, "screening_status", "UNSCREENED")
        ):
            raise PermissionError(
                "Send blocked: source message is withheld by inbound screening"
            )
    if not body.strip():
        raise RuntimeError("Send blocked: reply body is empty")
    if approval.recipient != str(_value(draft, "recipient", "") or ""):
        raise PermissionError("Send blocked: approved recipient changed")
    to_addr = presend.wire_recipients(approval.recipient)  # exactly what the confirm listed

    from ... import secrets as secret_store
    from ...mail.outbox import transmit_and_record

    account = source_account_for_draft(store, draft)
    from_addr = str(_value(account, "username", "") or "")
    configured_account = next(
        (a for a in getattr(settings, "imap_accounts", []) or [] if a.username == from_addr),
        None,
    )
    if configured_account is None:
        raise PermissionError("Send blocked: source identity is not a configured mailbox")
    # Per-account SMTP override wins; otherwise the global relay is used with
    # this mailbox's identity (see Settings.smtp_for_account).
    smtp_cfg = settings.smtp_for_account(configured_account)
    if smtp_cfg is None:
        raise RuntimeError("No SMTP account configured (Settings page).")
    secret = secret_store.get_smtp_secret(from_addr)
    if secret is None:
        raise RuntimeError(
            f"No SMTP secret in keyring for source mailbox '{from_addr}'."
        )

    in_reply_to = None
    references = None
    try:
        msg = store.get_message(_value(draft, "message_id"))  # type: ignore[attr-defined]
        if msg is not None:
            in_reply_to = msg["message_id"]
            references = store.references_for(in_reply_to)  # type: ignore[attr-defined]
    except Exception:
        pass

    send_kwargs: dict[str, Any] = {}
    if files:
        send_kwargs["files"] = files
    return transmit_and_record(
        store,
        settings,
        smtp_cfg=smtp_cfg,
        secret=secret,
        from_addr=from_addr,
        to_addr=to_addr,
        subject=str(_value(draft, "subject", "") or ""),
        body=body,
        html_body=markdown_to_safe_html(body),
        in_reply_to=in_reply_to,
        references=references,
        origin="ui_draft",
        site_id=str(_value(account, "site_id", "") or "") or None,
        draft_id=int(_value(draft, "id")),
        **send_kwargs,
    )


def _bubble_meta(text: str) -> Any:
    return ui.label(text).classes("mf-legend")


def _restore_retryable_after_send_failure(
    store: object,
    draft_id: int,
    body: str,
    guardrail_flags: dict[str, Any],
    error: Exception,
) -> bool:
    """Return an SMTP-failed approval to PENDING with an auditable failure flag.

    A swap from APPROVED only: a draft that moved on (SENT, REJECTED) is left."""
    flags = dict(guardrail_flags or {})
    flags["send_error"] = str(error)[:200]
    return store.update_draft_state(  # type: ignore[attr-defined]
        draft_id,
        "PENDING",
        expect_states=["APPROVED"],
        approved_by=None,
        approved_at=None,
        body=body,
        guardrail_flags=flags,
    )


_inflight: set[int] = set()
_inflight_lock = threading.Lock()


def approve_and_transmit(
    store: object,
    settings: object,
    draft: Any,
    body: str,
    recipient: str,
    flags: dict[str, Any],
    overridden: list[presend.Check],
    expect_hash: str | None = None,
    read_tick: bool = False,
    expect_files=(),
    *,
    expect_rev: int | None = None,
) -> int | None:
    """Approve and send one draft. Everything in here happens BEFORE or DURING
    the transmit, so any failure means "not sent" and the draft may go back to
    Pending. Marking it SENT is :func:`mark_sent`, which runs after, apart.

    ``expect_hash`` = the fingerprint of the text the Send confirm showed: the
    text sent must be exactly it. ``expect_rev`` = the ``edit_rev`` the editor
    started from: when another window wrote since, nothing is sent."""
    presend.check_body_hash(body, expect_hash)
    draft_id = int(draft["id"])
    with _inflight_lock:
        if draft_id in _inflight:
            raise RuntimeError("This draft is already being sent, so nothing was sent twice.")
        _inflight.add(draft_id)
    try:
        current = store.get_draft(draft_id)  # type: ignore[attr-defined]
        state_now = str(_value(current, "state", "") or "").upper()
        if current is None or state_now not in {"DRAFT", "PENDING"}:
            raise RuntimeError(
                f"This draft is {state_now.lower() or 'gone'}, so it was not sent again."
            )
        files = presend.confirmed_files(store, draft_id, expect_files)
        presend.refuse_if_delivered(store, draft_id)
        presend.require_attempt_ack(store, draft_id, overridden)
        saved_flags = dict(flags or {})
        # Fail closed: no audit row for the override, no send.
        override_ids = presend.record_override(
            store, draft_id=draft_id, recipient=recipient, overridden=overridden
        )
        if override_ids:
            saved_flags["override"] = override_ids
        approved_at = _now_iso()
        if not store.update_draft_state(  # type: ignore[attr-defined]
            draft_id,
            "APPROVED",
            expect_states=["DRAFT", "PENDING"],
            approved_by="ui-user",
            approved_at=approved_at,
            body=body,
            guardrail_flags=saved_flags,
            expect_rev=expect_rev,
        ):
            refusal = "This draft changed while it was being approved, so nothing was sent."
            if expect_rev is not None:
                raise DraftConflict("changed", refusal)
            raise RuntimeError(refusal)
        approval = ApprovalRecord(
            draft_id=draft_id,
            approved_by="ui-user",
            approved_at=approved_at,
            response_type="edit",
            recipient=recipient,
            flags=saved_flags,
        )
        # Not :func:`_audit` (best effort): no approval in the log, no send.
        from ...audit.log import AuditLog

        approval_detail = {
            "recipient": recipient,
            "body_sha256": presend.body_digest(body),
            "author": presend.draft_author(current) or "",
            "read_tick": bool(read_tick),
        }
        if files:
            approval_detail["files"] = [
                {"sha256": f.sha256, "size": len(f.content)} for f in files
            ]
        AuditLog(store).record("user", "approval", "drafts", draft_id, approval_detail)
        try:
            send_kwargs: dict[str, Any] = {}
            if files:
                send_kwargs["files"] = files
            return _do_send(store, settings, draft, body, approval, **send_kwargs)
        except Exception as e:
            presend.raise_if_unknown(e)
            raise
    finally:
        with _inflight_lock:
            _inflight.discard(draft_id)


def reject_draft(store: object, draft_id: int) -> bool:
    """Reject an open draft; False (nothing written) if it moved on."""
    return bool(store.update_draft_state(  # type: ignore[attr-defined]
        draft_id, "REJECTED", expect_states=REJECTABLE
    ))


def save_draft_text(
    store: object, draft_id: int, new_state: str, body: str, flags: dict[str, Any]
) -> bool:
    """Save an edit to an open draft; False (nothing written) if it moved on."""
    return bool(store.update_draft_state(  # type: ignore[attr-defined]
        draft_id, new_state, expect_states=EDITABLE, body=body, guardrail_flags=flags
    ))


def mark_sent(store: object, draft_id: int, body: str, recipient: str) -> None:
    """Bookkeeping after a real send. Not part of the send's try block."""
    if not store.update_draft_state(  # type: ignore[attr-defined]
        draft_id, "SENT", expect_states=["APPROVED"], sent_at=_now_iso(), body=body
    ):
        # The mail is out. Say so loudly; never leave it looking unsent.
        log.error("draft %s was not APPROVED when its send was recorded", draft_id)
        store.update_draft_state(  # type: ignore[attr-defined]
            draft_id, "SENT", expect_states=["PENDING", "DRAFT", "BLOCKED"],
            sent_at=_now_iso(), body=body,
        )
    _record_approval_time()
    _audit(store, "user", "send", draft_id, {"recipient": recipient})
    # The reply is out, so the mail it answers (and the thread before it) is
    # handled: mark it read locally and at the server (pushed by the listener).
    try:
        source = _value(store.get_draft(draft_id), "message_id")  # type: ignore[attr-defined]
        if source is not None:
            store.mark_reply_source_seen(int(source))  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 — bookkeeping after a delivered send must not raise
        log.exception("could not mark the replied-to message read")


def _learned_notes_line(store: object, settings: object, draft: Any, recipient: str) -> None:
    """"Using 3 notes for this recipient", linking to where they can be changed. Quiet when
    learning is off or nothing applies; never raises."""
    try:
        from ...drafting import notes
        from ...drafting.offers import kind_of

        if not notes.learning_enabled(settings):
            return
        n = len(notes.applicable_notes(store, recipient, kind_of(store, _value(draft, "message_id"), recipient)))
        if n:
            ui.link(
                f"Using {n} note{'s' if n != 1 else ''} for this recipient", "/settings/drafting#drafting-learned"
            ).style("font-size: 12px").props("data-testid=learned-notes")
    except Exception:  # noqa: BLE001
        log.debug("could not count learned notes", exc_info=True)


def learn_from_send(store: object, settings: object, draft_id: int, body: str) -> None:
    """After a delivered send: learn from how the offered text was edited. Can never fail the
    send (the mail is already out): :func:`capture_sent` swallows and logs its own errors."""
    try:
        from ...drafting.offers import capture_sent

        capture_sent(store, settings, draft_id=draft_id, sent_body=body)
    except Exception:  # noqa: BLE001
        log.exception("learning from a sent reply failed")


def restore_after_failed_send(
    store: object, draft_id: int, body: str, flags: dict[str, Any], error: Exception
) -> bool:
    """Put a draft back to Pending after a send that did NOT go out.

    Only touches a draft still in APPROVED: one that is SENT (or anything
    else) is never reverted, so a retry cannot send the mail twice.
    """
    with _inflight_lock:
        busy_elsewhere = draft_id in _inflight
    current = store.get_draft(draft_id)  # type: ignore[attr-defined]
    if busy_elsewhere or str(_value(current, "state", "") or "").upper() != "APPROVED":
        _audit(store, "user", "error", draft_id, {"error": str(error)})
        return False
    _restore_retryable_after_send_failure(store, draft_id, body, flags, error)
    _audit(store, "user", "error", draft_id, {"error": str(error)})
    return True


def _any_guard_fired(flags: Any) -> bool:
    """True when the persisted guardrail flags show an actual firing (used to
    auto-expand the flags panel; telemetry like injection_score is ignored)."""
    if not isinstance(flags, dict):
        return bool(flags)
    if flags.get("secrets") or flags.get("pii"):
        return True
    urls = flags.get("urls")
    if isinstance(urls, dict) and urls.get("blocked"):
        return True
    policy = flags.get("policy")
    if isinstance(policy, dict) and policy.get("violations"):
        return True
    ct = flags.get("crossthread")
    if isinstance(ct, dict) and (ct.get("leaked_thread_ids") or ct.get("ngrams")):
        return True
    return False


def render(
    store: object,
    settings: object,
    draft_id: int,
    bridge: object | None = None,
    *,
    embedded: bool = False,
    back_url: str = "/drafts",
    bar_host: Any = None,
) -> Autosave | None:
    """Render the draft editor (spec §5, §9).

    ``embedded`` = inside the reader of the mail it answers: the original mail,
    the title row and the thread list are the reader's own, so only the editor
    is drawn. ``back_url`` is where a send, a discard or Back leads.

    Returns the editor's autosave, which a page must ``flush()`` before it takes
    the editor away (None when there is no editor)."""
    draft = None
    original = ""  # the text saved in the draft, without what autosave holds
    # The owner has the draft open in the editor: no agent may change it from now
    # on. Marked BEFORE the text is read, so an agent cannot swap it in between.
    mark = getattr(store, "mark_draft_human_opened", None)
    if mark is not None:
        try:
            mark(int(draft_id))
        except Exception as e:  # noqa: BLE001
            log.warning("mark_draft_human_opened failed: %s", e)
    try:
        draft = store.draft_for_editor(int(draft_id))  # type: ignore[attr-defined]
        if draft is not None:
            original = str(_value(store.get_draft(int(draft_id)), "body", "") or "")  # type: ignore[attr-defined]
    except Exception as e:  # noqa: BLE001
        log.warning("could not load draft %s: %s", draft_id, e)
        ui.label(
            f"This draft could not be loaded: {e}. Nothing was changed. Reload the page."
        ).style("color: var(--danger-text); overflow-wrap: anywhere")
        return None

    if draft is None:
        with ui.column().classes("w-full items-center q-pa-xl").style("gap: 8px"):
            ui.icon("search_off", size="40px").style("color: var(--text-tertiary)")
            ui.label(f"Draft {draft_id} not found.").classes("text-h6")
            ui.button("Back", on_click=lambda: ui.navigate.to(back_url)).props("flat")
        return None

    message_id = draft["message_id"]
    recipient = draft["recipient"] or ""
    try:
        is_external = not store.is_allowlisted(recipient)  # type: ignore[attr-defined]
    except Exception:
        is_external = True

    # Mutable per-render state.
    author_name = presend.agent_label(presend.draft_author(draft))
    state: dict[str, Any] = {
        "body": draft["body"] or "",
        "draft_state": str(draft["state"] or "").upper(),
        "loaded": original.strip(),
        "orig_edited": bool(int(_value(draft, "human_edited", 0) or 0)),
        "applied": False,
    }

    # --- header row -----------------------------------------------------------
    if not embedded:
        with ui.row().classes("w-full items-center bb-toolbar").style("gap: 10px"):
            ui.button(icon="arrow_back", on_click=lambda: ui.navigate.to(back_url)).props(
                "flat round dense"
            ).classes("bb-nav-btn")
            theme.subject_label(
                draft["subject"], full=True,
                style="font-size: 1.25rem; font-weight: 700; line-height: 1.4",
            )
            theme.state_badge(draft["state"] or "")
            ui.space()
            _bubble_meta(f"draft #{draft['id']}")

    # --- original email (inbound bubble) --------------------------------------
    orig = None
    try:
        orig = store.get_message(message_id)  # type: ignore[attr-defined]
    except Exception:
        pass
    source_withheld = bool(
        orig is not None
        and (
            bool(orig["quarantined"])
            or not ai_may_read(orig["screening_status"])
        )
    )

    try:
        source_account = source_account_for_draft(store, draft)
        source_identity = str(_value(source_account, "username", "") or "")
        source_site = str(_value(source_account, "site_id", "") or "")
    except Exception as e:  # noqa: BLE001
        source_identity = "unresolved"
        source_site = "unassigned"
        log.warning("draft source identity unavailable: %s", e)

    # The replying mailbox's signature (shared one as fallback); a blank editable
    # reply starts with it, and a body that is only the signature counts as empty.
    reply_sig = (
        signature_for(settings, source_identity, reply=True) if source_identity != "unresolved" else ""
    )
    if not state["body"].strip() and state["draft_state"] in EDITABLE:
        state["body"] = append_signature("", reply_sig)

    def _has_text(text: str) -> bool:
        return bool(signatures.choose(settings, source_identity, str(text or ""), signatures.NONE).strip())

    def _fields() -> dict[str, str]:
        """What a reply keeps however it is saved."""
        return {"from_addr": str(draft["sender_addr"] or ""), "recipient": recipient,
                "cc": "", "bcc": "", "subject": str(draft["subject"] or "")}

    def _write() -> int:
        return int(store.autosave_draft(  # type: ignore[attr-defined]
            int(draft["id"]), **_fields(), body=str(state["body"] or ""), expect_rev=saver.rev))

    def _load_other() -> None:
        saver.stop()
        ui.navigate.to(back_url)

    def _keep_mine() -> None:
        latest = store.latest_draft_for_message(int(message_id))  # type: ignore[attr-defined]
        if latest is not None and str(latest["state"] or "").upper() == "APPROVED":
            ui.notify("A reply to this mail is being sent or is not confirmed yet. "
                      "Look in Sent before writing another.", type="warning")
            return
        # A mail opens one reply under it, and that one is the other window's now. This text
        # goes on in the new-mail editor, in the same thread, with its own line in Drafts.
        try:
            new_id = store.ensure_blank_draft(  # type: ignore[attr-defined]
                source_identity, draft["site_id"], kind="reply", about=int(message_id))
            store.carry_author(new_id, presend.draft_author(draft))  # type: ignore[attr-defined]
            store.autosave_draft(  # type: ignore[attr-defined]
                new_id, **{**_fields(), "from_addr": source_identity},
                body=str(state["body"] or ""), expect_rev=0)
        except Exception as e:  # noqa: BLE001
            log.exception("could not keep the text as a new draft")
            ui.notify(f"Not saved: {e}", type="negative")
            return
        saver.stop()
        ui.navigate.to(f"/compose?draft_id={int(new_id)}")

    def _add_people() -> None:
        saver.touch()  # the text on the page is the one that goes along
        if not saver.save_now():
            ui.notify(saver.why_not(), type="warning")
            return
        try:
            moved = store.reply_to_full_editor(  # type: ignore[attr-defined]
                int(draft["id"]), source_identity, expect_rev=saver.rev)
        except Exception as e:  # noqa: BLE001
            log.exception("could not open the reply in the full editor")
            ui.notify(f"Not opened: {e}", type="negative")
            return
        if not moved:
            saver.set_conflict("changed")
            return
        saver.stop()
        ui.navigate.to(f"/compose?draft_id={int(draft['id'])}")

    saver = Autosave(_write, rev=int(draft["edit_rev"] or 0),
                     on_load=_load_other, on_keep=_keep_mine)

    def _typed() -> None:
        if state["draft_state"] in EDITABLE:
            saver.touch()
        bar.draw()

    # The save bar: at the top of the page, or under the reader's actions (``bar_host``), so it
    # stays in view while a long mail scrolls.
    with bar_host or contextlib.nullcontext():
        bar = kit.SaveBar(discard_label="Discard changes")
    bar.el.classes("mf-editorbar")

    if not embedded:
        with ui.row().classes("w-full no-wrap").style("gap: 10px"):
            ui.icon("mail", size="26px").style("color: var(--text-secondary); margin-top: 6px")
            with ui.column().classes("col").style("gap: 4px; min-width: 0"):
                if orig is not None:
                    _bubble_meta(
                        f"{orig['from_name'] or ''} <{orig['from_addr'] or ''}>"
                        f"  ·  {orig['received_at'] or ''}"
                    )
                    with ui.element("div").classes("bb-bubble bb-bubble--bot w-full"):
                        ui.label(
                            "Embedded links are disabled. For account or security actions, "
                            "open the provider's known site directly."
                        ).style("font-size: 11px; color: var(--text-tertiary)")
                        links_ui.body_with_links(
                            store,
                            int(orig["id"]),
                            orig["sanitized_text"] or "",
                            screening_status=orig["screening_status"],
                            quarantined=orig["quarantined"],
                            render_plain=lambda: markdown_ui.plain_text(
                                orig["sanitized_text"] or ""
                            ),
                        )
                else:
                    with ui.element("div").classes("bb-bubble bb-bubble--bot w-full"):
                        ui.label("Original message unavailable.").style(
                            "color: var(--text-secondary)"
                        )


    # --- provenance (collapsed) ------------------------------------------------
    try:
        thread = store.thread_messages(draft["thread_id"])  # type: ignore[attr-defined]
    except Exception:
        thread = []

    def _thread_people() -> set[str]:
        people: set[str] = set()
        for m in thread:
            for key in ("from_addr", "to_addrs", "cc_addrs"):
                people |= {a.strip().lower() for a in str(m[key] or "").split(",") if a.strip()}
        return people

    if not embedded:
        with ui.expansion(
            f"Provenance: agent saw {len(thread)} email(s) in this thread", icon="visibility"
        ).classes("w-full bb-card"):
            if thread:
                for m in thread:
                    marker = "  ← this email" if m["id"] == message_id else ""
                    ui.label(
                        f"{m['received_at'] or '?'}  ·  {m['from_addr'] or '?'}  ·  "
                        f"{m['subject'] or ''}{marker}"
                    ).classes("bb-mono").style("font-size: 12.5px")
            else:
                ui.label("No thread history recorded.").style("color: var(--text-secondary)")

    # --- guardrail flags ---------------------------------------------------------
    flags_raw = draft["guardrail_flags"]
    try:
        flags = json.loads(flags_raw) if flags_raw else {}
    except Exception:
        flags = {"_raw": flags_raw}
    fired = _any_guard_fired(flags)

    def _checks_panel() -> None:
        title = "Checks on this text" + (": needs attention" if fired else ": all clear")
        with ui.expansion(title, icon="shield", value=fired).classes(
            "w-full " + ("bb-card" if fired else "mf-inset")
        ).props("data-testid=editor-checks"):
            if flags:
                ui.code(json.dumps(flags, indent=2, default=str)).classes("w-full")
            else:
                ui.label("No check has run on it yet. They run when you save and before a send.").classes("mf-note")

    if fired:  # what a check found comes before the text; "all clear" waits under it
        _checks_panel()

    # --- the reply: who it goes to, the text, what can be done with it ----------
    editor = ui.element("div").classes("bb-card w-full mf-editor mf-autosave")
    kit.props(editor, data_ui_savebar="top")  # a field the keyboard moves to stops below the bar
    with editor:
        with ui.column().classes("mf-editor__head"):
            with ui.row().classes("w-full items-center").style("gap: 4px 12px"):
                ui.label("Your reply").classes("mf-h")
                if author_name:
                    _bubble_meta(
                        f"Written by {author_name}"
                        + ("" if not state["orig_edited"] else ", edited by you")
                    ).props("data-testid=editor-author")
                _learned_notes_line(store, settings, draft, recipient)
            # --- recipient binding (§0.4) ----------------------------------------
            with ui.row().classes("items-center mf-editor__line"):
                ui.label("To")
                theme.copyable_address(
                    recipient,
                    style="color: var(--danger-text); font-weight: 700"
                    if is_external
                    else "color: var(--text-primary); font-weight: 600",
                )
                if is_external:
                    theme.badge("New address", "error")
                else:
                    theme.badge("Known address", "success")
                people_btn = ui.button("Add people", icon="group_add", on_click=lambda: _add_people()).props(
                    "flat dense no-caps color=primary data-testid=editor-add-people").tooltip(
                    "Go on in the full editor, with To, Cc and Bcc. Your text and files come along")
            with ui.row().classes("items-center mf-editor__line"):
                ui.label("From")
                theme.copyable_address(
                    source_identity,
                    style="font-weight: 700; color: var(--danger-text)"
                    if source_identity == "unresolved"
                    else "color: var(--text-primary); font-weight: 600",
                )
                theme.badge(
                    source_site or "unassigned",
                    ""
                    if source_site in (getattr(settings, "sites", None) or {})
                    else "error",
                )
            if presend.first_time_recipients(store, [recipient], _thread_people()):
                ui.label(
                    "You haven't emailed this address before. You'll be asked to check "
                    "it before sending."
                ).style("font-size: 13px; color: var(--danger-text)")

        # --- the text (editable) ----------------------------------------------------
        with ui.column().classes("mf-editor__text").style("gap: 0"):
            with ui.tabs(value="write").props("dense no-caps align=left").classes("self-start") as draft_tabs:
                ui.tab("write", label="Write")
                ui.tab("preview", label="Preview")
            with ui.tab_panels(draft_tabs, value="write").classes("w-full bg-transparent"):
                with ui.tab_panel("write").classes("q-pa-none"):
                    with ui.row().classes("w-full items-center justify-between").style("gap: 2px 8px"):
                        format_bar.render("mf-replytext")
                        show_signature = signature_menu.render(
                            settings, mailbox=lambda: source_identity, body=lambda: str(state["body"] or ""),
                            on_pick=lambda text: _set_text(text))
                        show_signature()
                    body_area = (
                        ui.textarea(value=state["body"])
                        .classes("w-full mf-replytext")
                        .props('autogrow borderless aria-label="The text of your reply"')
                    )
                    body_area.on(
                        "update:model-value",
                        lambda e: (
                            state.update(body=e.args or ""),
                            _typed(),
                            show_signature(),
                            _sync_buttons(),
                            _draft_preview.refresh(),
                        ),
                    )
                with ui.tab_panel("preview").classes("q-pa-sm"):
                    @ui.refreshable
                    def _draft_preview() -> None:
                        markdown_ui.safe_markdown(
                            str(body_area.value or state["body"] or ""),
                            allow_links=False,
                        )

                    _draft_preview()
            _bubble_meta("Edit freely. Every edit is checked again before it can go out.")
            guard_box = ui.column().classes("w-full")
            refresh_files = draft_files.render(
                store,
                draft_id=lambda: int(draft["id"]),
                ensure_draft=lambda: int(draft["id"]),
                editable=lambda: state["draft_state"] in EDITABLE,
            )
            files_state = {"shown": state["draft_state"]}
        if not fired:
            _checks_panel()

    def _set_text(text: str) -> None:
        state["body"] = text
        body_area.value = text
        _typed()
        _draft_preview.refresh()
        _sync_buttons()

    def _apply_ai_body(body: str, _draft_id: int) -> None:
        state["applied"] = True  # the saved text changed, not just the editor's
        saver.saved(saver.rev + 1)  # the revision was written as one owner's save
        # The new text is signed like the one it replaces.
        old = str(state["body"] or "")
        body = (signatures.sign_like(settings, source_identity, old, body) if old.strip()
                else append_signature(body, reply_sig))
        state["body"] = body
        if state["draft_state"] != "PENDING":
            state["draft_state"] = "DRAFT"
        body_area.value = body
        show_signature()
        _typed()
        _draft_preview.refresh()
        _sync_buttons()

    ai_drawer = None
    if orig is not None:
        ai_drawer = assistant.render_drawer(
            store,
            settings,
            bridge,
            message=orig,
            draft_id=int(draft["id"]),
            current_body=lambda: str(body_area.value or state["body"] or ""),
            apply_body=_apply_ai_body,
            current_rev=lambda: saver.rev,
        )

    # --- action handlers ----------------------------------------------------------
    def _sendable() -> bool:
        return state["draft_state"] in {"DRAFT", "PENDING"} and not source_withheld

    def _editable() -> bool:
        return state["draft_state"] in EDITABLE

    def _refuse_if_stale(allowed: frozenset[str]) -> bool:
        """True (after saying so) when the draft moved on since this page loaded."""
        reason = stale_reason(store, int(draft["id"]), allowed)
        if reason is None:
            return False
        current = store.get_draft(int(draft["id"]))  # type: ignore[attr-defined]
        if current is not None:
            state["draft_state"] = str(_value(current, "state", "") or "").upper()
        ui.notify(reason, type="warning")
        _sync_buttons()
        return True

    def _sync_buttons() -> None:
        body_ok = _has_text(state["body"])
        source_ok = source_identity != "unresolved"
        people_btn.set_visibility(_sendable())  # a held or blocked reply is not a way around that
        approve_btn.set_enabled(_sendable() and body_ok and source_ok)
        bar.draw()
        reject_btn.set_enabled(state["draft_state"] not in {"SENT", "REJECTED", "APPROVED"})
        if files_state["shown"] != state["draft_state"]:  # not on every keystroke
            files_state["shown"] = state["draft_state"]
            refresh_files()

    def _mark_edited(body: str) -> None:
        if author_name and body != state["loaded"]:
            try:  # a person changed an agent's text
                store.mark_draft_human_edited(int(draft["id"]))  # type: ignore[attr-defined]
                state["orig_edited"] = True
            except Exception:  # noqa: BLE001
                log.exception("could not record the owner's edit")

    def _save_changes() -> str | None:
        if not _editable():
            return "This draft is immutable in its current state."
        if _refuse_if_stale(EDITABLE):
            return "Not saved: the draft changed in the meantime."
        if saver.conflict:
            return saver.why_not()
        body = str(state["body"] or "").strip()
        if not _has_text(body):
            return "Draft body is empty. Draft or write a response first."
        participants = _participants()
        edited = {
            "recipient": recipient,
            "body": body,
            "thread_id": draft["thread_id"],
            "subject": draft["subject"],
        }
        try:
            report = run_output_guardrails(
                edited,
                {
                    "recipient": recipient,
                    "thread_participants": participants,
                    "site_id": source_site,
                },
                store,
                getattr(settings, "security", settings),
                bridge,
            )
        except Exception as e:  # noqa: BLE001
            log.exception("guardrail re-run failed")
            return f"Guardrail error (send blocked): {e}"

        guard_box.clear()
        # One write. Blocked text is kept, but the draft's state does not move.
        new_state = None
        if report.passed:
            new_state = "PENDING" if state["draft_state"] == "PENDING" else "DRAFT"
        try:
            rev = store.save_draft_by_hand(  # type: ignore[attr-defined]
                int(draft["id"]), **_fields(), body=body, expect_rev=saver.rev,
                new_state=new_state, guardrail_flags=report.flags,
            )
        except DraftConflict as e:
            if not _refuse_if_stale(EDITABLE):
                saver.set_conflict(e.reason)
            return f"Not saved: {e}"
        except Exception as e:  # noqa: BLE001
            log.exception("saving the draft failed")
            return f"Save draft failed: {e}"
        saver.saved(rev)
        state["applied"] = False
        _mark_edited(body)
        if not report.passed:
            _audit(store, "guardrail", "block", draft["id"], {"reasons": report.reasons})
            with guard_box:
                ui.label("The checks blocked this version. Nothing was sent.").style(
                    "color: var(--danger-text); font-weight: 700"
                )
                for reason in report.reasons:
                    ui.label(f"• {reason}").style("color: var(--danger-text); font-size: 13px")
                ui.code(json.dumps(report.flags, indent=2, default=str)).classes("w-full")
            ui.notify("Current draft is blocked by guardrails.", type="negative")
            return None
        state["draft_state"] = new_state
        ui.notify("Draft saved; checks passed. Nothing was sent.", type="positive")
        _sync_buttons()
        return None

    def _restore(values: tuple[str, ...]) -> str | None:
        """Discard changes: the text goes back to what it was, and that is saved."""
        _set_text(values[0])
        if state["applied"]:  # an AI version was saved into the draft: take it out again
            try:
                rev = store.save_draft_by_hand(  # type: ignore[attr-defined]
                    int(draft["id"]), **_fields(), body=values[0], expect_rev=saver.rev)
            except Exception as e:  # noqa: BLE001
                log.exception("could not put the earlier text back")
                return f"Not discarded: {e}"
            saver.saved(rev)
            state["applied"] = False
            return None
        return None if saver.save_now() else saver.why_not()

    def _participants() -> set[str]:
        people: set[str] = set()
        for msg in thread:
            for key in ("from_addr", "to_addrs", "cc_addrs"):
                people |= {
                    addr.strip().lower()
                    for addr in str(msg[key] or "").split(",")
                    if addr.strip()
                }
        return people

    async def _approve_and_send() -> None:
        if refresh_files.busy():
            ui.notify(draft_files.UPLOADING, type="warning")
            return
        held = presend.held_files(store, draft["id"])
        if held:
            who = ", ".join(dict.fromkeys(
                presend.agent_label(f.added_by) or "an agent" for f in held
            ))
            ui.notify(f"Allow or remove the files that {who} added first.", type="warning")
            return
        if not _sendable():
            ui.notify("This draft is not ready to send. Revise and save it first.", type="warning")
            return
        # Saved first: while the dialog is open nothing is, and the page may die there.
        if not saver.save_now():
            ui.notify(f"Nothing was sent. {saver.why_not()}", type="warning")
            return
        client = ui.context.client  # captured before any await: the page may be gone later
        body = str(state["body"] or "").strip()
        people = _participants()
        seen: dict[str, Any] = {"flags": {}}
        edited = state["orig_edited"] or body != state["loaded"]
        if edited and body != state["loaded"] and author_name:
            try:  # remember that a person changed an agent's text
                store.mark_draft_human_edited(int(draft["id"]))  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                log.exception("could not record the owner's edit")
        ticks: dict[str, bool] = {}
        info = presend.make_confirm_info(
            store,
            recipients=recipient,
            subject=str(draft["subject"] or ""),
            body=body,
            participants=people,
            author=presend.draft_author(draft),
            edited_by_you=edited,
            draft_id=int(draft["id"]),
        )

        def _collect() -> list[presend.Check]:
            ev = presend.evaluate(
                store,
                settings,
                recipients=recipient,
                subject=str(draft["subject"] or ""),
                body=body,
                site_id=source_site,
                thread_id=str(draft["thread_id"] or ""),
                participants=people,
                source_message_id=message_id,
                draft_state=state["draft_state"],
                rate=_rate_limit_ok(settings),
                sender_ok=source_identity != "unresolved",
                bridge=bridge,
                draft_id=int(draft["id"]),
            )
            seen["flags"] = ev.flags
            return ev.checks

        rev = saver.rev  # another window saving after this means: not sent

        async def _transmit(overridden: list[presend.Check]) -> int | None:
            try:
                return await run.io_bound(
                    approve_and_transmit,
                    store, settings, draft, body, recipient, seen["flags"], overridden,
                    info.body_hash, bool(ticks.get("read_tick")),
                    expect_files=info.files, expect_rev=rev,
                )
            except DraftConflict as e:
                seen["conflict"] = e.reason
                raise

        def _persist(_record_id: Any) -> None:
            saver.stop()
            mark_sent(store, int(draft["id"]), body, recipient)
            state["draft_state"] = "SENT"
            learn_from_send(store, settings, int(draft["id"]), body)

        def _failed(error: Exception) -> None:
            if restore_after_failed_send(store, int(draft["id"]), body, seen["flags"], error):
                state["draft_state"] = "PENDING"
                saver.saved(rev + 1)  # approving counted as a write, and kept this text

        saver.hold()
        try:
            result = await presend.confirm(
                title="Send this reply?",
                info=info,
                body_now=lambda: str(state["body"] or "").strip(),
                facts=[
                    ("From", source_identity),
                    ("To", recipient),
                    ("Subject", str(draft["subject"] or "")),
                ],
                collect=_collect,
                transmit=_transmit,
                persist=_persist,
                on_failed=_failed,
                store=store,
                flight_key=f"draft:{int(draft['id'])}",
                ticks=ticks,
                hold=lambda: draft_files.UPLOADING if refresh_files.busy() else "",
            )
        finally:
            saver.release()
        if result is None:
            return
        presend.notify_result(
            client,
            result,
            sent_text="Approved and sent.",
            failed_prefix="Not sent. The draft is back in Pending so you can retry",
        )
        if result.sent:
            presend.safe_ui(client, refresh_files)  # a sent draft takes no more files
        elif seen.get("conflict"):
            presend.safe_ui(client, saver.set_conflict, seen["conflict"])
        if result.sent and not presend.stay_on_page(result):
            # Let the "sent" toast be read; a navigate right away wipes it.
            presend.safe_ui(
                client, ui.timer, 2.6, lambda: ui.navigate.to(back_url), once=True
            )
        else:
            # Failed, or sent with a warning that must stay on screen (the
            # Sent-folder copy failed, or the record could not be updated).
            presend.safe_ui(client, _sync_buttons)

    def _reject() -> None:
        if _refuse_if_stale(REJECTABLE):
            return
        try:
            if not store.delete_open_draft(int(draft["id"])):  # type: ignore[attr-defined]
                _refuse_if_stale(REJECTABLE)
                return
            saver.stop()
            _audit(store, "user", "block", draft["id"], {"action": "reject"})
            state["draft_state"] = "REJECTED"
            ui.notify("Draft discarded.", type="info")
            ui.timer(1.2, lambda: ui.navigate.to(back_url), once=True)
        except Exception as e:
            log.exception("reject failed")
            ui.notify(f"Reject failed: {e}", type="negative")

    # --- action bar -----------------------------------------------------------------
    if state["draft_state"] == "DEFERRED_NO_LLM":
        with editor:
            ui.label(
                "The AI was not reachable, so this reply is empty. Use Redraft, or write it "
                "yourself and save; an empty reply can never send."
            ).style("font-size: 13px; color: var(--warning-text); padding: 0 16px 12px")

    with editor, ui.row().classes(
        "items-center justify-end mf-editor__foot" + ("" if embedded else " bb-sticky-actions")
    ):
        saver.render()
        ui.space()
        if ai_drawer is not None:
            ui.button("Redraft", icon="auto_awesome", on_click=ai_drawer.show).props(
                "outline no-caps color=primary"
            )
        reject_btn = ui.button("Discard draft", icon="delete_outline", on_click=lambda: ask_first(
            "Discard this draft?",
            "Its text is thrown away and cannot be brought back here. The mail it answers "
            "stays where it is.",
            "Discard draft", _reject,
        )).props(
            "outline no-caps color=negative data-testid=editor-discard"
        )
        approve_btn = ui.button(
            "Send…", icon="send", on_click=_approve_and_send
        ).props("unelevated no-caps color=primary data-testid=editor-send")

    _sync_buttons()
    EditorPart(bar, saver, read=lambda: (str(state["body"] or ""),), restore=_restore,
               on_save=_save_changes, editable=_editable)
    return saver
