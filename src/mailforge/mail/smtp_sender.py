"""SMTP send path — stdlib ``smtplib`` + ``email.message.EmailMessage`` (spec §1, §4).

SECURITY BOUNDARY — READ BEFORE IMPORTING.

    This module MUST NOT be importable by the LLM / agent layer as a tool.
    Per invariants §0.1 and §0.2, the LLM never gets ``send_email``. Sending is
    a privileged action invoked ONLY by the UI send path (``ui/``) AFTER an
    explicit human approval click, and only after the send path has asserted
    that ``security.autosend_allowed`` is False AND a human-approval record
    exists. There is NO auto-send anywhere; this module just transmits when its
    one function is called by trusted, human-gated code.

    Do not register :func:`send_email` in ``agent/tools.py`` or expose it to any
    planner/worker. Doing so is a defect.

Transport: STARTTLS on the submission port, or implicit TLS on 465; plaintext AUTH
is refused except to a loopback relay. Supports password and XOAUTH2 auth.
"""

from __future__ import annotations

import base64
import hashlib
import re
import smtplib
import ssl
from dataclasses import dataclass
from datetime import datetime, timezone
from email import message_from_bytes, policy
from email.headerregistry import HeaderRegistry, UnstructuredHeader
from email.message import EmailMessage
from email.utils import format_datetime, getaddresses, make_msgid

from pydantic import SecretStr

from ..config import SMTPAccount
from .draft_files import content_type


#: Implicit-TLS submission port (RFC 8314): TLS from the first byte.
SMTPS_PORT = 465


def _is_loopback(host: str) -> bool:
    import ipaddress

    h = str(host or "").strip().strip("[]").lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class SendResult:
    """What was actually put on the wire.

    ``message_id`` is the header the recipient's client will thread on, and
    ``raw`` is the exact RFC 5322 byte stream — the copy appended to the
    mailbox's IMAP Sent folder, so other clients show the same message this
    machine sent, byte for byte.
    """

    message_id: str
    raw: bytes
    #: Recipients the server refused while accepting the others.
    refused: tuple[str, ...] = ()


def outcome_unknown(error: BaseException) -> bool:
    """True when the connection failed after the message text was handed to the
    server but before it answered: the mail may or may not have gone out. Any
    answer, even a refusal, is a known outcome."""
    if isinstance(error, smtplib.SMTPDataError):  # the server's own answer: a "no" is known
        return not 400 <= int(error.smtp_code) < 600
    tb = error.__traceback__
    while tb is not None:
        code = tb.tb_frame.f_code
        # Anything else that ends smtplib's data(). It may also have died just before the
        # text left; then "unknown" costs one look in the Sent folder, not a second copy.
        if code.co_name == "data" and code.co_filename.endswith("smtplib.py"):
            return True
        tb = tb.tb_next
    return False


class _MessageIdsHeader(UnstructuredHeader):
    """In-Reply-To / References: folded between ids only. The default folding
    rewrites an id longer than a line (Outlook's are) as an RFC 2047 encoded
    word, which no mail program threads on."""

    def fold(self, *, policy) -> str:  # noqa: A002 — the stdlib's name
        sep = policy.linesep + " "
        return f"{self.name}: {sep.join(str(self).split())}{policy.linesep}"


_HEADERS = HeaderRegistry()
_HEADERS.map_to_type("in-reply-to", _MessageIdsHeader)
_HEADERS.map_to_type("references", _MessageIdsHeader)
_POLICY = policy.default.clone(header_factory=_HEADERS)
_MSGID = re.compile(r"<[!-;=?-~]{1,900}>")


def _msgids(value: str | None) -> list[str]:
    """The well-formed ids in a header value. It comes from the mail being
    answered: folded, 8-bit or malformed ids must not stop the reply."""
    return list(dict.fromkeys(_MSGID.findall(str(value or ""))))


def _xoauth2_string(username: str, access_token: str) -> str:
    """Build the SASL XOAUTH2 initial-response token (base64)."""
    auth = f"user={username}\x01auth=Bearer {access_token}\x01\x01"
    return base64.b64encode(auth.encode("utf-8")).decode("ascii")


