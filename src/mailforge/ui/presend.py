"""The pre-send check popup, shared by the draft page and Compose.

Nothing leaves MailForge without passing through :func:`confirm`. It shows the
owner a short list of checks (ticks and warnings) before the Send button, and
lets them override the *soft* ones with an explicit tick-box. *Hard* checks
(an empty message, a blocked domain, a deleted source email, ...) can never be
overridden: they hide the Send button.

The module is split so the important parts need no browser to test:

* :func:`collect_checks` / :func:`evaluate` build the list (pure, no UI).
* :func:`run_send` does the transmit and the bookkeeping around it. The
  ``try`` covers the transmit ONLY. Once the mail has gone out, nothing that
  fails afterwards (a closed page, a dead notification slot, a store hiccup)
  can turn the send back into "failed" or put the draft back in the queue.
* :func:`confirm` is the dialog. It stays open while sending and runs the
  send as a shielded task, so closing the tab mid-send cannot interrupt the
  bookkeeping.
* :func:`safe_ui` / :func:`safe_notify` make UI feedback after an ``await``
  harmless when the page is gone.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import logging
import re
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import getaddresses
from typing import Any, Awaitable, Callable, Iterable

from nicegui import run, ui

from ..db.draft_work_store import draft_author  # noqa: F401 - the pages use presend.draft_author
from ..llm.frames import strip_format_chars
from ..mail.draft_files import DraftFile, OutFile, hide_addresses, size_label
from ..security import run_output_guardrails
from ..security.inbound_screening import ai_may_read

log = logging.getLogger(__name__)

PLACEHOLDER = re.compile(r"\{\{\s*[a-zA-Z0-9_]+\s*\}\}")
_ADDRESS = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+$")

_PII_NAMES = {
    "PHONE_NUMBER": "a phone number",
    "EMAIL_ADDRESS": "an email address",
    "CREDIT_CARD": "a card number",
    "IBAN_CODE": "a bank account number",
    "US_SSN": "a social security number",
    "IP_ADDRESS": "an IP address",
    "LOCATION": "a street address or place",
    "PERSON": "a person's name",
    "URL": "a web address",
    "DATE_TIME": "a date",
}


# --------------------------------------------------------------------------- #
# Checks
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Check:
    """One row of the popup. ``overridable`` only matters when it failed."""

    id: str
    label: str
    passed: bool
    detail: str = ""
    overridable: bool = True

    @property
    def blocking(self) -> bool:
        return (not self.passed) and (not self.overridable)

    @property
    def warning(self) -> bool:
        return (not self.passed) and self.overridable


@dataclass
class Evaluation:
    checks: list[Check]
    flags: dict[str, Any] = field(default_factory=dict)


def hard_failures(checks: Iterable[Check]) -> list[Check]:
    return [c for c in checks if c.blocking]


def warnings(checks: Iterable[Check]) -> list[Check]:
    return [c for c in checks if c.warning]


def signature(checks: Iterable[Check]) -> tuple[tuple[str, bool, str], ...]:
    """What the owner actually saw; used to notice a change before sending."""
    return tuple((c.id, c.passed, c.detail) for c in checks)


def split_recipients(value: str) -> list[str]:
    """Comma/semicolon-separated recipient field -> individual addresses.

    Display names are tolerated (``Name <a@b>`` -> ``a@b``); every returned
    entry is checked individually so a block-listed domain cannot hide behind
    an allowed one in the same field.
    """
    out: list[str] = []
    for part in re.split(r"[,;]", value or ""):
        part = part.strip()
        if not part:
            continue
        if "<" in part and part.endswith(">"):
            part = part[part.rfind("<") + 1 : -1].strip()
        out.append(part)
    return out


def _plain(addr: str) -> bool:
    """True when a mail program reads ``addr`` as exactly this one address, and a person
    can see all of it (no invisible or direction-changing character in it)."""
    if not addr.isprintable() or strip_format_chars(addr) != addr or not _ADDRESS.match(addr):
        return False
    try:  # as the outgoing message will hold it: an encoded word would be decoded there
        built = EmailMessage()
        built["To"] = addr
        return [a.addr_spec for a in built["To"].addresses] == [addr] == [a for _n, a in getaddresses([addr])]
    except Exception:  # noqa: BLE001 - the email package cannot write it: not an address
        return False


def wire_recipients(value: str) -> str:
    """The To line for exactly the addresses the Send confirm lists.

    The field itself must not go out: a mail library reads ``eve@x <bob@y>`` as eve
    where the confirm shows bob, and stops at a ``;`` and drops who comes after it."""
    addrs = split_recipients(value)
    if not addrs or not all(_plain(a) for a in addrs):
        raise PermissionError(
            "Send blocked: the recipient is not a plain email address. Write addresses like "
            "name@example.com, separated by commas."
        )
    return ", ".join(addrs)


def address_fields(to: str, cc: str = "", bcc: str = "") -> tuple[list[str], list[str], list[str]]:
    """The addresses of To, Cc and Bcc; one that is in several goes once, in the first."""
    seen: set[str] = set()
    out: tuple[list[str], list[str], list[str]] = ([], [], [])
    for field_no, value in enumerate((to, cc, bcc)):
        for addr in split_recipients(value):
            if addr.lower() not in seen:
                seen.add(addr.lower())
                out[field_no].append(addr)
    return out


def _domain(addr: str) -> str:
    return addr.rsplit("@", 1)[-1].strip().lower() if "@" in addr else ""


def _value(row: Any, name: str, default: Any = None) -> Any:
    try:
        return row[name]
    except (KeyError, IndexError, TypeError):
        return getattr(row, name, default)


def _pii_text(types: Iterable[str]) -> str:
    return ", ".join(_PII_NAMES.get(str(t), str(t).replace("_", " ").lower()) for t in types)


def _security_with_domains(security: Any, domains: set[str]) -> Any:
    merged = set(getattr(security, "recipient_allowlist_domains", set()) or set()) | domains
    try:
        return security.model_copy(update={"recipient_allowlist_domains": merged})
    except AttributeError:
        clone = copy.copy(security)
        clone.recipient_allowlist_domains = merged
        return clone


def _gate_checks(
    store: Any,
    settings: Any,
    *,
    recipients: list[str],
    subject: str,
    body: str,
    source_message_id: int | None,
    draft_state: str | None,
    sendable_states: Iterable[str],
    rate: tuple[bool, int] | None,
    sender_ok: bool | None,
    require_subject: bool,
    has_to: bool,
) -> list[Check]:
    sec = getattr(settings, "security", None)
    out: list[Check] = []

    approval_ok = bool(getattr(sec, "require_human_approval", False)) and not bool(
        getattr(sec, "autosend_allowed", False)
    )
    out.append(
        Check(
            "approval_rules",
            "MailForge is set to ask you before sending",
            approval_ok,
            "" if approval_ok else
            "A security setting would let mail go out without you. Fix it in Settings first.",
            overridable=False,
        )
    )
    if sender_ok is not None:
        out.append(
            Check(
                "sender_ok",
                "Sending from one of your mailboxes",
                sender_ok,
                "" if sender_ok else "That sender isn't one of your set-up mailboxes.",
                overridable=False,
            )
        )

    bad = [r for r in recipients if not _plain(r) or "." not in _domain(r)]
    valid = has_to and not bad
    out.append(
        Check(
            "recipient_valid",
            "The recipient address looks right",
            valid,
            "" if valid else (
                "Add who this is going to." if not has_to
                else "These don't look like email addresses: " + ", ".join(bad)
            ),
            overridable=False,
        )
    )
    block = {d.lower() for d in getattr(sec, "recipient_block_domains", set()) or set()}
    blocked = sorted({_domain(r) for r in recipients if _domain(r) in block})
    out.append(
        Check(
            "recipient_not_blocked",
            "The recipient isn't on your block list",
            not blocked,
            "" if not blocked else "You've blocked mail to: " + ", ".join(blocked),
            overridable=False,
        )
    )
    out.append(
        Check(
            "body_present",
            "The message isn't empty",
            bool(body.strip()),
            "" if body.strip() else "Write something in the message first.",
            overridable=False,
        )
    )
    left = sorted(set(PLACEHOLDER.findall(subject + "\n" + body)))
    out.append(
        Check(
            "no_placeholders",
            "No template blanks left to fill in",
            not left,
            "" if not left else "Still to fill in: " + ", ".join(left),
            overridable=False,
        )
    )
    if require_subject:
        out.append(
            Check(
                "subject_present",
                "The email has a subject",
                bool(subject.strip()),
                "" if subject.strip() else "The subject line is empty.",
            )
        )
    if rate is not None:
        ok, limit = rate
        out.append(
            Check(
                "rate_limit",
                "You're under the hourly sending limit",
                ok,
                "" if ok else f"You've reached {limit} sends this hour. Try again later.",
                overridable=False,
            )
        )
    if draft_state is not None:
        ok = str(draft_state).upper() in {s.upper() for s in sendable_states}
        out.append(
            Check(
                "draft_sendable",
                "This draft is ready to send",
                ok,
                "" if ok else f"This draft is {str(draft_state).lower()}, so it can't be sent.",
                overridable=False,
            )
        )
    if source_message_id is not None:
        source = None
        try:
            source = store.get_message(int(source_message_id))
        except Exception as e:  # noqa: BLE001
            log.warning("presend: source lookup failed: %s", e)
        if source is not None:
            withheld = bool(_value(source, "quarantined", 0)) or not ai_may_read(
                _value(source, "screening_status", "UNSCREENED")
            )
            out.append(
                Check(
                    "source_readable",
                    "The email you're replying to isn't held back",
                    not withheld,
                    "" if not withheld else
                    "That email is quarantined or held back by screening, so no reply can go out.",
                    overridable=False,
                )
            )
            gone = bool(_value(source, "trashed", 0)) or bool(_value(source, "purged_at", None))
            out.append(
                Check(
                    "source_not_deleted",
                    "The email you're replying to is still in your mailbox",
                    not gone,
                    "" if not gone else
                    "That email is in the Trash or deleted. Restore it first if you want to reply.",
                    overridable=False,
                )
            )
    return out


def _guard_checks(report: Any) -> list[Check]:
    reasons = [str(r) for r in (report.reasons or [])]
    flags = report.flags or {}
    buckets: dict[str, list[str]] = {
        k: [] for k in ("secrets", "pii", "urls", "cross", "a", "b", "c", "d", "content")
    }
    for r in reasons:
        low = r.lower()
        m = re.match(r"^\(([abcd])\)", low)
        if m:
            buckets[m.group(1)].append(r)
        elif low.startswith("secrets"):
            buckets["secrets"].append(r)
        elif "pii" in low:
            buckets["pii"].append(r)
        elif low.startswith("url blocked"):
            buckets["urls"].append(r)
        elif "thread" in low:
            buckets["cross"].append(r)
        else:
            buckets["content"].append(r)

    secrets_found = [str(s) for s in flags.get("secrets") or []]
    pii_found = [str(s) for s in flags.get("pii") or []]
    # Rule (d) is the same secrets/PII test seen from the policy engine, so it
    # shares the two rows above instead of repeating them.
    secrets_bad = bool(secrets_found or buckets["secrets"] or any("secrets" in r for r in buckets["d"]))
    pii_bad = bool(pii_found or buckets["pii"] or any("PII" in r for r in buckets["d"]))
    urls = flags.get("urls") if isinstance(flags.get("urls"), dict) else {}
    blocked_urls = [str(u) for u in (urls.get("blocked") or [])]
    cross = flags.get("crossthread") if isinstance(flags.get("crossthread"), dict) else {}
    cross_bad = bool(buckets["cross"] or cross.get("leaked_thread_ids"))
    # "explicitly blocked" is the block-list hard gate's job, not a soft rule.
    rule_b = [r for r in buckets["b"] if "explicitly blocked" not in r]

    def row(cid: str, label: str, bad: bool, detail: str) -> Check:
        return Check(cid, label, not bad, detail if bad else "")

    return [
        row("secrets", "No passwords or keys in the message", secrets_bad,
            "Looks like it contains: " + (", ".join(secrets_found) or "a secret") + "."),
        row("pii", "No personal details in the message", pii_bad,
            "Looks like it contains " + (_pii_text(pii_found) or "personal details") + "."),
        row("content", "The wording looks safe", bool(buckets["content"]),
            "; ".join(buckets["content"][:3])),
        row("links", "Links are on your allowed list", bool(buckets["urls"] or blocked_urls),
            "Not allowed: " + ", ".join(blocked_urls or buckets["urls"][:3])),
        # Shown only when there was something to compare with: a tick means it was checked.
        *([row("other_threads", "Nothing copied from someone else's emails", cross_bad,
               "; ".join(buckets["cross"][:2]) or "Text matches another conversation.")]
          if cross_bad or cross.get("compared") else []),
        row("rule_a", "You've dealt with this person before", bool(buckets["a"]),
            "This address isn't in the conversation, your contacts or your allowed list."),
        row("rule_b", "The recipient's domain is on your allowed list", bool(rule_b),
            "This domain isn't on your allowed list yet."),
        row("rule_c", "Not sent right after reading untrusted content", bool(buckets["c"]),
            "; ".join(buckets["c"][:1])),
    ]


def evaluate(
    store: Any,
    settings: Any,
    *,
    recipients: str,
    subject: str,
    body: str,
    site_id: str | None = None,
    thread_id: str = "",
    participants: Iterable[str] = (),
    source_message_id: int | None = None,
    draft_state: str | None = None,
    sendable_states: Iterable[str] = ("DRAFT", "PENDING"),
    rate: tuple[bool, int] | None = None,
    sender_ok: bool | None = None,
    relax_recipient_rules: bool = False,
    require_subject: bool = False,
    scan_subject: bool = False,
    bridge: Any = None,
    draft_id: int | None = None,
    cc: str = "",
    bcc: str = "",
) -> Evaluation:
    """Run every check once. Never raises: a crashing guard is itself a row."""
    to_list, cc_list, bcc_list = address_fields(recipients, cc, bcc)
    addrs = [*to_list, *cc_list, *bcc_list]
    checks = _gate_checks(
        store,
        settings,
        recipients=addrs,
        subject=subject,
        body=body,
        source_message_id=source_message_id,
        draft_state=draft_state,
        sendable_states=sendable_states,
        rate=rate,
        sender_ok=sender_ok,
        require_subject=require_subject,
        has_to=bool(to_list),
    )
    sec = getattr(settings, "security", settings)
    people = {a.lower() for a in participants}
    checks.extend(_first_contact_checks(store, addrs, people))
    checks.extend(_earlier_attempt_checks(store, draft_id))
    if relax_recipient_rules and addrs:
        # A brand-new email from the owner: its own recipients count as known
        # (rules a/b bind *replies* to people already in the conversation).
        sec = _security_with_domains(sec, {_domain(a) for a in addrs if _domain(a)})
        people |= {a.lower() for a in addrs}
    text = (subject + "\n" + body) if scan_subject else body
    flags: dict[str, Any] = {}
    try:
        report = run_output_guardrails(
            {
                "recipient": addrs[0] if addrs else "",
                "subject": subject,
                "body": text,
                "thread_id": thread_id,
            },
            {"recipient": addrs[0] if addrs else "", "thread_participants": people,
             "site_id": site_id},
            store,
            sec,
            bridge,
        )
        checks.extend(_guard_checks(report))
        flags = dict(report.flags or {})
    except Exception as e:  # noqa: BLE001
        log.exception("pre-send guardrails could not run")
        checks.append(
            Check(
                "guardrails_ran",
                "The safety checks ran",
                False,
                f"They couldn't run ({str(e)[:120]}). Nothing in the message has been checked.",
            )
        )
    return Evaluation(checks, flags)


def _first_contact_checks(store: Any, addrs: list[str], people: set[str]) -> list[Check]:
    """A soft warning for an address never written to before: no SENT record to
    it in our own sent history (the allowlist is NOT used: the drafter fills it
    automatically) and not someone who wrote in this thread. The owner clears it with the ordinary tick; no
    typing, and it is never a hard gate."""
    new: list[str] = []
    for a in addrs:
        if a.lower() in people:
            continue
        try:
            known = bool(store.has_sent_to(a))
        except Exception:  # noqa: BLE001
            known = False
        if not known:
            new.append(a)
    if not new:
        return []
    return [
        Check(
            "first_contact",
            "You've emailed this address before",
            False,
            "You haven't emailed this address before: " + ", ".join(new)
            + ". Check it's the right person.",
        )
    ]


def _earlier_attempt_checks(store: Any, draft_id: int | None) -> list[Check]:
    """A warning when an earlier send of this draft was cut off with its result
    unknown: sending again may deliver the mail twice."""
    if draft_id is None or not _attempt_unknown(store, draft_id):
        return []
    return [
        Check(
            "earlier_attempt",
            "This hasn't been sent already",
            False,
            "An earlier try to send this, or another reply to the same mail, was cut off, and MailForge can't tell if it went out. "
            "Look in your Sent folder first, or it may arrive twice.",
        )
    ]


def _attempt_unknown(store: Any, draft_id: int) -> bool:
    lookup = getattr(store, "send_outcome_unknown", None)
    return bool(lookup(int(draft_id))) if callable(lookup) else False


def refuse_if_delivered(store: Any, draft_id: int) -> None:
    """No draft goes out twice, whatever state it is in: the outbox record decides."""
    if store.delivered_at(int(draft_id)) is not None:
        raise RuntimeError("This email was already sent, so it was not sent twice.")


def require_attempt_ack(store: Any, draft_id: int, overridden: Iterable[Check]) -> None:
    """The send path's own guard behind the ``earlier_attempt`` warning."""
    if _attempt_unknown(store, draft_id) and "earlier_attempt" not in {c.id for c in overridden}:
        raise RuntimeError(
            "An earlier try to send this may have gone out, so nothing was sent. "
            "Press Send again and read the warning."
        )


