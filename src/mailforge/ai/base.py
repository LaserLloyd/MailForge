"""Backend interface, task and result types."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from pydantic import BaseModel

Level = Literal["none", "local", "hosted", "platform"]


class BackendError(Exception):
    """A backend could not answer. ``status`` is the HTTP status when known."""

    status: int | None = None

    def __init__(self, message: str = "", status: int | None = None) -> None:
        super().__init__(message)
        if status is not None:
            self.status = status


class PlanLimitReached(BackendError):
    """HTTP 402 / quota: the plan window is spent. Never retried."""


class BackendBusy(BackendError):
    """HTTP 503 (e.g. ``priority_hold``): wait and try again later."""


class BackendRefused(BackendError):
    """HTTP 409: terminal for this pass; stop and report."""


class BackendAuth(BackendError):
    """HTTP 401 / 403: the key is missing or wrong."""


@dataclass(frozen=True)
class Task:
    """One kind of model work: a fixed prompt, an output schema, caps."""

    name: str
    system: str
    output: type[BaseModel]
    #: Items per call and characters per excerpt that may leave the machine.
    max_items: int = 8
    excerpt_chars: int = 700
    max_output_tokens: int = 600
    temperature: float = 0.0


@dataclass
class TaskResult:
    """What a task run produced. ``data`` is None unless validated output exists.

    ``reason`` is one of: ``ok``, ``none`` (no backend), ``unavailable``,
    ``plan_limit``, ``busy``, ``refused``, ``auth``, ``invalid`` (output failed
    the schema), ``nothing_to_send`` (every item was withheld).
    """

    data: dict[str, Any] | None
    reason: str = "ok"
    backend: str = ""
    model: str = ""
    detail: str = ""
    calls: int = 0
    #: HTTP status of the failure when the backend knows it (429 vs 503 matters).
    status: int | None = None

    @property
    def ok(self) -> bool:
        return self.data is not None


@dataclass
class TestResult:
    __test__ = False  # not a pytest class

    reachable: bool = False
    auth: bool = False
    model_ok: bool = False
    json_ok: bool = False
    latency_ms: int = 0
    model: str = ""
    detail: str = ""
    plan_limit: bool = False

    @property
    def passed(self) -> bool:
        return self.reachable and self.auth and self.model_ok and self.json_ok

    def lines(self) -> list[str]:
        if self.plan_limit:
            return ["Plan limit reached"]
        mark = lambda ok: "ok" if ok else "FAILED"  # noqa: E731
        return [
            f"reachable: {mark(self.reachable)}",
            f"key accepted: {mark(self.auth)}",
            f"model answers: {mark(self.model_ok)}",
            f"valid JSON: {mark(self.json_ok)}",
            f"latency: {self.latency_ms} ms",
        ] + ([self.detail] if self.detail else [])


@dataclass(frozen=True)
class Disclosure:
    """Where mail text goes when this backend is used (shown before it is saved)."""

    level: Level
    remote: bool
    host: str
    #: Fields of a mail that are sent, with their caps ("subject: 160 characters").
    fields: tuple[str, ...] = ()
    quarantined_never_sent: bool = True
    price_in_per_1m: float | None = None
    price_out_per_1m: float | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)


class Backend(Protocol):
    level: Level
    remote: bool

    async def run(self, task: Task, payload: dict[str, Any]) -> TaskResult: ...

    async def test(self) -> TestResult: ...

    def disclosure(self) -> Disclosure: ...

    def estimate(self, tokens_in: int, tokens_out: int) -> float | None: ...
