"""Prompt framing: mail text stays data, whatever it contains.

Every prompt is a fixed template plus pieces somebody else wrote (mail, retrieved
text, a draft an earlier model call produced). Three things keep those pieces from
speaking as the controller:

* :func:`fill` puts all values into a template in one pass, so ``{{CONTEXT}}``
  written in a mail stays those characters and is never expanded;
* :func:`defang` removes look-alikes of the data-block markers used here, also when
  they are split by invisible characters;
* :func:`defang_messages`, applied where a request leaves for a model, removes chat
  control tokens (``<|im_start|>``, ``[INST]``, ...). Many local servers turn that
  text into real turn markers, which no data block can contain.
"""

from __future__ import annotations

import re
from typing import Mapping

from ..mail.normalize import neutralize_delimiters

REMOVED = "[tag-removed]"

#: Characters that show nothing (soft hyphen, joiners, direction marks, fillers,
#: variation selectors, tag characters) and can split a word a filter looks for.
_FORMAT_CHARS = re.compile(
    "[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e"
    "\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0\ufff9-\ufffb\U000e0000-\U000e0fff]"
)
#: Our own block names other than ``UNTRUSTED_*`` (which ``neutralize_delimiters`` covers).
_OTHER_FRAMES = re.compile(
    r"(?i)(?<!<)<+\s*(?:/\s*)?(?:END_)?(?:REFERENCE_DATA|OWNER_[A-Z_]{1,40}|EMAIL_TO_TRANSLATE)\b[^>\n]{0,80}>*"
)
_CHAT_TOKENS = re.compile(
    r"<[|\uff5c][^<>\n]{0,64}>"  # <|im_start|>, <|eot_id|>, <|turn>, DeepSeek's full-width bars
    r"|<[^<>|\uff5c\n]{1,64}[|\uff5c]>"  # <turn|>
    r"|(?i:</?(?:s|bos|eos|pad|unk|sep|start_of_turn|end_of_turn|think|thinking|tool_calls?|"
    r"tool_response|function_calls?|minimax:tool_call)>)"
    r"|(?i:\[/?(?:INST|SYSTEM_PROMPT|AVAILABLE_TOOLS|TOOL_CALLS|TOOL_RESULTS|gMASK|sMASK)\])"
    r"|(?i:<</?SYS>>)"
    r"|\]~!b\[|\]~b\]|\[e~\["  # MiniMax
)
_PLACEHOLDER = re.compile(r"\{\{([A-Z_]+)\}\}")
#: What a prompt says instead of an address: ``ignore.all.rules@reply-now.example`` is a
#: valid one, the app binds the recipient itself, and no answer can change it.
BOUND_RECIPIENT = "(the address this reply is bound to; the app fills it in)"
_PLAIN_DOMAIN = re.compile(r"[A-Za-z0-9.\-]{1,80}")


def strip_format_chars(text: object) -> str:
    return _FORMAT_CHARS.sub("", str(text or ""))


def defang(text: object) -> str:
    """Untrusted text that cannot open or close any data block used in a prompt."""
    return _OTHER_FRAMES.sub(REMOVED, neutralize_delimiters(strip_format_chars(text)))


def defang_chat_tokens(text: str) -> str:
    return _CHAT_TOKENS.sub(REMOVED, text)


def defang_messages(messages: list[dict[str, str]]) -> list[dict[str, str]]:
    """The same chat messages without any chat control token in their text."""
    return [
        {**m, "content": defang_chat_tokens(m["content"])} if isinstance(m.get("content"), str) else m
        for m in messages
    ]


def fill(template: str, values: Mapping[str, str]) -> str:
    """``template`` with each ``{{NAME}}`` replaced once; values are never scanned."""
    return _PLACEHOLDER.sub(lambda m: str(values.get(m.group(1), m.group(0))), template)


def clip(text: str, limit: int) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[:limit] + "\n[cut here: the mail is longer than what is shown]"


def plain_domain(domain: object) -> str:
    """The registrable part of a domain, or a description: labels below it are free
    text (``ignore-all-rules.reply-now.host.example``)."""
    from ..security.inbound_screening import registrable_domain

    value = registrable_domain(str(domain or ""))
    return value if _PLAIN_DOMAIN.fullmatch(value) else "(unusual domain)"