class SendUnknown(RuntimeError):
    """The mail may or may not have gone out: never report it as "not sent"."""


def raise_if_unknown(error: Exception) -> None:
    """Raise :class:`SendUnknown` when the mail may be out although the send failed (the
    outbox row then stays UNKNOWN, see :mod:`mailforge.mail.outbox`)."""
    from ..mail.smtp_sender import outcome_unknown

    if not outcome_unknown(error):
        return
    raise SendUnknown(
        "The connection to the mail server dropped after the message was handed over, so it may "
        "or may not have gone out. Look in your Sent folder before you send it again. "
        "The draft is kept."
    ) from error


def collect_checks(*args: Any, **kwargs: Any) -> list[Check]:
    return evaluate(*args, **kwargs).checks


def record_override(
    store: Any,
    *,
    draft_id: int | None,
    recipient: str,
    overridden: Iterable[Check],
    bcc: str = "",
) -> list[str]:
    """Audit that the owner sent anyway. Raises on failure, so the send aborts
    (a send past a warning with no evidence of who allowed it must not happen).
    Bcc addresses are not named in it, only counted. Returns the overridden check ids."""
    from ..audit.log import AuditLog

    items = list(overridden)
    ids = [c.id for c in items]
    if not ids:
        return ids
    site_id = None
    try:
        if draft_id is not None:
            site_id = store.get_draft(int(draft_id))["site_id"]
    except Exception:  # noqa: BLE001 — the site tag is for the brief only
        site_id = None
    hidden = ", ".join(split_recipients(bcc))
    detail = {
        "action": "guardrail_override",
        "site_id": site_id,
        "draft_id": draft_id,
        "recipient": hide_addresses(recipient, hidden),
        "overridden": ids,
        "reasons": [hide_addresses(c.detail or c.label, hidden) for c in items],
    }
    if hidden:
        detail["bcc_count"] = len(split_recipients(bcc))
    AuditLog(store).record(
        actor="user",
        event="approval",
        subject_table="drafts" if draft_id is not None else None,
        subject_id=draft_id,
        detail=detail,
    )
    return ids


