"""The one chokepoint every outgoing message passes through.

Three call sites transmit mail — the draft-approval page, the Compose page,
and the agent bridge's ``send`` op — and each of them used to call
:func:`mailforge.mail.smtp_sender.send_email` directly, leaving nothing behind
but audit-log lines. :func:`transmit_and_record` wraps that call so all three
produce the same durable evidence:

  1. a ``sent_messages`` row is opened BEFORE the socket, outcome ``UNKNOWN``;
  2. SMTP runs;
  3. the row is stamped ``SENT`` (with the Message-ID) or ``FAILED`` (with the
     error), or stays ``UNKNOWN`` when the connection died after the text was
     handed over — and the exception is re-raised unchanged, so every existing
     caller's failure handling still works;
  4. on success only, a copy is appended to the mailbox's IMAP Sent folder,
     best effort, recorded on the same row.

A row still reading ``UNKNOWN`` means the process died between (1) and (3), or
the server never answered.
That is a real state and the Outbox shows it as one — it is never rendered as
sent.

Security: this module transmits nothing on its own. It is called only from
code paths that have already asserted a human approval record and the
no-autosend invariant.
"""

from __future__ import annotations

import json
import logging
import smtplib
from typing import Any, Sequence

from .draft_files import OutFile

log = logging.getLogger(__name__)


def _account_for_address(settings: Any, from_addr: str) -> Any | None:
    addr = str(from_addr or "").strip().lower()
    for account in getattr(settings, "imap_accounts", []) or []:
        if str(account.username or "").strip().lower() == addr:
            return account
    return None


def _fixed_words(error: Exception) -> str:
    """What failed, in words of ours: a server's answer can name a Bcc recipient in part
    ("unknown user bob") or the address a mail is passed on to."""
    codes = sorted({int(c) for c, _text in error.recipients.values()}) if isinstance(
        error, smtplib.SMTPRecipientsRefused) else [int(error.smtp_code)] if isinstance(
        error, smtplib.SMTPResponseException) else []
    if codes:
        return f"The mail server refused it (SMTP {', '.join(map(str, codes))})."
    return f"The send failed ({type(error).__name__})."


def server_words(error: Exception) -> str:
    """The mail server's answer as a sentence, not as the library's data structure."""
    def said(text: Any) -> str:
        words = text.decode("utf-8", "replace") if isinstance(text, bytes) else str(text)
        return " ".join(words.split())

    if isinstance(error, smtplib.SMTPRecipientsRefused):
        return "The mail server refused " + "; ".join(
            f"{addr} ({code} {said(text)})" for addr, (code, text) in error.recipients.items())
    if isinstance(error, smtplib.SMTPResponseException):
        return f"The mail server refused it ({error.smtp_code} {said(error.smtp_error)})"
    return str(error)


def _error_fields(words: str, fixed: str, bcc: str) -> dict[str, str]:
    """``error_text`` is read by agents. A mail with Bcc keeps only fixed words there, and the
    server's own in ``owner_error``, which only the owner's pages show."""
    return {"error_text": fixed, "owner_error": words} if bcc else {"error_text": words}


