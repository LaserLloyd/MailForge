"""Offers and edit pairs: the capture side of learning from edits.

An OFFER is a draft handed to the owner (written by the model, an agent or a template).
A PAIR is what he actually sent for it. Both are local rows, written only while
``[ai.features] learning`` is on, and never for mail that is quarantined or held by
screening.

Every function here swallows its own failures (and logs them): learning must never block,
delay or change a send, and must never stop a draft from being offered.
:func:`capture_sent` runs only AFTER a send has gone out.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from ..security.inbound_screening import ai_may_read
from . import learn
from .notes import learning_enabled, own_words, redact

log = logging.getLogger(__name__)

_COMPANY_LOCAL = re.compile(
    r"(?i)^(no-?reply|do-?not-?reply|info|support|help|billing|invoice|invoices|sales|admin|service|"
    r"contact|hello|team|news|newsletter|notifications?|orders?|accounts?|payments?)$")
_AUTHORITY_DOMAIN = re.compile(r"(?i)(?:^|\.)(?:gov|go\.jp|lg\.jp|mil|edu|ac\.uk|gov\.uk|europa\.eu|admin\.ch)$")


def sender_class(address: str) -> str:
    """person / company / authority, from the address alone (no model)."""
    addr = str(address or "").strip().lower()
    local, _, domain = addr.partition("@")
    if domain and _AUTHORITY_DOMAIN.search(domain):
        return "authority"
    if _COMPANY_LOCAL.match(local):
        return "company"
    return "person"


def kind_of(store: Any, message_id: int | None, address: str) -> str:
    """``<needs label>:<sender class>`` of the mail a draft answers ("" for a mail written fresh)."""
    if message_id is None:
        return ""
    try:
        from ..triage.needs import effective

        row = store.get_message(int(message_id))
        if row is None:
            return ""
        label = effective(row)[0]
        return f"{label}:{sender_class(str(row['from_addr'] or address))}"
    except Exception:  # noqa: BLE001
        log.debug("could not work out the kind of mail", exc_info=True)
        return ""


def _source_allows(store: Any, message_id: int | None) -> bool:
    """False when the mail the draft answers is quarantined or held by screening."""
    if message_id is None:
        return True
    row = store.get_message(int(message_id))
    if row is None:
        return False
    try:
        if int(row["quarantined"] or 0):
            return False
    except (KeyError, IndexError):
        pass
    try:
        status = row["screening_status"]
    except (KeyError, IndexError):
        status = None
    return bool(ai_may_read(status or "UNSCREENED"))


def _norm_addr(value: Any) -> str:
    return str(value or "").strip().lower()


def record_offer(store: Any, settings: Any, *, draft_id: int | None, source: str, body: str,
                 backend: str = "", model: str = "") -> int | None:
    """Remember that ``body`` was offered for a draft. ``source``: ``model``, ``agent:<id>`` or ``template``."""
    try:
        if draft_id is None or not learning_enabled(settings) or not str(body or "").strip():
            return None
        draft = store.get_draft(int(draft_id))
        if draft is None:
            return None
        message_id = draft["message_id"]
        if not _source_allows(store, message_id):
            return None
        recipient = _norm_addr(draft["recipient"])
        if not recipient or "@" not in recipient:
            return None
        last = store.learning_latest_offer(int(draft_id))
        if last is not None and last["offered_body"] == body:
            return int(last["id"])
        return store.learning_add_offer(
            draft_id=int(draft_id), message_id=int(message_id) if message_id is not None else None,
            mailbox=_norm_addr(draft["sender_addr"]), recipient=recipient,
            recipient_domain=recipient.rsplit("@", 1)[1], kind=kind_of(store, message_id, recipient),
            source=str(source or "model"), backend=str(backend or ""), model=str(model or ""), offered_body=body,
        )
    except Exception:  # noqa: BLE001 - never stops a draft being offered
        log.exception("could not record a draft offer")
        return None


def capture_sent(store: Any, settings: Any, *, draft_id: int | None, sent_body: str) -> None:
    """After a successful send: pair what was sent with what was offered and refresh the notes.

    Never raises, and is only ever called once the mail is out."""
    try:
        if draft_id is None or not learning_enabled(settings):
            return
        offer = store.learning_latest_offer(int(draft_id))
        if offer is None:
            return  # written by the owner from scratch: nothing was offered
        if not _source_allows(store, offer["message_id"]):
            return
        sent = str(sent_body or "").strip()
        offered = str(offer["offered_body"] or "")
        if not sent:
            return
        source = store.get_message(int(offer["message_id"])) if offer["message_id"] is not None else None
        feats = learn.features(offered, sent, str(source["sanitized_text"] or "") if source is not None else "")
        pair_id = store.learning_add_pair(int(offer["id"]), sent, learn.similarity(offered, own_words(sent)), feats)
        if pair_id is None:
            return  # this offer was already paired
        store.learning_prune()
        if not feats.get("same"):
            learn.refresh_for(store, recipient=str(offer["recipient"]), kind=str(offer["kind"] or ""))
    except Exception:  # noqa: BLE001 - the mail is already out; learning is a bonus
        log.exception("could not learn from a sent reply")


def refresh_after_change(store: Any, pair: dict[str, Any]) -> None:
    """Re-derive the notes a changed pair (excluded again, say) feeds."""
    learn.refresh_for(store, recipient=str(pair["recipient"]), kind=str(pair.get("kind") or ""))


__all__ = ["capture_sent", "record_offer", "kind_of", "sender_class", "redact", "refresh_after_change"]
