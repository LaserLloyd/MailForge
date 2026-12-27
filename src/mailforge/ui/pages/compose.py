"""Human-authored compose surface with explicit local draft persistence."""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import deque
from typing import Any
from urllib.parse import urlencode

from nicegui import run, ui

from ...mail.draft_files import DraftFileError
from ...mail.markdown import markdown_to_safe_html
from ...response_templates import expand_template
from ...security.inbound_screening import ai_may_read
from ...signatures import append_signature, signature_for, swap_signature
from .. import draft_files, presend, theme
from ..confirm import ask_first
from ..markdown import safe_markdown

log = logging.getLogger(__name__)

_send_times: deque[float] = deque(maxlen=1000)
_UNRESOLVED_PLACEHOLDER = re.compile(r"\{\{\s*[a-zA-Z0-9_]+\s*\}\}")


def _value(row: Any, name: str, default: Any = None) -> Any:
    try:
        return row[name]
    except (KeyError, IndexError, TypeError):
        return getattr(row, name, default)


def _rate_limit_ok(settings: object) -> tuple[bool, int]:
    limit = int(getattr(getattr(settings, "security", None), "approvals_per_hour", 60))
    cutoff = time.monotonic() - 3600
    while _send_times and _send_times[0] < cutoff:
        _send_times.popleft()
    return (len(_send_times) < limit, limit)


def _account_usernames(settings: object) -> list[str]:
    return [a.username for a in (getattr(settings, "imap_accounts", []) or [])]


def _domain(addr: str) -> str:
    return addr.rsplit("@", 1)[-1].strip().lower() if "@" in addr else ""


split_recipients = presend.split_recipients


def quoted_reply_body(sender: str, received_at: str | None, text: str, width: int = 2000) -> str:
    """Prefill for a human reply: blank line for typing, then the quoted mail."""
    body = (text or "").replace("\r", "").strip()
    if len(body) > width:
        body = body[:width].rstrip() + "\n[…]"
    when = ""
    if received_at:
        try:
            from datetime import datetime

            dt = datetime.fromisoformat(str(received_at))
            when = dt.astimezone().strftime("%Y-%m-%d %H:%M")
        except (ValueError, TypeError):
            when = str(received_at)[:16]
    head = f"On {when}, {sender} wrote:" if when else f"{sender} wrote:"
    quoted = "\n".join("> " + line if line else ">" for line in body.splitlines())
    return f"\n\n{head}\n{quoted}\n"


def everyone_on(msg: Any, own: list[str]) -> list[str]:
    """The addresses a Reply all goes to: where the mail asks for answers (else its sender),
    then everybody else on it, without the owner's own mailboxes."""
    from email.utils import getaddresses

    mine = {a.strip().lower() for a in own}
    first = _value(msg, "reply_to_addrs", "") or _value(msg, "from_addr", "")
    raw = [str(first or ""), str(_value(msg, "to_addrs", "") or ""), str(_value(msg, "cc_addrs", "") or "")]
    out: dict[str, str] = {}
    for _name, addr in getaddresses(raw):
        if "@" in addr and addr.lower() not in mine:
            out.setdefault(addr.lower(), addr)
    return list(out.values())


def forwarded_body(msg: Any) -> str:
    """Prefill for a forward: room for a word, then the mail's own text with who wrote it."""
    when = str(_value(msg, "received_at", "") or "")[:16].replace("T", " ")
    who = str(_value(msg, "from_name") or "").strip()
    addr = str(_value(msg, "from_addr") or "")
    from ...triage.today import FORWARD_MARK

    head = [FORWARD_MARK, f"From: {who} <{addr}>" if who else f"From: {addr}",
            f"Date: {when} UTC", f"Subject: {_value(msg, 'subject', '') or ''}",
            f"To: {_value(msg, 'to_addrs', '') or ''}"]
    text = str(_value(msg, "sanitized_text", "") or "").replace("\r", "").strip()
    return "\n\n" + "\n".join(head) + "\n\n" + text + "\n"


def _site_for_sender(settings: object, addr: str) -> str:
    sites = getattr(settings, "sites", None) or {}
    for account in getattr(settings, "imap_accounts", []) or []:
        if account.username == addr and getattr(account, "site_id", None) in sites:
            return str(account.site_id)
    raise PermissionError("Selected From identity has no confirmed site assignment")


def _site_label(settings: object, site_id: str) -> str:
    """Display name for a site from config; the id itself as a last resort."""
    site = (getattr(settings, "sites", None) or {}).get(str(site_id or "").lower())
    return str(getattr(site, "name", "") or site_id or "")


def _signature(settings: object) -> str:
    """``[compose] signature`` from config (falls back to ``[style] signature``)."""
    for section in ("compose", "style"):
        value = str(getattr(getattr(settings, section, None), "signature", "") or "").strip()
        if value:
            return value
    return ""


def _draft_url(draft_id: int) -> str:
    return "/compose?" + urlencode({"draft_id": int(draft_id)})


