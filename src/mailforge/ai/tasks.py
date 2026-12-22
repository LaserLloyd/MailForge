"""The model tasks: tag, needs, summary, draft, learn.

Each task is a fixed system prompt (``llm/prompts/task_*.txt``), a pydantic
output schema (unknown fields dropped, enums closed, strings capped) and the
caps on what may leave the machine.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator

from ..llm.prompts import load
from .base import Task


def _cap(n: int):
    def trim(value):
        return value[:n] if isinstance(value, str) else value

    return BeforeValidator(trim)


Short = Annotated[str, _cap(160)]
Line = Annotated[str, _cap(200)]
Body = Annotated[str, _cap(6000)]

#: Model tags never reach rule-level confidence (same cap as the tagger).
MODEL_MAX_CONFIDENCE = 0.79


class _Out(BaseModel):
    model_config = ConfigDict(extra="ignore")  # unknown fields are dropped


def _clamp(value):
    try:
        return max(0.0, min(float(value), MODEL_MAX_CONFIDENCE))
    except (TypeError, ValueError):
        return value  # let the float validator reject it


Confidence = Annotated[float, BeforeValidator(_clamp)]


def _tag_keys() -> tuple[str, ...]:
    from ..triage.model_tagger import MODEL_TAGS

    return MODEL_TAGS


class TagItem(_Out):
    tag: str
    confidence: Confidence

    @field_validator("tag")
    @classmethod
    def _closed_vocabulary(cls, value: str) -> str:
        if value not in _tag_keys():
            raise ValueError(f"unknown tag {value!r}")
        return value


class TagMail(_Out):
    id: int
    tags: list[TagItem] = Field(default_factory=list, max_length=6)


class TagOut(_Out):
    items: list[TagMail] = Field(max_length=32)


class NeedsMail(_Out):
    id: int
    label: Literal["reply", "pay", "file", "fyi", "junk"]
    confidence: Confidence
    reason: Short = ""


class NeedsOut(_Out):
    items: list[NeedsMail] = Field(max_length=32)


class SummaryMail(_Out):
    id: int
    summary: Annotated[str, _cap(140)]


class SummaryOut(_Out):
    items: list[SummaryMail] = Field(max_length=32)


class DraftOut(_Out):
    body: Body = Field(min_length=1)


class LearnNote(_Out):
    """One style note a model proposes. ``pair_ids`` must name pairs it was shown; the scope's key
    (a person, a company, a kind of mail) is worked out by MailForge from those pairs, never taken
    from the model, so the answer never needs an address."""

    scope: Literal["recipient", "domain", "kind", "global"]
    text: Line
    pair_ids: list[int] = Field(default_factory=list, max_length=10)


class LearnOut(_Out):
    notes: list[LearnNote] = Field(max_length=6)


def tag_system() -> str:
    from ..triage.model_tagger import SYSTEM_PROMPT

    return SYSTEM_PROMPT


#: Output caps leave room for a thinking model: reasoning counts against the cap
#: on most providers, and a cut JSON answer is a lost call.
def get_task(name: str) -> Task:
    """The task called ``name`` (prompt loaded per call: owner overrides apply)."""
    if name == "tag":
        return Task("tag", tag_system(), TagOut, max_items=8, max_output_tokens=2000)
    if name == "needs":
        return Task("needs", load("task_needs"), NeedsOut, max_items=8, max_output_tokens=2000)
    if name == "summary":
        return Task("summary", load("task_summary"), SummaryOut, max_items=8, max_output_tokens=2000)
    if name == "draft":
        return Task("draft", load("task_draft"), DraftOut, max_items=1, max_output_tokens=3000, temperature=0.3)
    if name == "learn":
        return Task("learn", load("task_learn"), LearnOut, max_items=10, max_output_tokens=2000)
    raise KeyError(name)


TASK_NAMES = ("tag", "needs", "summary", "draft", "learn")