def transmit_and_record(
    store: Any,
    settings: Any,
    *,
    smtp_cfg: Any,
    secret: Any,
    from_addr: str,
    to_addr: str,
    subject: str,
    body: str,
    html_body: str | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
    origin: str = "ui_compose",
    site_id: str | None = None,
    draft_id: int | None = None,
    authorization_id: int | None = None,
    append_to_sent_folder: bool = True,
    files: Sequence[OutFile] = (),
    cc: str = "",
    bcc: str = "",
) -> int:
    """Send one message and record it. Returns the ``sent_messages`` row id.

    Re-raises whatever :func:`send_email` raises, after marking the row FAILED.
    """
    # Imported inside the call so tests (and the security invariant tests) can
    # monkeypatch the module attribute, as they do for the direct callers.
    from . import smtp_sender

    files = tuple(files)
    if draft_id is not None:
        stored = store.list_draft_attachments(draft_id)
        if [(m.name, m.sha256) for m in stored] != [(f.name, f.sha256) for f in files]:
            raise PermissionError(
                "Send blocked: the files on this draft are not the files that were "
                "confirmed. Nothing was sent."
            )
        if any(not m.allowed for m in stored):
            raise PermissionError(
                "Send blocked: a file on this draft is not allowed yet. Nothing was sent."
            )

    record_id = 0
    try:
        record_kwargs: dict[str, Any] = dict(
            origin=origin,
            site_id=site_id,
            draft_id=draft_id,
            authorization_id=authorization_id,
        )
        if files:
            record_kwargs["files_json"] = json.dumps(
                [
                    {"name": f.name, "sha256": f.sha256, "size": len(f.content)}
                    for f in files
                ],
                ensure_ascii=False,
            )
        if cc:
            record_kwargs["cc"] = cc
        if bcc:
            record_kwargs["bcc"] = bcc
        record_id = int(store.begin_send_record(
            from_addr, to_addr, subject, body, **record_kwargs,
        ))
    except Exception as e:
        # Without the row a crash during the send would leave no trace of it.
        log.exception("could not open the outbox record; nothing was sent")
        raise RuntimeError(
            f"Nothing was sent: the send could not be recorded first ({e.__class__.__name__}). "
            "Check that the disk is not full, then try again."
        ) from e

    try:
        send_kwargs: dict[str, Any] = dict(
            smtp_cfg=smtp_cfg,
            secret=secret,
            from_addr=from_addr,
            to_addr=to_addr,
            subject=subject,
            body=body,
            in_reply_to=in_reply_to,
            references=references,
            html_body=html_body,
        )
        if files:
            send_kwargs["attachments"] = files
        if cc:
            send_kwargs["cc"] = cc
        if bcc:
            send_kwargs["bcc"] = bcc
        result = smtp_sender.send_email(**send_kwargs)
    except Exception as e:
        if record_id:
            try:
                outcome = "UNKNOWN" if smtp_sender.outcome_unknown(e) else "FAILED"
                store.finish_send_record(record_id, outcome, **_error_fields(server_words(e), _fixed_words(e), bcc))
            except Exception:  # noqa: BLE001
                log.exception("could not record send failure")
        raise

    message_id = str(getattr(result, "message_id", "") or "")
    raw = getattr(result, "raw", b"") or b""
    if record_id:
        try:
            refused = list(getattr(result, "refused", ()) or ())
            store.finish_send_record(
                record_id, "SENT", smtp_message_id=message_id or None,
                **(_error_fields(
                    f"The mail server refused these recipients: {', '.join(refused)}",
                    f"The mail server refused {len(refused)} of the recipients.", bcc) if refused else {}),
            )
        except Exception:  # noqa: BLE001
            log.exception("could not record send success")

    if record_id and append_to_sent_folder:
        _append_copy(store, settings, record_id, from_addr, raw)
    return record_id


def _append_copy(
    store: Any, settings: Any, record_id: int, from_addr: str, raw: bytes
) -> None:
    """Best-effort IMAP Sent-folder copy; a failure is a note, not a send error."""
    account = _account_for_address(settings, from_addr)
    if account is None:
        _note(store, record_id, "SKIPPED", "", "no configured IMAP mailbox for this sender")
        return
    if not raw:
        _note(store, record_id, "SKIPPED", "", "no raw message bytes available")
        return
    try:
        from .sent_append import append_to_sent
        from .sent_sync import look_now

        status, folder, note = append_to_sent(account, raw)
        look_now.set()  # the files of this mail are opened from that copy
    except Exception as e:  # noqa: BLE001
        status, folder, note = "FAILED", "", str(e)[:200]
    _note(store, record_id, status, folder, note)


def _note(store: Any, record_id: int, status: str, folder: str, note: str) -> None:
    try:
        store.record_send_append(record_id, status, folder=folder or None, note=note or None)
    except Exception:  # noqa: BLE001
        log.exception("could not record Sent-folder append status")
