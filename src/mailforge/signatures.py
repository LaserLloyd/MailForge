"""Email signatures: several per mailbox, with a shared fallback.

A mailbox's own signature (``[[imap_accounts]] signature``) is its "Standard"; without one the
shared signature (``[compose] signature``, then ``[style] signature``) stands in. More signatures
have a name of their own (``[[imap_accounts.signatures]]``). ``signature_new`` and
``signature_reply`` say which one a new mail and a reply or forward start with: a name, "" for the
usual one, or :data:`NONE`.

The text MailForge inserts is always a ``-- `` delimiter block at the very end, so another choice
swaps exactly that block and never touches the user's own words. The choice is kept with a draft by
being in its text: :func:`chosen` reads it back.
"""

from __future__ import annotations

from typing import Any

DELIM = "-- "
#: The mailbox's own signature (or the shared one), and "no signature", in menus and settings.
STANDARD = "Standard"
NONE = "None"


def global_signature(settings: Any) -> str:
    for section in ("compose", "style"):
        value = str(getattr(getattr(settings, section, None), "signature", "") or "").strip()
        if value:
            return value
    return ""


def _account(settings: Any, mailbox: str | None) -> Any:
    wanted = str(mailbox or "").strip().lower()
    for acct in getattr(settings, "imap_accounts", None) or []:
        if wanted and wanted in {str(getattr(acct, "username", "") or "").lower(),
                                 str(getattr(acct, "name", "") or "").lower()}:
            return acct
    return None


def choices(settings: Any, mailbox: str | None) -> dict[str, str]:
    """``{name: text}`` of the signatures ``mailbox`` (an account username or name) can use."""
    acct = _account(settings, mailbox)
    standard = str(getattr(acct, "signature", "") or "").strip() or global_signature(settings)
    found = {STANDARD: standard} if standard else {}
    for extra in getattr(acct, "signatures", None) or []:
        if extra.text.strip():
            found[extra.name] = extra.text.strip()
    return found


def default_name(settings: Any, mailbox: str | None, *, reply: bool = False) -> str:
    """The signature a new mail (or, with ``reply``, an answer or forward) starts with."""
    acct, found = _account(settings, mailbox), choices(settings, mailbox)
    wanted = str(getattr(acct, "signature_new", "") or "")
    if reply:
        wanted = str(getattr(acct, "signature_reply", "") or "") or wanted
    if wanted == NONE or wanted in found:
        return wanted
    return STANDARD if STANDARD in found else NONE


def signature_for(settings: Any, mailbox: str | None, *, reply: bool = False) -> str:
    """The text of :func:`default_name`."""
    return choices(settings, mailbox).get(default_name(settings, mailbox, reply=reply), "")


def chosen(settings: Any, mailbox: str | None, body: str) -> str:
    """The name of the signature ``body`` ends with, or :data:`NONE`. One that was edited by hand
    is the user's own words from then on."""
    fits = [(len(sig), name) for name, sig in choices(settings, mailbox).items() if _without(body, sig) is not None]
    return max(fits)[1] if fits else NONE


def choose(settings: Any, mailbox: str | None, body: str, name: str) -> str:
    """``body`` with the signature ``name`` in place of the one it ends with."""
    found = choices(settings, mailbox)
    now = chosen(settings, mailbox, body)
    bare = (_without(body, found[now]) if now in found else str(body or "").rstrip()) or ""
    return bare + block(found[name]) if name in found else bare


def change_mailbox(settings: Any, old: str | None, new: str | None, body: str, *, reply: bool = False) -> str:
    """The mail goes out from another mailbox: the signature of the same name there, else that
    mailbox's usual one. A text without a signature stays without."""
    name = chosen(settings, old, body)
    if name == NONE:
        return body if (body or "").strip() else append_signature("", signature_for(settings, new, reply=reply))
    bare = _without(body, choices(settings, old)[name]) or ""
    there = choices(settings, new)
    usual = name == default_name(settings, old, reply=reply) or name not in there
    sig = signature_for(settings, new, reply=reply) if usual else there[name]
    return bare + block(sig) if sig else bare


def sign_like(settings: Any, mailbox: str | None, old: str, new: str) -> str:
    """``new`` takes the place of ``old`` and is signed the same way: with the signature it had,
    one the owner changed by hand included, or without."""
    sig = choices(settings, mailbox).get(chosen(settings, mailbox, old), "")
    if not sig:
        _own, mark, tail = ("\n" + (old or "").rstrip()).rpartition(f"\n{DELIM}\n")
        if mark and not any(line.startswith(">") for line in tail.split("\n")):
            sig = tail
    return append_signature(new, sig)


def block(signature: str) -> str:
    return f"\n\n{DELIM}\n{signature.strip()}"


def _without(body: str, signature: str) -> str | None:
    """``body`` without the untouched block of ``signature`` at its end, or None when it has none.
    A saved draft that is only its signature has lost the empty lines above it."""
    sig, text = (signature or "").strip(), (body or "").rstrip()
    if not sig:
        return None
    if text.endswith(block(sig)):
        return text[: -len(block(sig))]
    return "" if text.strip() == block(sig).strip() else None


def has_signature(body: str, signature: str) -> bool:
    sig = (signature or "").strip()
    return bool(sig) and (body or "").rstrip().endswith(sig)


def append_signature(body: str, signature: str) -> str:
    """Add the signature block at the bottom unless the body already ends with it."""
    sig = (signature or "").strip()
    if not sig or has_signature(body, sig):
        return body
    return (body or "").rstrip() + block(sig) if (body or "").strip() else block(sig)


def swap_signature(body: str, old: str, new: str) -> str:
    """Replace the block MailForge inserted (``old``) with ``new``.

    Only an untouched block at the end of the body is replaced; if the user
    edited it, or there never was one, the text is left exactly as it is. An
    empty body simply receives ``new``.
    """
    if not (body or "").strip():
        return append_signature("", new)
    head = _without(body, old)
    if head is None:
        return body
    return head + block(new) if (new or "").strip() else head