# --------------------------------------------------------------------------- #
# Sending, without ever letting UI trouble undo it
# --------------------------------------------------------------------------- #
@dataclass
class SendResult:
    status: str  # "sent" | "failed"
    error: str = ""
    record_id: int | None = None
    persist_error: str = ""
    copy_warning: str = ""
    unknown: bool = False  # it may have gone out; ``status`` is still "failed"

    @property
    def sent(self) -> bool:
        return self.status == "sent"


def append_warning(store: Any, record_id: int | None) -> str:
    """Plain-English note when the Sent-folder copy did not happen, else ''."""
    if not record_id:
        return ""
    try:
        row = store.get_sent_message(int(record_id))
    except Exception:  # noqa: BLE001
        log.exception("could not read the Sent-folder status")
        return "Sent. MailForge couldn't confirm whether the copy reached your Sent folder."
    if row is None:
        return ""
    refused = str(_value(row, "owner_error", "") or _value(row, "error_text", "") or "").strip()
    if refused:  # the server took the mail for some recipients and refused others
        return f"Sent, but not to everyone. {refused}"
    status = str(_value(row, "imap_append", "") or "").upper()
    if status not in {"FAILED", "SKIPPED"}:
        return ""
    note = str(_value(row, "imap_note", "") or "").strip()
    return f"Sent. The copy did not reach your Sent folder{': ' + note if note else '.'}"