def _template_subject(text: str, *, question: str, site_name: str, signature: str = "") -> str:
    value = expand_template(
        text,
        site_name=site_name,
        signature=signature,
        question=question or "{{question}}",
    ).replace("{{question}}", "")
    value = " ".join(value.split()).strip()
    return "" if value.lower() in {"re:", "re"} else value


def _do_send(
    store: object,
    settings: object,
    from_addr: str,
    to_addr: str,
    subject: str,
    body: str,
    in_reply_to: str | None = None,
    draft_id: int | None = None,
    author: str | None = None,
    read_tick: bool = False,
    files=(),
    cc: str = "",
    bcc: str = "",
) -> int | None:
    """Privileged SMTP transmit called only after the pre-send dialog."""
    sec = getattr(settings, "security", None)
    if not bool(getattr(sec, "require_human_approval", False)):
        raise PermissionError("INVARIANT VIOLATION: human approval must be required")
    if bool(getattr(sec, "autosend_allowed", False)):
        raise PermissionError("INVARIANT VIOLATION: autosend must stay disabled")
    if from_addr not in _account_usernames(settings):
        raise PermissionError("INVARIANT VIOLATION: From is not a configured mailbox")
    if not body.strip():
        raise RuntimeError("Message body is empty.")
    if _UNRESOLVED_PLACEHOLDER.search(subject + "\n" + body):
        raise RuntimeError(
            "Replace all {{template_placeholders}} before sending."
        )
    block = {d.lower() for d in getattr(sec, "recipient_block_domains", set()) or set()}
    to_addr = presend.wire_recipients(to_addr)  # exactly what the confirm listed
    cc = presend.wire_recipients(cc) if split_recipients(cc) else ""
    bcc = presend.wire_recipients(bcc) if split_recipients(bcc) else ""
    to_list, cc_list, bcc_list = presend.address_fields(to_addr, cc, bcc)  # each once
    to_addr, cc, bcc = ", ".join(to_list), ", ".join(cc_list), ", ".join(bcc_list)
    for r in [*to_list, *cc_list, *bcc_list]:
        if _domain(r) in block:
            raise RuntimeError(f"Recipient domain '{_domain(r)}' is on the block list.")

    from ... import secrets as secret_store
    from ...audit.log import AuditLog
    from ...mail.outbox import transmit_and_record

    account = next(
        (a for a in getattr(settings, "imap_accounts", []) or [] if a.username == from_addr),
        None,
    )
    smtp_cfg = settings.smtp_for_account(account) if account is not None else None
    if smtp_cfg is None:
        raise RuntimeError("No SMTP server configured for this mailbox (Settings page).")
    secret = secret_store.get_smtp_secret(from_addr)
    if secret is None:
        raise RuntimeError(
            f"No SMTP secret in keyring for '{from_addr}'. Add that mailbox credential first."
        )
    # The approval record is the evidence a human authorised this transmit, so
    # it is written BEFORE the socket opens and its failure aborts the send
    # (fail closed) — a send with no approval row must be impossible.
    approval_detail = {
        "kind": "manual_compose",
        "from": from_addr,
        "to": to_addr,
        "subject_chars": len(subject),
        "chars": len(body),
        "in_reply_to": in_reply_to,
        "body_sha256": presend.body_digest(body),
        "author": str(author or ""),
        "read_tick": bool(read_tick),
    }
    if files:
        approval_detail["files"] = [
            {"sha256": f.sha256, "size": len(f.content)} for f in files
        ]
    copies: dict[str, Any] = {}  # named in the log: Cc; only counted: Bcc
    if cc:
        copies["cc"] = cc
    if bcc:
        copies["bcc_count"] = len(bcc_list)
    approval_detail.update(copies)
    AuditLog(store).record(
        actor="user",
        event="approval",
        subject_table=None,
        subject_id=None,
        detail=approval_detail,
    )
    send_kwargs: dict[str, Any] = {}
    if files:
        send_kwargs["files"] = files
    if cc:
        send_kwargs["cc"] = cc
    if bcc:
        send_kwargs["bcc"] = bcc
    record_id = transmit_and_record(
        store,
        settings,
        smtp_cfg=smtp_cfg,
        secret=secret,
        from_addr=from_addr,
        to_addr=to_addr,
        subject=subject,
        body=body,
        in_reply_to=in_reply_to,
        references=in_reply_to,
        html_body=markdown_to_safe_html(body),
        origin="ui_compose",
        site_id=_site_for_sender(settings, from_addr),
        draft_id=draft_id,
        **send_kwargs,
    )

    try:
        AuditLog(store).record(
            actor="user",
            event="send",
            subject_table=None,
            subject_id=None,
            detail={
                "kind": "manual_compose",
                "from": from_addr,
                "to": to_addr,
                "subject_chars": len(subject),
                "chars": len(body),
                **copies,
            },
        )
    except Exception:  # noqa: BLE001
        log.exception("Audit append failed for manual send")
    return record_id


