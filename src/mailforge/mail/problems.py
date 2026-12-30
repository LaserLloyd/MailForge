"""Mail-server trouble in plain words: what is wrong, and what to do about it.

The listener records the server's or the library's own error text. That text is right for a
log and useless to a person ("_ssl.c:1015: The handshake operation timed out"), so every
screen that reports a mailbox problem goes through :func:`explain`.
"""

from __future__ import annotations

import smtplib
from dataclasses import dataclass
from typing import Any

#: Raised words the listener uses for a credential it could not get (see imap_listener._login).
LOCKED = "the password store is locked or not ready"
MISSING = "no password is saved for this mailbox"


@dataclass(frozen=True)
class Problem:
    kind: str  # locked | missing | refused | unreachable | certificate | full | other
    what: str  # what is wrong, one clause
    next: str  # what happens, or what to do

    @property
    def credential(self) -> bool:
        return self.kind in {"locked", "missing", "refused"}


def explain(error: str | None) -> Problem:
    text = str(error or "")
    low = text.lower()

    def has(*words: str) -> bool:
        return any(w in low for w in words)

    refused = Problem("refused", "the mail server refused the password", "Set the new one in Settings, Passwords and keys.")
    if LOCKED in low or "credential store did not answer" in low:
        return Problem("locked", "the password store is locked",
                       "Unlock it (sign in to the desktop once); MailForge tries again every half minute.")
    if MISSING in low or "no keyring secret" in low:
        return Problem("missing", "no password is saved for it",
                       "Set it in Settings, Passwords and keys. After a restart of the computer the password store may "
                       "need a moment; MailForge keeps trying.")
    if has("authenticationfailed", "invalid credentials", "auth failed", "command: login", "not authenticated",
           "not accepted", "refused the address or password", "refused the login"):
        return refused
    if has("certificate", "cert_"):
        return Problem("certificate", "the server's security certificate could not be verified",
                       "Nothing was sent to it. Check the server address, or ask the provider.")
    if has("quota", "disk", "readonly database", "database is locked"):
        return Problem("full", "MailForge could not store mail on this computer",
                       "Check free disk space; it tries again by itself.")
    if has("timed out", "timeout", "unreachable", "refused", "getaddrinfo", "errno", "name or service",
           "temporary failure", "socket", "eof", "cannot read", "reset by peer", "connection", "handshake",
           "ssl"):
        return Problem("unreachable", "the mail server cannot be reached",
                       "Often the network. MailForge keeps trying by itself; no mail is lost.")
    if has("login failed", "password"):  # only once nothing says the network is to blame
        return refused
    return Problem("other", "the mail server reported a problem",
                   "MailForge keeps trying by itself. The details are in the sync tooltip.")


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