async def run_send(
    transmit: Callable[[], Awaitable[Any]],
    *,
    persist: Callable[[Any], None] | None = None,
    on_failed: Callable[[Exception], None] | None = None,
    store: Any = None,
) -> SendResult:
    """Transmit, then do the bookkeeping. Only ``transmit`` is allowed to fail.

    ``transmit`` returns the outbox record id. Everything after it returns is best
    effort and reported, never raised. No id is not a delivery: the UI's thread helper
    answers None when MailForge is stopping, with the send still running or never begun.
    """
    try:
        record_id = await transmit()
        if not isinstance(record_id, int):
            log.warning("a send was cut off because MailForge is stopping; its outbox record says how it ended")
            return SendResult("failed", unknown=True, error=(
                "MailForge is stopping, so it can't say whether this went out. After the restart, look "
                "under Sent before you send it again. The draft is kept."))
    except Exception as e:  # noqa: BLE001
        log.warning("send failed: %s", type(e).__name__)  # the text can name a Bcc address
        if on_failed is not None:
            try:
                on_failed(e)
            except Exception:  # noqa: BLE001
                log.exception("could not record the send failure")
        from ..mail.problems import server_words

        return SendResult("failed", error=server_words(e), unknown=isinstance(e, SendUnknown))
    result = SendResult("sent", record_id=record_id)
    if persist is not None:
        try:
            persist(record_id)
        except Exception as e:  # noqa: BLE001
            log.exception("mail was sent but the draft could not be marked sent")
            result.persist_error = str(e)
    result.copy_warning = append_warning(store, result.record_id)
    return result


