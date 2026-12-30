"""Reading one fetched message without trusting any of it.

``imap_tools`` parses headers and parts lazily and lets the standard library's
errors through: an unknown charset name, a broken RFC 2047 word, raw 8-bit bytes
in a header or a thousand nested parts each raise from an ordinary attribute.
:class:`SafeMessage` reads the same attributes and always gives a usable value,
so one hostile (or merely broken) part never costs the whole message, and
:class:`TolerantMailMessage` keeps a message that cannot be parsed at all from
failing the fetch it arrived in.
"""

from __future__ import annotations

import email.message
import logging
import re
from datetime import datetime
from email.parser import BytesHeaderParser
from email.utils import getaddresses
from functools import cached_property
from types import SimpleNamespace
from typing import Any, Callable, Iterator

from imap_tools import MailMessage

log = logging.getLogger(__name__)

#: Header values are attacker-sized; nothing real needs more than this.
MAX_SUBJECT_CHARS = 2_000
MAX_NAME_CHARS = 500
MAX_ADDRESSES = 500
MAX_HEADER_CHARS = 20_000

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean(value: Any) -> str:
    """``value`` as text SQLite, JSON and a log line can hold: lone surrogates
    (undecodable header bytes) become ``?`` and control characters go."""
    text = str(value if value is not None else "")
    return _CONTROL.sub("", text.encode("utf-8", "replace").decode("utf-8"))


def clean_message_id(value: Any) -> str | None:
    """A Message-ID header on one line (long ones arrive folded), or None."""
    return " ".join(clean(str(value or "")[:MAX_HEADER_CHARS]).split()) or None


class TolerantMailMessage(MailMessage):
    """``MailMessage`` whose constructor cannot fail: when the MIME structure
    cannot be parsed (nesting past the recursion limit), only the headers are
    read and ``unparsed`` is set."""

    unparsed = False

    def __init__(self, fetch_data: list) -> None:
        try:
            super().__init__(fetch_data)
        except Exception as e:  # noqa: BLE001 — RecursionError and whatever else email raises
            log.warning("Message structure could not be parsed (%s); reading headers only.",
                        type(e).__name__)
            raw, self._raw_uid_data, self._raw_flag_data = self._get_message_data_parts(fetch_data)
            head = re.split(rb"\r?\n\r?\n", raw, maxsplit=1)[0]
            self.obj = BytesHeaderParser().parsebytes(head + b"\r\n\r\n")
            self.unparsed = True


def _decode(payload: Any, charset: str | None) -> str:
    if not isinstance(payload, bytes):
        return str(payload or "")
    try:
        return payload.decode(charset or "utf-8", "ignore")
    except Exception:  # noqa: BLE001 — "undefined", "idna", names with NUL...
        return payload.decode("utf-8", "replace")


class SafeMessage:
    """The attributes ingest reads from a message, none of which can raise."""

    def __init__(self, msg: Any) -> None:
        self._msg = msg
        self.uid = getattr(msg, "uid", None)

    def _read(self, name: str, fallback: Callable[[], Any]) -> Any:
        try:
            return getattr(self._msg, name)
        except Exception as e:  # noqa: BLE001 — see the module docstring
            log.info("Message part %s could not be read normally (%s); using the fallback.",
                     name, type(e).__name__)
            try:
                return fallback()
            except Exception:  # noqa: BLE001
                return None

    @property
    def _obj(self) -> email.message.Message | None:
        return getattr(self._msg, "obj", None)

    @cached_property
    def unparsed(self) -> bool:
        return bool(getattr(self._msg, "unparsed", False))

    @cached_property
    def headers(self) -> Any:
        return self._read("headers", dict) or {}

    @cached_property
    def flags(self) -> tuple[str, ...]:
        return tuple(self._read("flags", tuple) or ())

    @cached_property
    def date(self) -> datetime | None:
        return self._read("date", lambda: None)

    def header(self, name: str) -> str | None:
        """First value of a header, bounded, or None."""
        values = self.headers.get(name)
        return clean(str(values[0])[:MAX_HEADER_CHARS]) if values else None

    @cached_property
    def message_id(self) -> str | None:
        return clean_message_id(self.header("message-id"))

    @cached_property
    def subject(self) -> str:
        raw = self._read("subject", lambda: self.header("subject"))
        # Folded headers arrive with CRLF + whitespace: one line for UI and search.
        return " ".join(clean(str(raw or "")[:MAX_HEADER_CHARS]).split())[:MAX_SUBJECT_CHARS]

    def _addresses(self, name: str) -> list[SimpleNamespace]:
        pairs = getaddresses([self.header(name) or ""])
        return [SimpleNamespace(name=n, email=a) for n, a in pairs if "@" in a]

    @cached_property
    def _from(self) -> Any:
        return self._read("from_values", lambda: next(iter(self._addresses("from")), None))

    @cached_property
    def from_(self) -> str:
        return clean(
            self._read("from_", lambda: self._from.email if self._from else "")
        )[:MAX_NAME_CHARS]

    @cached_property
    def from_name(self) -> str:
        return clean(getattr(self._from, "name", "") or "")[:MAX_NAME_CHARS]

    def _recipients(self, name: str) -> tuple[str, ...]:
        found = self._read(name, lambda: [a.email for a in self._addresses(name)]) or ()
        return tuple(clean(a)[:MAX_NAME_CHARS] for a in list(found)[:MAX_ADDRESSES])

    @cached_property
    def to(self) -> tuple[str, ...]:
        return self._recipients("to")

    @cached_property
    def cc(self) -> tuple[str, ...]:
        return self._recipients("cc")

    @cached_property
    def bcc(self) -> tuple[str, ...]:
        return self._recipients("bcc")

    @cached_property
    def reply_to(self) -> tuple[str, ...]:
        """Where the mail asks for answers, when that is not simply its sender."""
        found = [clean(a.email)[:MAX_NAME_CHARS] for a in self._addresses("reply-to")[:10]]
        return tuple(a for a in dict.fromkeys(found) if a.lower() != self.from_.lower())

    def _parts(self, content_type: str) -> Iterator[str]:
        """Bodies of one type, skipping only the parts that cannot be read."""
        if self._obj is None:
            return
        for part in self._obj.walk():
            try:
                if part.get_content_type() != content_type or part.is_multipart() \
                        or part.get_filename():
                    continue
                payload = part.get_payload(decode=True)
                try:
                    charset = part.get_content_charset()
                except Exception:  # noqa: BLE001
                    charset = None
                yield _decode(payload, charset)
            except Exception:  # noqa: BLE001
                continue

    @cached_property
    def text(self) -> str:
        return clean(self._read("text", lambda: "".join(self._parts("text/plain"))))

    @cached_property
    def html(self) -> str:
        return clean(self._read("html", lambda: "".join(self._parts("text/html"))))

    def _find_attachments(self) -> list[Any]:
        from imap_tools.message import MailAttachment

        found = []
        for part in self._obj.walk() if self._obj is not None else ():
            if part.get_content_maintype() == "multipart":
                continue
            if part.get("Content-Disposition") or part.get("Content-ID") \
                    or part.get_content_type() == "message/rfc822":
                found.append(MailAttachment(part))
        return found

    @cached_property
    def attachment_names(self) -> tuple[str, ...]:
        names = []
        for att in self.attachments:
            try:
                names.append(clean(getattr(att, "filename", "")))
            except Exception:  # noqa: BLE001 — undecodable name
                continue
        return tuple(names)

    @cached_property
    def attachments(self) -> list[Any]:
        return list(self._read("attachments", self._find_attachments) or [])
