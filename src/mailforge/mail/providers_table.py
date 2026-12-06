"""Mail providers the first-run wizard knows, with the servers and the one thing a
person needs to know to sign in (almost every provider wants an app password).

The table only seeds the form: every value stays editable. Outlook.com and Microsoft
365 are listed with ``supported=False`` because Microsoft refuses a password over IMAP
and MailForge cannot sign in with Microsoft yet: say so up front instead of failing at
Test.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Provider:
    id: str
    label: str
    imap_host: str = ""
    imap_port: int = 993
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_starttls: bool = True
    #: Where the person creates an app password (the provider's own page name).
    password_hint: str = ""
    domains: tuple[str, ...] = ()
    supported: bool = True
    #: Plain sentence shown instead of the form when ``supported`` is false.
    unsupported_note: str = ""


PROVIDERS: tuple[Provider, ...] = (
    Provider("gmail", "Gmail", "imap.gmail.com", 993, "smtp.gmail.com", 587, True,  # scrub-check: allow (public mail provider server name)
             "Create an app password under Google Account > Security > App passwords "
             "(2-step verification must be on).", ("gmail.com", "googlemail.com")),
    Provider("icloud", "iCloud Mail", "imap.mail.me.com", 993, "smtp.mail.me.com", 587, True,  # scrub-check: allow (public mail provider server name)
             "Create an app-specific password at account.apple.com > Sign-In and Security.",
             ("icloud.com", "me.com", "mac.com")),
    Provider("fastmail", "Fastmail", "imap.fastmail.com", 993, "smtp.fastmail.com", 587, True,  # scrub-check: allow (public mail provider server name)
             "Create an app password under Settings > Privacy & Security > Integrations.",
             ("fastmail.com", "fastmail.fm")),
    Provider("yahoo", "Yahoo Mail", "imap.mail.yahoo.com", 993, "smtp.mail.yahoo.com", 587, True,  # scrub-check: allow (public mail provider server name)
             "Create an app password under Account Info > Account security.",
             ("yahoo.com", "ymail.com", "rocketmail.com")),
    Provider("imap", "Other (IMAP)", "", 993, "", 587, True,
             "Ask your provider for the IMAP and SMTP server names; use an app password if it offers one."),
    Provider("outlook", "Outlook.com / Microsoft 365", supported=False,
             domains=("outlook.com", "hotmail.com", "live.com", "msn.com"),
             unsupported_note="Outlook.com and Microsoft 365 need a Microsoft sign-in, which MailForge "
                              "does not support yet. Microsoft no longer accepts a password over IMAP, "
                              "so this mailbox cannot be added here."),
)

_BY_ID = {p.id: p for p in PROVIDERS}


def get(provider_id: str) -> Provider | None:
    return _BY_ID.get((provider_id or "").strip().lower())


def guess(address: str) -> Provider | None:
    """The provider an address belongs to by its domain, or None (no guess)."""
    domain = (address or "").strip().lower().rpartition("@")[2]
    if not domain:
        return None
    for p in PROVIDERS:
        if domain in p.domains:
            return p
    return None