def stay_on_page(result: "SendResult") -> bool:
    """True when the sender must keep reading this page after a send, because a
    sticky warning is showing and leaving would wipe it."""
    return bool(result.copy_warning or result.persist_error)


_OPEN_DIALOGS: set[str] = set()


def begin_dialog(page_id: str) -> bool:
    """Claim the one pre-send dialog a page may have. ``False`` = already open
    (a double click), so the caller must not open a second one."""
    if page_id in _OPEN_DIALOGS:
        return False
    _OPEN_DIALOGS.add(page_id)
    return True


def end_dialog(page_id: str) -> None:
    _OPEN_DIALOGS.discard(page_id)


_FLIGHTS: set[str] = set()


def claim_flight(keys: Iterable[str]) -> bool:
    """Single-flight guard: claim every key or none. ``False`` = one of them is
    already sending, so a second click or event must not transmit. Runs on the
    event loop, so check-and-add is atomic."""
    keys = list(keys)
    if any(k in _FLIGHTS for k in keys):
        return False
    _FLIGHTS.update(keys)
    return True


def release_flight(keys: Iterable[str]) -> None:
    _FLIGHTS.difference_update(keys)


_TASKS: set[asyncio.Future] = set()


def start_send(coro: Awaitable[SendResult]) -> asyncio.Future:
    """Run the send as its own task, held by a strong reference so it survives
    the page (and the handler awaiting it) going away."""
    task = asyncio.ensure_future(coro)
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return task