_inflight: set[int] = set()
_inflight_lock = threading.Lock()


def save_for_send(
    store: object,
    settings: object,
    draft_id: int | None,
    frm: str,
    to_addr: str,
    subject: str,
    body: str,
    about: int | None = None,
    *,
    cc: str = "",
    bcc: str = "",
    expect_rev: int | None = None,
    kind: str | None = None,
) -> tuple[int, int]:
    """Persist the text before transport so any SMTP failure leaves a retryable draft.

    Returns ``(draft_id, edit_rev)``. Raises :class:`DraftConflict` when nothing was
    written: another window saved since ``expect_rev``, or the draft is closed.
    ``expect_rev`` None means "as it is now" (no other window to lose)."""
    if draft_id is None:
        draft_id = store.ensure_blank_draft(  # type: ignore[attr-defined]
            frm, _site_for_sender(settings, frm), kind=kind or "new", about=about
        )
        expect_rev = 0
    elif expect_rev is None:
        row = store.get_draft(int(draft_id))  # type: ignore[attr-defined]
        expect_rev = int(_value(row, "edit_rev", 0) or 0)
    rev = store.save_draft_by_hand(  # type: ignore[attr-defined]
        int(draft_id), from_addr=frm, recipient=to_addr, cc=cc, bcc=bcc, subject=subject,
        body=body, expect_rev=expect_rev, kind=kind,
    )
    return int(draft_id), rev


def attach_source_files(
    store: object, draft_id: int, message_id: int
) -> tuple[list[str], list[tuple[str, str]]]:
    """Put a forwarded mail's stored files on the draft, as the owner adding them.
    Returns ``(added names, [(name, why refused)])``. The mail is read again now:
    one that has been held or deleted since the page opened gives nothing."""
    msg = store.get_message(int(message_id))  # type: ignore[attr-defined]
    if msg is None:
        return [], [("", "That mail no longer exists.")]
    rows = list(store.list_attachments(int(message_id)))  # type: ignore[attr-defined]
    held = None
    if _value(msg, "purged_at"):
        held = "That mail was deleted."
    elif bool(_value(msg, "quarantined", 0)) or not ai_may_read(_value(msg, "screening_status", "")):
        held = "Held mail cannot be forwarded. Clear it first."
    if held:
        return [], [(str(r["filename"] or "file"), held) for r in rows] or [("", held)]
    added: list[str] = []
    refused: list[tuple[str, str]] = []
    for r in rows:
        name = str(r["filename"] or "file")
        if r["skipped_reason"] or not r["stored_path"]:
            refused.append((name, "It was not stored with the mail."))
            continue
        try:
            with open(str(r["stored_path"]), "rb") as handle:
                content = handle.read()
            added.append(store.add_draft_attachment(int(draft_id), name, content).name)  # type: ignore[attr-defined]
        except OSError:
            refused.append((name, "The stored file is missing."))
        except DraftFileError as e:
            refused.append((name, str(e)))
    return added, refused


def send_manual(
    store: object,
    settings: object,
    draft_id: int,
    frm: str,
    to_addr: str,
    subject: str,
    body: str,
    in_reply_to: str | None,
    flags: dict[str, Any],
    overridden: list[presend.Check],
    expect_hash: str | None = None,
    author: str | None = None,
    read_tick: bool = False,
    expect_files=(),
    *,
    cc: str = "",
    bcc: str = "",
) -> int | None:
    """Everything up to and including the transmit; any failure means not sent.
    ``expect_hash`` = fingerprint of the text the Send confirm showed."""
    presend.check_body_hash(body, expect_hash)
    with _inflight_lock:
        if draft_id in _inflight:
            raise RuntimeError("This email is already being sent, so nothing was sent twice.")
        _inflight.add(draft_id)
    try:
        row = store.get_manual_draft(draft_id)  # type: ignore[attr-defined]
        if row is None or str(_value(row, "state", "") or "").upper() != "DRAFT":
            raise RuntimeError("This draft was already sent, so it was not sent again.")
        # What was saved is what was confirmed: a Cc or Bcc is never dropped or added.
        if (str(_value(row, "cc", "") or "").strip(), str(_value(row, "bcc", "") or "").strip()) != (
                cc.strip(), bcc.strip()):
            raise RuntimeError("This draft's Cc or Bcc changed, so it was not sent.")
        files = presend.confirmed_files(store, draft_id, expect_files)
        ids = presend.record_override(  # fails closed: no audit row, no send
            store, draft_id=draft_id, recipient=to_addr, overridden=overridden, bcc=bcc
        )
        if ids:
            if not store.update_draft_state(  # type: ignore[attr-defined]
                draft_id, "DRAFT", expect_states=["DRAFT"],
                guardrail_flags={**(flags or {}), "override": ids},
            ):
                raise RuntimeError("This draft changed, so it was not sent.")
        presend.refuse_if_delivered(store, draft_id)
        presend.require_attempt_ack(store, draft_id, overridden)
        try:
            send_kwargs: dict[str, Any] = {}
            if files:
                send_kwargs["files"] = files
            if cc:
                send_kwargs["cc"] = cc
            if bcc:
                send_kwargs["bcc"] = bcc
            return _do_send(
                store, settings, frm, to_addr, subject, body, in_reply_to, draft_id,
                author=author, read_tick=read_tick,
                **send_kwargs,
            )
        except Exception as e:
            presend.raise_if_unknown(e)
            raise
    finally:
        with _inflight_lock:
            _inflight.discard(draft_id)