def _build_message(
    from_addr: str,
    to_addr: str,
    subject: str,
    body: str,
    in_reply_to: str | None,
    references: str | None,
    html_body: str | None = None,
    attachments=(),
    cc: str = "",
) -> EmailMessage:
    msg = EmailMessage(policy=_POLICY)
    msg["From"] = from_addr
    msg["To"] = to_addr
    if cc:
        msg["Cc"] = cc
    msg["Subject"] = subject
    msg["Date"] = format_datetime(datetime.now(timezone.utc))
    # The sender's domain, not make_msgid's default: this computer's name.
    domain = from_addr.rsplit("@", 1)[-1].strip("<> ")
    msg["Message-ID"] = make_msgid(domain=domain if domain.isascii() and domain else "localhost")
    parent = _msgids(in_reply_to)[:1]
    if parent:
        msg["In-Reply-To"] = parent[0]
    # Per RFC 5322, References should chain prior message-ids; include the parent.
    refs = [r for r in _msgids(references) if r not in parent] + parent
    if refs:
        msg["References"] = " ".join(refs)
    msg.set_content(body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")
    for f in attachments:
        maintype, subtype = content_type(f.name)
        msg.add_attachment(
            f.content, maintype=maintype, subtype=subtype, filename=f.name
        )
    return msg


def _check_built(raw: bytes, attachments) -> None:
    """Refuse when the built message, read the way a recipient's program reads it,
    does not carry exactly the given names and bytes."""
    parsed = message_from_bytes(raw, policy=policy.default)
    got = [
        (part.get_filename(), hashlib.sha256(part.get_payload(decode=True) or b"").hexdigest())
        for part in parsed.walk() if part.get_content_disposition() == "attachment"
    ]
    want = [(f.name, hashlib.sha256(f.content).hexdigest()) for f in attachments]
    if got != want:
        bad = next((w[0] for w, g in zip(want, got) if w != g), "a file")
        raise RuntimeError(
            f"Send blocked: the name or content of {bad} would not arrive as shown. "
            "Rename the file with plain letters and send again. Nothing was sent."
        )


def send_email(
    smtp_cfg: SMTPAccount,
    secret: SecretStr,
    from_addr: str,
    to_addr: str,
    subject: str,
    body: str,
    in_reply_to: str | None = None,
    references: str | None = None,
    html_body: str | None = None,
    attachments=(),
    cc: str = "",
    bcc: str = "",
) -> SendResult:
    """Send one email over SMTP submission with STARTTLS.

    ``secret`` is the account password (``auth_method`` password) or an OAuth2
    access token (XOAUTH2) — selection is by the SMTP account's username/auth
    convention. Standard password ``login`` is attempted first; on an auth
    error we fall back to SASL XOAUTH2 treating ``secret`` as an OAuth2 access
    token.

    ``cc`` goes in a Cc header. ``bcc`` goes on the envelope only: never in a
    header, so not in ``raw`` (the Sent-folder copy) either.

    Raises on any transport/auth failure — the UI surfaces the error. There is
    NO retry and NO queue here; this is a single human-approved transmission.
    :func:`outcome_unknown` tells a caller whether the mail may be out anyway.

    Returns a :class:`SendResult` with the generated ``Message-ID`` and the raw
    bytes, so the caller can log what went out and append the same bytes to the
    account's IMAP Sent folder.
    """
    token = secret.get_secret_value()
    msg = _build_message(
        from_addr,
        to_addr,
        subject,
        body,
        in_reply_to,
        references,
        html_body,
        attachments=attachments,
        cc=cc,
    )
    # Named only when there is more than To; each address once.
    envelope: dict[str, str] = {}
    if cc or bcc:
        for field in (to_addr, cc, bcc):
            if not field:
                continue
            found = [addr for _name, addr in getaddresses([field]) if "@" in addr]
            if not found:  # never drop a recipient without saying so
                raise RuntimeError("Send blocked: a recipient list cannot be read. Nothing was sent.")
            for addr in found:
                envelope.setdefault(addr.lower(), addr)
    # Before the socket: nothing after the transmission may fail.
    raw = msg.as_bytes()
    if attachments:
        _check_built(raw, attachments)

    context = ssl.create_default_context()
    implicit_tls = int(smtp_cfg.port) == SMTPS_PORT
    if not implicit_tls and not smtp_cfg.starttls and not _is_loopback(smtp_cfg.host):
        # Without TLS, AUTH sends the password (or the XOAUTH2 bearer token)
        # in the clear to anyone on the path.
        raise RuntimeError(
            "Refusing plaintext SMTP AUTH: enable STARTTLS or use port 465 (implicit TLS)."
        )
    # The wait for the server's answer after a large message is inside this
    # timeout, and a timeout there reads as "outcome unknown".
    timeout = 180 if attachments else 30
    if implicit_tls:
        connection = smtplib.SMTP_SSL(
            smtp_cfg.host, smtp_cfg.port, timeout=timeout, context=context
        )
    else:
        connection = smtplib.SMTP(smtp_cfg.host, smtp_cfg.port, timeout=timeout)
    server = connection
    try:
        server.ehlo()
        if smtp_cfg.starttls and not implicit_tls:
            # Raises SMTPNotSupportedError if the server does not offer it:
            # fail closed rather than log in over plaintext.
            server.starttls(context=context)
            server.ehlo()
        try:
            server.login(smtp_cfg.username, token)
        except smtplib.SMTPAuthenticationError as refused_login:
            # Fall back to XOAUTH2 (token is an OAuth2 access token), where the server knows it.
            if "XOAUTH2" not in str(server.esmtp_features.get("auth", "")).upper():
                raise
            code, _reply = server.docmd("AUTH", "XOAUTH2 " + _xoauth2_string(smtp_cfg.username, token))
            if code == 334:  # the server explains itself first; an empty line ends the exchange
                code, _reply = server.docmd("")
            if code != 235:
                raise refused_login
        refused = (server.send_message(msg, to_addrs=list(envelope.values())) if envelope
                   else server.send_message(msg))
    finally:
        # The mail is delivered once send_message returns; an odd reply to QUIT
        # must never turn it into "Not sent" (a retry would duplicate it).
        try:
            server.quit()
        except Exception:  # noqa: BLE001
            try:
                server.close()
            except Exception:  # noqa: BLE001
                pass
    return SendResult(
        message_id=str(msg["Message-ID"] or ""), raw=raw, refused=tuple(refused or ())
    )
