"""Pure rules for files attached to drafts: names, types and limits.

No I/O and no mail transport here. The store keeps the bytes; the send path
reads them once, checks their digests and puts the same bytes on the wire.
"""

from __future__ import annotations

import mimetypes
import re
import unicodedata
from dataclasses import dataclass, field

MAX_FILES = 10
MAX_TOTAL_BYTES = 18 * 1024 * 1024        # about 24.6 MiB as base64: fits a 25 MB mail
MAX_AGENT_STORED_BYTES = 200 * 1024 * 1024
KEEP_DAYS = 7                             # files of a sent, discarded or withdrawn draft


class DraftFileError(ValueError):
    """A file operation refused; the message is shown to the person or the agent."""


@dataclass(frozen=True)
class DraftFile:
    """What the confirm fixes; no bytes."""

    id: int
    name: str
    size: int
    sha256: str
    added_by: str = "user"                # "user" or "agent:<id>"
    allowed: bool = True                  # False = held until the owner allows it


@dataclass(frozen=True)
class OutFile:
    """What goes on the wire."""

    name: str
    sha256: str
    content: bytes = field(repr=False)


def clean_name(raw):
    name = str(raw or "")[:1000].replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(" " if c in "\t\r\n" else c for c in name
                   if c in "\t\r\n" or unicodedata.category(c)[0] != "C")
    name = " ".join(unicodedata.normalize("NFC", name).split()).strip(" .")
    # An RFC 2047 encoded word in a file name is decoded by the recipient's mail
    # program ("=?utf-8?B?...?=" can read as "evil.exe"), so the opener is broken.
    name = name.replace("=?", "= ?")
    if len(name) > 120:
        stem, dot, ext = name.rpartition(".")
        name = stem[: 119 - len(ext)] + "." + ext if dot and len(ext) <= 10 else name[:120]
    return name or "file"


def hide_addresses(text: str, addresses: str) -> str:
    """``text`` with each of ``addresses`` (comma-separated) unnamed: what is kept
    about a send can be read by agents, who must not learn a Bcc recipient."""
    for addr in str(addresses or "").split(","):
        if addr.strip():
            text = re.sub(re.escape(addr.strip()), "a Bcc recipient", text, flags=re.IGNORECASE)
    return text


def content_type(name):
    """(maintype, subtype), from the name only."""
    guess, encoding = mimetypes.guess_type(name)
    main, _, sub = (guess or "").partition("/")
    if encoding or not sub or main in ("message", "multipart"):
        return "application", "octet-stream"
    return main, sub


def size_label(n):
    try:
        value = int(n or 0)
    except (TypeError, ValueError):
        return "?"
    if value >= 1024 * 1024:
        return f"{value / (1024 * 1024):.1f} MB"
    if value >= 1024:
        return f"{value / 1024:.1f} KB"
    return f"{value} B"