def mark_manual_sent(store: object, draft_id: int) -> None:
    """Bookkeeping after a real send; runs outside the send's try block."""
    _send_times.append(time.monotonic())
    if not store.mark_manual_draft_sent(draft_id):  # type: ignore[attr-defined]
        raise RuntimeError("the saved draft was not in the DRAFT state")


def evaluate_compose(
    store: object,
    settings: object,
    draft_id: int | None,
    frm: str,
    to_addr: str,
    subject: str,
    body: str,
    *,
    cc: str = "",
    bcc: str = "",
) -> presend.Evaluation:
    """The pre-send checks for a human-written email (guardrails included)."""
    site: str | None
    try:
        site = _site_for_sender(settings, frm)
    except PermissionError:
        site = None
    draft_state = "DRAFT"
    if draft_id is not None:
        row = store.get_manual_draft(int(draft_id))  # type: ignore[attr-defined]
        draft_state = str(_value(row, "state", "") or "gone") if row is not None else "gone"
    return presend.evaluate(
        store,
        settings,
        recipients=to_addr,
        subject=subject,
        body=body,
        site_id=site,
        draft_state=draft_state,
        sendable_states=("DRAFT",),
        rate=_rate_limit_ok(settings),
        sender_ok=site is not None and frm in _account_usernames(settings),
        relax_recipient_rules=True,
        require_subject=True,
        scan_subject=True,
        draft_id=draft_id,
        cc=cc,
        bcc=bcc,
    )