# --------------------------------------------------------------------------- #
# Harmless UI feedback
# --------------------------------------------------------------------------- #
def safe_ui(client: Any, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run a UI call inside the page's client; log instead of raising when the
    page is gone (closed tab, deleted slot)."""
    try:
        with client:
            return fn(*args, **kwargs)
    except Exception as e:  # noqa: BLE001
        log.info("UI update skipped (page is gone?): %s", e)
        return None


def safe_notify(client: Any, message: str, **kwargs: Any) -> None:
    safe_ui(client, ui.notify, message, **kwargs)


def notify_result(client: Any, result: SendResult, *, sent_text: str, failed_prefix: str) -> None:
    """Report the outcome the same way on both send paths."""
    if result.sent:
        safe_notify(client, sent_text, type="positive")
        if result.copy_warning:
            safe_notify(client, result.copy_warning, type="warning", timeout=0, close_button=True)
        if result.persist_error:
            safe_notify(
                client,
                "The email was sent, but MailForge couldn't update the draft record "
                f"({result.persist_error[:120]}). Don't send it again.",
                type="warning", timeout=0, close_button=True,
            )
    elif result.unknown:
        safe_notify(client, result.error, type="warning", timeout=0, close_button=True)
    else:
        safe_notify(client, f"{failed_prefix}: {result.error}", type="negative",
                    timeout=0, close_button=True)


# --------------------------------------------------------------------------- #
# What the Send confirm shows (pure, no UI)
# --------------------------------------------------------------------------- #
PREVIEW_LINES = 6
PREVIEW_CHARS = 500


def body_digest(body: str) -> str:
    """Fingerprint of the exact text. The confirm shows it, and the send path
    refuses to transmit text whose fingerprint differs (no swap after review)."""
    import hashlib

    return hashlib.sha256(str(body or "").encode("utf-8")).hexdigest()


def preview_text(
    body: str, lines: int = PREVIEW_LINES, chars: int = PREVIEW_CHARS, *, full: bool = False
) -> str:
    """The first lines of the body, for the confirm (cut with an ellipsis).
    ``full`` = the whole text (an agent's draft is read in full before it goes)."""
    text = str(body or "").strip()
    if full:
        return text
    head = "\n".join(text.splitlines()[:lines])
    cut = len(head) < len(text) or len(head) > chars
    return head[:chars].rstrip() + (" ..." if cut else "")


def agent_label(author: str | None) -> str:
    """``agent:mailreader`` -> ``mailreader``; a human draft -> ``""``."""
    a = str(author or "").strip()
    return a.split(":", 1)[1].strip() if a.startswith("agent:") and ":" in a else (
        a if a and a != "human" else ""
    )


def first_time_recipients(
    store: Any, addrs: Iterable[str], participants: Iterable[str] = ()
) -> list[str]:
    """Addresses never written to before: no SENT record to them and not someone
    who wrote in this thread (the same test as the ``first_contact`` check)."""
    people = {p.lower() for p in participants}
    out: list[str] = []
    for a in addrs:
        if a.lower() in people:
            continue
        try:
            known = bool(store.has_sent_to(a))
        except Exception:  # noqa: BLE001
            known = False
        if not known:
            out.append(a)
    return out


@dataclass(frozen=True)
class ConfirmInfo:
    """Everything the Send confirm shows about the message, fixed when it opens."""

    recipients: tuple[str, ...]
    first_time: frozenset[str]
    subject: str
    body: str
    body_hash: str
    preview: str
    agent: str = ""  # who wrote the draft, "" for the owner
    edited_by_you: bool = True
    needs_read_tick: bool = False
    files: tuple[DraftFile, ...] = ()
    cc: tuple[str, ...] = ()
    bcc: tuple[str, ...] = ()


def make_confirm_info(
    store: Any,
    *,
    recipients: str,
    subject: str,
    body: str,
    participants: Iterable[str] = (),
    author: str | None = None,
    edited_by_you: bool = True,
    draft_id: int | None = None,
    cc: str = "",
    bcc: str = "",
) -> ConfirmInfo:
    to_list, cc_list, bcc_list = address_fields(recipients, cc, bcc)
    first = first_time_recipients(store, [*to_list, *cc_list, *bcc_list], participants)
    agent = agent_label(author)
    files = tuple(store.list_draft_attachments(int(draft_id))) if draft_id is not None else ()
    return ConfirmInfo(
        recipients=tuple(to_list),
        cc=tuple(cc_list),
        bcc=tuple(bcc_list),
        first_time=frozenset(a.lower() for a in first),
        subject=subject,
        body=body,
        body_hash=body_digest(body),
        preview=preview_text(body, full=bool(agent)),
        agent=agent,
        edited_by_you=bool(edited_by_you),
        # An agent's text to someone the owner never wrote to is the way a
        # message could carry data out unread: it needs one more tick.
        needs_read_tick=bool(agent and first),
        files=files,
    )


def send_enabled(
    info: ConfirmInfo | None,
    checks: Iterable[Check],
    *,
    ack: bool,
    read_tick: bool,
    sending: bool = False,
) -> bool:
    """Whether "Send now" may be pressed (the dialog and its tests share this)."""
    checks = list(checks)
    if sending or hard_failures(checks):
        return False
    if warnings(checks) and not ack:
        return False
    if info is not None and info.needs_read_tick and not read_tick:
        return False
    return True


def check_body_hash(body: str, expected: str | None) -> None:
    """Raise when the text about to go out is not the text the owner confirmed."""
    if expected is not None and body_digest(body) != expected:
        raise PermissionError(
            "Send blocked: the text changed after you confirmed it. Nothing was sent."
        )


def confirmed_files(store, draft_id, expected=()):
    """The bytes to send, read once. Refuses unless they are exactly the files the owner confirmed.
    ``expected`` is empty by default: a caller that forgets it cannot send a draft with files."""
    got = store.draft_attachments_content(int(draft_id))
    for meta, content in got:
        if hashlib.sha256(content).hexdigest() != meta.sha256:
            raise PermissionError(
                f"Send blocked: the stored copy of {meta.name} is damaged. Nothing was sent."
            )
    if any(not m.allowed for m, _ in got):
        raise PermissionError(
            "Send blocked: a file that an agent added is not allowed yet. Nothing was sent."
        )
    if tuple(m for m, _ in got) != tuple(expected):
        raise PermissionError(
            "Send blocked: the files on this draft changed after you confirmed it. "
            "Nothing was sent. Press Send again to see them."
        )
    return tuple(OutFile(m.name, m.sha256, c) for m, c in got)


def held_files(store, draft_id) -> list[DraftFile]:
    """Files an agent added that the owner has not allowed yet."""
    if draft_id is None:
        return []
    return [m for m in store.list_draft_attachments(int(draft_id)) if not m.allowed]


# --------------------------------------------------------------------------- #
# The dialog
# --------------------------------------------------------------------------- #
async def confirm(
    *,
    title: str,
    facts: list[tuple[str, str]],
    collect: Callable[[], list[Check]],
    transmit: Callable[[list[Check]], Awaitable[Any]],
    persist: Callable[[Any], None] | None = None,
    on_failed: Callable[[Exception], None] | None = None,
    store: Any = None,
    flight_key: str | None = None,
    info: ConfirmInfo | None = None,
    body_now: Callable[[], str] | None = None,
    ticks: dict[str, bool] | None = None,
    hold: Callable[[], str] | None = None,
) -> SendResult | None:
    """Show the checks, let the owner decide, and send. ``None`` = not sent
    (cancelled, or the checks changed and the owner must look again).

    ``flight_key`` (e.g. ``draft:12``) is a single-flight guard on top of the
    per-page one: while a send holds it, no other dialog may transmit.

    ``hold`` names what is still going on (an upload); while it does, "Send now"
    sends nothing.

    ``collect`` is called off the event loop and must not touch the UI.
    ``transmit(overridden)`` is the only code whose failure means "not sent".
    """
    client = ui.context.client
    page_id = str(getattr(client, "id", id(client)))
    if not begin_dialog(page_id):
        return None  # a double click: the first dialog is still open
    try:
        return await _confirm_dialog(
            client, title=title, facts=facts, collect=collect, transmit=transmit,
            persist=persist, on_failed=on_failed, store=store,
            flight_keys=[f"page:{page_id}"] + ([flight_key] if flight_key else []),
            info=info, body_now=body_now, ticks=ticks, hold=hold,
        )
    finally:
        end_dialog(page_id)


async def _confirm_dialog(
    client: Any,
    *,
    title: str,
    facts: list[tuple[str, str]],
    collect: Callable[[], list[Check]],
    transmit: Callable[[list[Check]], Awaitable[Any]],
    persist: Callable[[Any], None] | None,
    on_failed: Callable[[Exception], None] | None,
    store: Any,
    flight_keys: list[str],
    info: ConfirmInfo | None = None,
    body_now: Callable[[], str] | None = None,
    ticks: dict[str, bool] | None = None,
    hold: Callable[[], str] | None = None,
) -> SendResult | None:
    loop = asyncio.get_running_loop()
    done: asyncio.Future = loop.create_future()
    st: dict[str, Any] = {"phase": "checking", "checks": [], "notice": ""}

    def _finish(value: SendResult | None) -> None:
        if not done.done():
            done.set_result(value)
        safe_ui(client, dialog.close)

    with ui.dialog().props("persistent") as dialog, ui.card().style(
        "gap: 10px; width: min(580px, 92vw); max-width: 92vw"
    ):
        ui.label(title).style("font-weight: 700; font-size: 18px")
        if info is not None and info.agent:
            with ui.column().classes("w-full").style(
                "gap: 0; padding: 8px 10px; border-radius: var(--radius-md); background: var(--surface-3, #f3f3f3)"
            ).props("data-testid=presend-agent"):
                ui.label(f"Written by {info.agent}").style("font-size: 13.5px; font-weight: 700")
                if not info.edited_by_you:
                    ui.label("Not edited by you.").style(
                        "font-size: 12.5px; color: var(--text-secondary)"
                    )
        with ui.column().classes("w-full").style("gap: 2px"):
            for caption, text in facts:
                if caption == "To" and info is not None and info.recipients:
                    listed = [(label, a) for label, group in (
                        ("To", info.recipients), ("Cc", info.cc), ("Bcc", info.bcc)) for a in group]
                    for label, addr in listed:
                        with ui.row().classes("items-center no-wrap").style("gap: 8px"):
                            ui.label(f"{label}: {addr}").style(
                                "font-size: 16px; font-weight: 800; overflow-wrap: anywhere"
                            ).props("data-testid=presend-recipient")
                            if addr.lower() in info.first_time:
                                ui.badge("first time", color="warning").props(
                                    "data-testid=presend-first-time"
                                )
                    continue
                if caption == "To":  # the recipient is the one fact to get right
                    ui.label(f"To: {text}").style(
                        "font-size: 16px; font-weight: 800; overflow-wrap: anywhere"
                    ).props("data-testid=presend-recipient")
                    continue
                ui.label(f"{caption}: {text}").style(
                    "font-size: 13px; color: var(--text-secondary); overflow-wrap: anywhere"
                )
        if info is not None:
            ui.label(info.preview or "(empty)").style(
                "white-space: pre-wrap; font-size: 13px; padding: 8px 10px; width: 100%; "
                "border-left: 3px solid var(--border, #bbb); overflow-wrap: anywhere"
                + ("; max-height: 40vh; overflow-y: auto" if info.agent else "")
            ).props(f"data-testid=presend-body data-body-hash={info.body_hash}")
        if info is not None and info.files:
            total = sum(f.size for f in info.files)
            with ui.column().classes("w-full").style("gap: 3px").props(
                "data-testid=presend-files"
            ):
                count = len(info.files)
                ui.label(
                    f"{count} file{'s' if count != 1 else ''}, {size_label(total)}"
                ).style("font-size: 13px; font-weight: 700")
                for f in info.files:
                    with ui.row().classes("w-full items-center no-wrap").style("gap: 8px"):
                        ui.label(f.name).style(
                            "font-size: 13px; overflow-wrap: anywhere"
                        )
                        ui.label(size_label(f.size)).style(
                            "font-size: 12.5px; color: var(--text-tertiary)"
                        )
                        if f.added_by.startswith("agent:"):
                            ui.label(f"added by {agent_label(f.added_by)}").style(
                                "font-size: 12.5px; color: var(--text-tertiary)"
                            )
        box = ui.column().classes("w-full").style("gap: 6px").props("data-testid=presend-checks")
        ack = ui.checkbox("I've read these warnings").props("data-testid=presend-ack")
        read_tick = ui.checkbox(
            "I have read this draft and checked its files"
            if info is not None and info.files
            else "I have read this draft"
        ).props("data-testid=presend-read-tick")
        read_tick.set_visibility(bool(info is not None and info.needs_read_tick))
        with ui.row().classes("w-full justify-end").style("gap: 8px"):
            back_btn = ui.button(
                "Back to editing" if info is not None else "Cancel",
                on_click=lambda: _finish(None),
            ).props("flat no-caps data-testid=presend-back")
            send_btn = ui.button(
                "Send now" if info is not None else "Send", icon="send",
                on_click=lambda: _on_send(),
            ).props("unelevated no-caps color=primary data-testid=presend-send")

    def _render() -> None:
        checks: list[Check] = st["checks"]
        hard = hard_failures(checks)
        soft = warnings(checks)
        box.clear()
        with box:
            if st["phase"] == "checking":
                with ui.row().classes("items-center").style("gap: 8px"):
                    ui.spinner(size="sm")
                    ui.label("Checking your message…")
            else:
                if st["notice"]:
                    ui.label(st["notice"]).style("color: var(--warning-text); font-size: 13px")
                def _row(c: Check) -> None:
                    if c.passed:
                        icon, colour = "check_circle", "var(--success-text, #2e7d32)"
                    elif c.overridable:
                        icon, colour = "warning", "var(--warning-text)"
                    else:
                        icon, colour = "block", "var(--danger-text)"
                    with ui.row().classes("w-full no-wrap items-start").style("gap: 8px").props(
                        f"data-check={c.id} data-passed={'1' if c.passed else '0'}"
                    ):
                        ui.icon(icon, size="20px").style(f"color: {colour}")
                        with ui.column().style("gap: 0; min-width: 0"):
                            # A check is named after what it wants ("You've emailed this address
                            # before"). When it fails, that name says the opposite of the truth,
                            # so the row says what is wrong instead.
                            if c.passed or not c.detail:
                                ui.label(c.label).style(
                                    "font-size: 13.5px; font-weight: 600" if not c.passed
                                    else "font-size: 13px"
                                )
                            if c.detail:
                                ui.label(c.detail).style(
                                    "font-size: 13px; overflow-wrap: anywhere"
                                    if c.passed else
                                    f"font-size: 13.5px; font-weight: 600; color: {colour}; "
                                    "overflow-wrap: anywhere"
                                )

                for c in hard + soft:
                    _row(c)
                ok_rows = [c for c in checks if c.passed]
                if ok_rows:
                    title_ok = (
                        f"{len(ok_rows)} other checks passed" if (hard or soft)
                        else f"All {len(ok_rows)} checks passed"
                    )
                    with ui.expansion(title_ok, icon="check_circle").props("dense").classes(
                        "w-full"
                    ).style("font-size: 13px"):
                        for c in ok_rows:
                            _row(c)
                if hard:
                    ui.label("Fix the red items to send. They can't be skipped.").style(
                        "font-size: 12.5px; color: var(--danger-text); font-weight: 600"
                    )
                elif soft:
                    ui.label(
                        "These are warnings, not errors. You can still send if you're sure."
                    ).style("font-size: 12.5px; color: var(--text-secondary)")
            if st["phase"] == "sending":
                with ui.row().classes("items-center").style("gap: 8px"):
                    ui.spinner(size="sm")
                    ui.label("Sending…")
        sending = st["phase"] in {"sending", "rechecking"}
        checking = st["phase"] == "checking"
        ack.set_visibility(bool(soft) and not hard and not checking)
        send_btn.set_visibility(not hard and not checking)
        base = "Send now" if info is not None else "Send"
        send_btn.set_text("Sending…" if sending else (f"{base} anyway" if soft else base))
        send_btn.set_enabled(
            send_enabled(info, checks, ack=bool(ack.value), read_tick=bool(read_tick.value),
                         sending=sending)
        )
        if info is not None:
            back_btn.set_text("Back to editing")
        else:
            back_btn.set_text("Cancel" if (not soft and not hard) else "Go back and edit")
        back_btn.set_enabled(not sending)
        ack.set_enabled(not sending)
        read_tick.set_enabled(not sending)

    ack.on_value_change(lambda _e: _render())
    read_tick.on_value_change(lambda _e: _render())

    async def _on_send() -> None:
        if st["phase"] != "review":
            return
        # Disable and relabel BEFORE the first await: the re-check below takes
        # hundreds of ms, and a second click in that window must find nothing to do.
        st.update(phase="rechecking", notice="")
        _render()
        try:
            await _send_once()
        finally:
            if st["phase"] == "rechecking":  # the re-check stopped it: let the owner look again
                st["phase"] = "review"
                _render()

    async def _send_once() -> None:
        if info is not None and body_now is not None and body_digest(body_now()) != info.body_hash:
            st.update(notice="The text changed since this window opened. Nothing was sent. "
                      "Go back to editing and press Send again.")
            return
        if info is not None and not send_enabled(
            info, st["checks"], ack=bool(ack.value), read_tick=bool(read_tick.value)
        ):
            return
        try:
            fresh = await run.io_bound(collect)
        except Exception as e:  # noqa: BLE001
            log.exception("pre-send re-check failed")
            st.update(notice=f"The checks couldn't run again ({e}). Nothing was sent.")
            return
        if signature(fresh) != signature(st["checks"]):
            st.update(
                checks=fresh,
                notice="Something changed while you were looking. Please read the checks "
                "again. Nothing was sent.",
            )
            ack.value = False
            return
        soft = warnings(fresh)
        if hard_failures(fresh) or (soft and not ack.value):
            return
        if info is not None and info.needs_read_tick and not read_tick.value:
            return
        why = hold() if hold is not None else ""
        if why:
            st.update(notice=f"{why} Nothing was sent.")
            return
        if not claim_flight(flight_keys):
            st.update(notice="This is already being sent. Nothing was sent twice.")
            return
        st.update(phase="sending", notice="")
        if ticks is not None:  # what the owner ticked, for the approval record
            ticks["read_tick"] = bool(read_tick.value)
        _render()
        try:
            task = start_send(
                run_send(lambda: transmit(soft), persist=persist, on_failed=on_failed,
                         store=store)
            )
            task.add_done_callback(lambda _t: release_flight(flight_keys))
        except BaseException:
            release_flight(flight_keys)
            raise
        result = await asyncio.shield(task)
        if not done.done():
            done.set_result(result)
        safe_ui(client, dialog.close)

    dialog.open()
    try:
        st["checks"] = await run.io_bound(collect)
    except Exception as e:  # noqa: BLE001
        log.exception("pre-send checks failed")
        st["checks"] = [
            Check("checks_ran", "The pre-send checks ran", False,
                  f"They couldn't run ({str(e)[:120]}).", overridable=False)
        ]
    st["phase"] = "review"
    _render()
    result = await done
    safe_ui(client, dialog.delete)
    return result