def render(
    store: object,
    settings: object,
    to: str = "",
    subject: str = "",
    draft_id: int | None = None,
    template_id: int | None = None,
    account: str = "",
    reply_to: int | None = None,
    forward: int | None = None,
) -> None:
    """Render compose; Reply query values and saved drafts are safely reopened.

    ``account`` (a configured mailbox username) preselects From — a reply
    must go out from the mailbox the mail arrived on, not the first one in
    config. ``reply_to`` is the local id of the message being answered: its
    Message-ID becomes In-Reply-To/References so the recipient's client
    threads it, and its text is quoted under the cursor. ``forward`` is the
    local id of a mail to pass on: text only, to nobody until an address is typed.
    """
    usernames = _account_usernames(settings)
    if not usernames:
        ui.label("No mailbox configured. Finish setup first.").style("color: var(--danger-text)")
        return

    replied: Any = None
    if reply_to is not None:
        try:
            replied = store.get_message(int(reply_to))  # type: ignore[attr-defined]
        except Exception as e:  # noqa: BLE001
            log.warning("could not load reply target %s: %s", reply_to, e)
        if replied is not None and not account:
            try:
                account = store.account_username(_value(replied, "account_id")) or ""  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                account = ""
    in_reply_to = str(_value(replied, "message_id", "") or "") or None
    passed_on: Any = store.get_message(int(forward)) if forward is not None and draft_id is None else None  # type: ignore[attr-defined]
    if passed_on is not None and (_value(passed_on, "purged_at") or bool(_value(passed_on, "quarantined", 0))
                                  or not ai_may_read(_value(passed_on, "screening_status", ""))):
        ui.notify("Held mail cannot be forwarded. Clear it first.", type="warning")
        passed_on = None
    if passed_on is not None and not account:
        account = store.account_username(_value(passed_on, "account_id")) or ""  # type: ignore[attr-defined]

    saved = None
    if draft_id is not None:
        # The owner has the draft open: no agent may change it from now on.
        # Marked BEFORE the text is read, so nothing can be swapped in between.
        mark = getattr(store, "mark_draft_human_opened", None)
        if mark is not None:
            try:
                mark(int(draft_id))
            except Exception as e:  # noqa: BLE001
                log.warning("mark_draft_human_opened failed: %s", e)
        try:
            saved = store.get_manual_draft(int(draft_id))  # type: ignore[attr-defined]
        except Exception as e:  # noqa: BLE001
            log.warning("could not load manual draft %s: %s", draft_id, e)
        if saved is None:
            ui.notify("Saved draft not found.", type="warning")

    selected_template = None
    if saved is None and template_id is not None:
        try:
            selected_template = store.get_response_template(  # type: ignore[attr-defined]
                int(template_id)
            )
        except Exception as e:  # noqa: BLE001
            log.warning("could not load response template %s: %s", template_id, e)

    from_addr = str(_value(saved, "from_addr", "") or account or usernames[0])
    if from_addr not in usernames:
        from_addr = usernames[0]
    template_subject = str(_value(selected_template, "subject", "") or "")
    template_body = str(_value(selected_template, "body", "") or "")
    if selected_template is not None:
        site_id = str(_value(selected_template, "site_id", "") or "")
        matching = [
            u
            for u in usernames
            if _site_for_sender(settings, u) == site_id
        ]
        if matching:
            from_addr = matching[0]
        site_name = _site_label(settings, site_id)
        template_subject = _template_subject(
            template_subject,
            question=subject,
            site_name=site_name,
            signature=signature_for(settings, from_addr),
        )
        template_body = expand_template(
            template_body,
            site_name=site_name,
            signature=signature_for(settings, from_addr),
        )
    prefill_body = template_body
    if saved is None and replied is not None and not template_body:
        withheld = bool(_value(replied, "quarantined", 0)) or not ai_may_read(
            _value(replied, "screening_status", "")
        )
        if not withheld:
            prefill_body = quoted_reply_body(
                str(_value(replied, "from_name") or _value(replied, "from_addr") or "they"),
                _value(replied, "received_at"),
                str(_value(replied, "sanitized_text", "") or ""),
            )
    if passed_on is not None:
        old = theme.clean_subject(_value(passed_on, "subject"))
        subject = old if old.lower().startswith(("fwd:", "fw:")) else f"Fwd: {old}"
        prefill_body = forwarded_body(passed_on)
    source = passed_on if passed_on is not None else replied
    state: dict[str, Any] = {
        "id": int(_value(saved, "id")) if saved is not None else None,
        "rev": int(_value(saved, "edit_rev", 0) or 0) if saved is not None else None,
        "about": int(_value(source, "id")) if source is not None else None,
        "kind": ("forward" if passed_on is not None else "reply" if replied is not None else None)
        if saved is None else None,  # a saved draft keeps its own
        "from": from_addr,
        "to": str(_value(saved, "recipient", to) or ""),
        "subject": str(_value(saved, "subject", subject or template_subject) or ""),
        "body": str(_value(saved, "body", prefill_body) or ""),
        "in_reply_to": in_reply_to,
        "sig": "",  # the signature text MailForge itself last inserted
        # who wrote the saved text, and what it was when the page opened
        "author": presend.draft_author(saved) if saved is not None else None,
        "loaded": str(_value(saved, "body", "") or "").strip() if saved is not None else "",
        "edited": bool(int(_value(saved, "human_edited", 0) or 0)) if saved is not None else True,
    }
    if saved is None:
        # New message or reply: sign it with the From mailbox's signature.
        _sig = signature_for(settings, state["from"])
        state["body"] = append_signature(state["body"], _sig)
        state["sig"] = _sig if state["body"] != prefill_body else ""

    with ui.row().classes("w-full items-center no-wrap").style("gap: 8px"):
        ui.button(icon="arrow_back", on_click=lambda: ui.navigate.to("/mail")).props(
            'flat round dense aria-label="Back to the inbox"'
        )
        ui.label("New mail" if state["id"] is None else "Edit saved draft").style(
            "font-weight: 700; font-size: 18px"
        )
        if state["id"] is not None:
            theme.badge(f"Draft {state['id']}", "accent")
        author_lbl = None
        if presend.agent_label(state["author"]):
            author_lbl = ui.label(f"Written by {presend.agent_label(state['author'])}").style(
                "font-size: 12.5px; font-weight: 700; color: var(--text-secondary)"
            ).props("data-testid=compose-author")

    with ui.card().classes("w-full bb-card").style(
        "gap: 12px; padding: 16px; max-width: 820px"
    ):
        from_sel = ui.select(
            {u: u for u in usernames},
            value=state["from"],
            label="From",
            on_change=lambda e: _from_changed(e.value),
        ).props("outlined dense").classes("w-full")
        def _from_changed(value: Any) -> None:
            state.update({"from": value})
            new_sig = signature_for(settings, value)
            current = str(body_in.value or "")
            swapped = swap_signature(current, state["sig"], new_sig)
            if swapped != current:
                body_in.value = swapped
                state["sig"] = new_sig
            elif not state["sig"] and not current.strip():
                state["sig"] = new_sig

        if passed_on is not None and _value(passed_on, "has_attachments", 0):
            names = [str(a["filename"] or "") for a in store.list_attachments(int(_value(passed_on, "id")))]  # type: ignore[attr-defined]
            ui.label("Only the text is forwarded. These files stay behind: "
                     + ", ".join(n for n in names if n)[:300]
                     + ". Download them from the mail and add them below if they should go along."
                     ).style(
                "font-size: 12.5px; color: var(--warning-text); overflow-wrap: anywhere").props(
                "data-testid=forward-note")
        to_in = ui.input(
            "To",
            value=state["to"],
            on_change=lambda e: state.update(to=e.value or ""),
        ).props("outlined dense").classes("w-full")
        subj_in = ui.input(
            "Subject",
            value=state["subject"],
            on_change=lambda e: state.update(subject=e.value or ""),
        ).props("outlined dense").classes("w-full")

        template_rows: list[Any] = []
        try:
            template_rows = list(
                store.list_response_templates(  # type: ignore[attr-defined]
                    _site_for_sender(settings, state["from"])
                )
            )
        except Exception as e:  # noqa: BLE001
            log.warning("could not list response templates: %s", e)
        template_options = {
            int(_value(row, "id")): str(_value(row, "name", "Template"))
            for row in template_rows
        }
        selected_tid = (
            int(_value(selected_template, "id")) if selected_template is not None else None
        )
        if selected_tid is not None and selected_tid not in template_options:
            # A template from a site with no mailbox: keep it visible instead of
            # handing ui.select a value outside its options (a 500 page).
            template_options[selected_tid] = str(_value(selected_template, "name", "Template"))
        with ui.row().classes("w-full items-center bb-toolbar"):
            template_sel = ui.select(
                template_options,
                value=selected_tid,
                label="Template",
            ).props("outlined dense clearable").classes("col bb-toolbar-grow")

            def _apply_template() -> None:
                if template_sel.value is None:
                    ui.notify("Choose a template first.", type="warning")
                    return
                try:
                    row = store.get_response_template(  # type: ignore[attr-defined]
                        int(template_sel.value)
                    )
                    if row is None:
                        raise ValueError("template not found")
                    sender_site = _site_for_sender(settings, str(from_sel.value or ""))
                    if str(_value(row, "site_id", "")) != sender_site:
                        raise PermissionError(
                            "Template belongs to a different site identity"
                        )
                    name = _site_label(settings, sender_site)
                    subject_value = _template_subject(
                        str(_value(row, "subject", "") or ""),
                        question=str(subj_in.value or ""),
                        site_name=name,
                        signature=signature_for(settings, from_addr),
                    )
                    body_value = expand_template(
                        str(_value(row, "body", "") or ""),
                        site_name=name,
                        signature=signature_for(settings, from_addr),
                    )
                    if subject_value and not str(subj_in.value or "").strip():
                        subj_in.value = subject_value
                    else:
                        subject_value = str(subj_in.value or "")
                    body_in.value = body_value
                    state.update(subject=subject_value, body=body_value)
                    _preview.refresh()
                    ui.notify("Template inserted. Review and personalize it.", type="positive")
                except Exception as e:  # noqa: BLE001
                    ui.notify(f"Template could not be applied: {e}", type="negative")

            ui.button("Insert", on_click=_apply_template).props(
                "outline no-caps color=primary"
            )
            ui.button(
                "Manage", on_click=lambda: ui.navigate.to("/settings/drafting/templates")
            ).props("flat no-caps")

        with ui.tabs(value="write").props("dense no-caps") as editor_tabs:
            ui.tab("write", label="Write")
            ui.tab("preview", label="Preview")
        with ui.tab_panels(editor_tabs, value="write").classes(
            "w-full bg-transparent"
        ):
            with ui.tab_panel("write").classes("q-pa-none"):
                body_in = ui.textarea(
                    "Message",
                    value=state["body"],
                    on_change=lambda e: (
                        state.update(body=e.value or ""),
                        _preview.refresh(),
                    ),
                ).props("outlined autogrow").classes("w-full mf-body")
                ui.label(
                    "Markdown works: headings, lists, links, emphasis, code and tables. "
                    "People get plain text and a formatted copy."
                ).style("font-size: 12.5px; color: var(--text-tertiary)")
            with ui.tab_panel("preview").classes("q-pa-sm"):
                @ui.refreshable
                def _preview() -> None:
                    value = str(body_in.value or state["body"] or "")
                    if value.strip():
                        safe_markdown(value, allow_links=False)
                    else:
                        ui.label("Nothing to preview yet.").style(
                            "color: var(--text-secondary)"
                        )

                _preview()

        def _ensure_draft() -> int:
            """A file needs a draft to live on; an empty one is fine."""
            if state["id"] is None:
                frm, to_addr, subject_v, body_v = _values()
                state["id"] = int(
                    store.create_manual_draft(  # type: ignore[attr-defined]
                        frm, to_addr, subject_v, body_v,
                        site_id=_site_for_sender(settings, frm), about=state["about"],
                    )
                )
                state["rev"] = 0
                _saved_drafts.refresh()
            return state["id"]

        def _may_change_files() -> bool:
            if state["id"] is None:
                return True
            row = store.get_draft(state["id"])  # type: ignore[attr-defined]
            return row is not None and str(row["state"] or "").upper() == "DRAFT"

        refresh_files = draft_files.render(
            store, draft_id=lambda: state["id"], ensure_draft=_ensure_draft,
            editable=_may_change_files,
        )
        warn = ui.label("").style("font-size: 12.5px; color: var(--warning-text)")

        def _values() -> tuple[str, str, str, str]:
            return (
                str(from_sel.value or state["from"]).strip(),
                str(to_in.value or "").strip(),
                str(subj_in.value or "").strip(),
                str(body_in.value or "").strip(),
            )

        def _refresh_warn() -> None:
            sec = getattr(settings, "security", None)
            allow = {
                d.lower()
                for d in getattr(sec, "recipient_allowlist_domains", set()) or set()
            }
            outside = [
                _domain(r) for r in split_recipients(str(to_in.value or ""))
                if allow and _domain(r) and _domain(r) not in allow
            ]
            warn.set_text(
                f"'{', '.join(sorted(set(outside)))}' is outside the configured recipient domains."
                if outside
                else ""
            )

        to_in.on("blur", lambda _e: _refresh_warn())

        def _note_edit(body_v: str) -> bool:
            """True when the text is no longer what the agent wrote; remembered."""
            changed = bool(state["author"]) and (
                state["edited"] or body_v.strip() != state["loaded"]
            )
            if changed and state["id"] is not None and not state["edited"]:
                try:
                    store.mark_draft_human_edited(int(state["id"]))  # type: ignore[attr-defined]
                except Exception:  # noqa: BLE001
                    log.exception("could not record the owner's edit")
                state["edited"] = True
            return bool(state["edited"] or not state["author"] or changed)

        def _save() -> None:
            frm, to_addr, subject_v, body_v = _values()
            if not any((to_addr, subject_v, body_v)):
                ui.notify("Add a recipient, subject, or message before saving.", type="warning")
                return
            try:
                state["id"], state["rev"] = save_for_send(
                    store, settings, state["id"], frm, to_addr, subject_v, body_v,
                    state["about"], expect_rev=state["rev"], kind=state["kind"],
                )
                state.update({"from": frm, "to": to_addr, "subject": subject_v, "body": body_v})
                _note_edit(body_v)
                ui.notify("Draft saved locally.", type="positive")
                _saved_drafts.refresh()
            except Exception as e:  # noqa: BLE001
                log.exception("manual draft save failed")
                ui.notify(f"Save draft failed: {e}", type="negative")

        async def _confirm() -> None:
            if refresh_files.busy():
                ui.notify(draft_files.UPLOADING, type="warning")
                return
            held = presend.held_files(store, state["id"])
            if held:
                who = ", ".join(dict.fromkeys(
                    presend.agent_label(f.added_by) or "an agent" for f in held
                ))
                ui.notify(
                    f"Allow or remove the files that {who} added first.", type="warning"
                )
                return
            client = ui.context.client  # captured before any await: the page may be gone later
            frm, to_addr, subject_v, body_v = _values()
            seen: dict[str, Any] = {"flags": {}}
            ticks: dict[str, bool] = {}
            info = presend.make_confirm_info(
                store,
                recipients=to_addr,
                subject=subject_v,
                body=body_v,
                participants=[str(_value(replied, "from_addr", "") or "")] if replied is not None else (),
                author=state["author"],
                edited_by_you=(
                    bool(state["edited"]) or body_v.strip() != state["loaded"]
                    if state["author"] else True
                ),
                draft_id=state["id"],
            )

            def _collect() -> list[presend.Check]:
                ev = evaluate_compose(
                    store, settings, state["id"], frm, to_addr, subject_v, body_v
                )
                seen["flags"] = ev.flags
                return ev.checks

            async def _transmit(overridden: list[presend.Check]) -> int | None:
                saved = await run.io_bound(
                    save_for_send, store, settings, state["id"], frm, to_addr, subject_v, body_v,
                    state["about"], expect_rev=state["rev"], kind=state["kind"],
                )
                if saved is None:
                    raise RuntimeError("MailForge is stopping, so nothing was sent.")
                state["id"], state["rev"] = saved
                return await run.io_bound(
                    send_manual, store, settings, state["id"], frm, to_addr, subject_v,
                    body_v, state.get("in_reply_to"), seen["flags"], overridden,
                    info.body_hash, state["author"], bool(ticks.get("read_tick")),
                    expect_files=info.files,
                )

            def _persist(_record_id: Any) -> None:
                sent_id = state["id"]
                state.update({"id": None, "rev": None, "to": "", "subject": "", "body": "",
                              "author": None, "loaded": "", "edited": True})
                mark_manual_sent(store, int(sent_id))
                if replied is not None:
                    store.mark_replied(int(_value(replied, "id")))  # type: ignore[attr-defined]
                from .detail import learn_from_send

                learn_from_send(store, settings, int(sent_id), body_v)

            def _reset_form() -> None:
                to_in.value = subj_in.value = body_in.value = ""
                if author_lbl is not None:
                    author_lbl.set_visibility(False)
                refresh_files()
                _saved_drafts.refresh()
                _sent_history.refresh()

            result = await presend.confirm(
                title="Send this email?",
                info=info,
                body_now=lambda: str(body_in.value or "").strip(),
                facts=[
                    ("From", frm),
                    ("To", to_addr or "(nobody yet)"),
                    ("Subject", subject_v or "(none)"),
                ],
                collect=_collect,
                transmit=_transmit,
                persist=_persist,
                store=store,
                flight_key=f"draft:{state['id']}" if state["id"] is not None else None,
                ticks=ticks,
                hold=lambda: draft_files.UPLOADING if refresh_files.busy() else "",
            )
            if result is None:
                return
            presend.notify_result(
                client, result, sent_text=f"Sent to {to_addr}.", failed_prefix="Not sent"
            )
            if result.sent:
                presend.safe_ui(client, _reset_form)

        with ui.row().classes("w-full justify-end bb-toolbar").style("gap: 8px"):
            ui.label("Drafts stay on this computer. Nothing sends by itself.").style(
                "font-size: 12.5px; color: var(--text-tertiary); align-self: center"
            )
            ui.space()
            with ui.row().classes("no-wrap").style("gap: 8px"):  # they wrap as one
                ui.button("Save draft", icon="save", on_click=_save).props(
                    "outline no-caps color=primary"
                )
                ui.button("Send…", icon="send", on_click=_confirm).props(
                    "unelevated no-caps color=primary data-testid=editor-send"
                )

    @ui.refreshable
    def _saved_drafts() -> None:
        try:
            rows = list(store.list_manual_drafts())  # type: ignore[attr-defined]
        except Exception as e:  # noqa: BLE001
            log.warning("could not list manual drafts: %s", e)
            rows = []
        with ui.card().classes("w-full bb-card").style(
            "padding: 14px; max-width: 820px; gap: 8px"
        ):
            ui.label("Saved drafts").classes("mf-h")
            if not rows:
                ui.label("No saved drafts.").style("color: var(--text-secondary)")
                return

            def _delete(did: int) -> None:
                try:
                    store.delete_manual_draft(did)  # type: ignore[attr-defined]
                    if state["id"] == did:
                        state["id"] = state["rev"] = None
                        refresh_files()
                    _saved_drafts.refresh()
                    ui.notify("Saved draft deleted.", type="positive")
                except Exception as e:  # noqa: BLE001
                    ui.notify(f"Delete failed: {e}", type="negative")

            for row in rows:
                did = int(_value(row, "id"))
                with ui.element("div").classes("bb-row w-full"):
                    with ui.row().classes("w-full items-center no-wrap").style("gap: 8px"):
                        with ui.column().classes("col").style("gap: 2px; min-width: 0"):
                            ui.link(
                                theme.clean_subject(_value(row, "subject", "")),
                                _draft_url(did),
                            ).classes("bb-subject").style("font-weight: 700")
                            with ui.row().classes("items-center no-wrap").style("gap: 4px"):
                                small = "font-size: 12.5px; color: var(--text-tertiary)"
                                ui.label("To:").style(small)
                                theme.copyable_address(
                                    _value(row, "recipient", ""),
                                    str(_value(row, "recipient", "") or "(not set)"),
                                    style=small,
                                )
                                ui.label(
                                    "· "
                                    + str(_value(row, "updated_at", "") or "")[:19].replace("T", " ")
                                ).style(small)
                        ui.button(
                            icon="delete", on_click=lambda _e, i=did: ask_first(
                                "Delete this saved draft?",
                                "Its text is gone for good. This cannot be undone.",
                                "Delete draft", lambda: _delete(i),
                            )
                        ).props('flat round dense color=negative aria-label="Delete draft"')

    _saved_drafts()

    @ui.refreshable
    def _sent_history() -> None:
        try:
            rows = list(store.list_manual_drafts(state="SENT"))  # type: ignore[attr-defined]
        except Exception as e:  # noqa: BLE001
            log.warning("could not list manual sent history: %s", e)
            rows = []
        with ui.expansion(
            f"Sent by you ({len(rows)})", icon="outbox"
        ).classes("w-full bb-card").style("max-width: 820px"):
            if not rows:
                ui.label("Nothing sent from here yet.").style(
                    "color: var(--text-secondary)"
                )
                return
            for row in rows[:50]:
                with ui.row().classes("w-full items-center no-wrap").style("gap: 8px"):
                    ui.label(theme.clean_subject(_value(row, "subject", ""))).classes(
                        "col bb-clip-1"
                    )
                    theme.copyable_address(
                        _value(row, "recipient", ""),
                        str(_value(row, "recipient", "") or ""),
                        style="font-size: 12.5px; color: var(--text-tertiary)",
                    )
                    theme.badge("Sent", "success")
                    ui.label(
                        str(_value(row, "sent_at", "") or _value(row, "updated_at", ""))[:19]
                        .replace("T", " ")
                    ).style("font-size: 12.5px; color: var(--text-tertiary)")

    _sent_history()
