"""Shared plumbing for the HTTP backends: status mapping, the run loop, test()."""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..privacy import check_outgoing

from .base import (
    BackendAuth,
    BackendBusy,
    BackendError,
    BackendRefused,
    Disclosure,
    Level,
    PlanLimitReached,
    Task,
    TaskResult,
    TestResult,
)
from .prompt_rules import build_messages, disclosed_fields, restrict_to_sent_ids, sent_ids, validate_output
from .tasks import get_task

log = logging.getLogger(__name__)

#: A model answer is never this big; a server that sends more is cut off.
MAX_RESPONSE_BYTES = 4 * 1024 * 1024

#: A fictional mail for the connection test. Nothing real is ever sent by Test.
FICTIONAL_MAIL = {
    "items": [
        {
            "id": 1,
            "from": "Example Shop <orders@example.test>",
            "subject": "Invoice 1042 due 20 December",
            "attachments": ["invoice-1042.pdf"],
            "screening_status": "CONTENT",
            "excerpt": "Hello, your invoice for 12,000 JPY is attached. Please pay by 20 December.",
        }
    ]
}


#: Words in an error body that mean "the plan or balance is spent", not "slow
#: down". Kept as one small table so a provider's wording is added in one place.
PLAN_MARKERS = ("insufficient_quota", "insufficient", "quota", "balance", "billing", "plan", "usage limit")
_PLAN_RE = re.compile(r"(?<![a-z])(?:" + "|".join(re.escape(m) for m in PLAN_MARKERS) + r")(?![a-z])")

#: MiniMax-style ``base_resp.status_code`` values that mean the plan or balance
#: is spent (the HTTP status is 200 for these).
PLAN_STATUS_CODES = frozenset({1008, 2056})


def _has_plan_marker(text: str) -> bool:
    return _PLAN_RE.search(text.lower()) is not None  # whole words: "explanation" is not "plan"


def map_status(status: int, body: Any = None) -> BackendError | None:
    """The error for an HTTP status (None when it is a success)."""
    if status < 400:
        return None
    text = str(body)[:400].lower() if body is not None else ""
    if status == 402 or (status == 429 and _has_plan_marker(text)):
        return PlanLimitReached("plan limit reached", status)
    if status in (401, 403):
        return BackendAuth("the key was refused", status)
    if status == 409:
        return BackendRefused("the server refused the request", status)
    if status in (429, 503):
        return BackendBusy("the server is busy or rate limited", status)
    return BackendError(f"HTTP {status}", status)


def plan_limit_in_body(body: Any) -> PlanLimitReached | None:
    """A provider that answers HTTP 200 with an error object (``base_resp``) when
    the plan or balance is spent. Only a recognised plan/quota meaning counts;
    any other non-zero code is left to the normal failure path."""
    resp = body.get("base_resp") if isinstance(body, dict) else None
    if not isinstance(resp, dict):
        return None
    code = resp.get("status_code")
    if code in (0, None, "0"):
        return None
    try:
        known = int(code) in PLAN_STATUS_CODES
    except (TypeError, ValueError):
        known = False
    if known or _has_plan_marker(str(resp.get("status_msg") or "")):
        return PlanLimitReached("plan limit reached", 200)
    return None


def _host(url: str) -> str:
    return urlsplit(url).hostname or ""


class HttpBackend:
    """Common behaviour; subclasses implement :meth:`_complete`."""

    level: Level
    remote: bool

    def __init__(
        self,
        *,
        level: Level,
        remote: bool,
        base_url: str,
        model: str,
        key: str = "",
        extra_body: dict[str, Any] | None = None,
        price_in_per_1m: float | None = None,
        price_out_per_1m: float | None = None,
        timeout: float = 120.0,
    ) -> None:
        self.level = level
        self.remote = remote
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.model = str(model or "").strip()
        self._key = str(key or "").strip()
        self.extra_body = dict(extra_body or {})
        self.price_in_per_1m = price_in_per_1m
        self.price_out_per_1m = price_out_per_1m
        self.timeout = timeout
        self.name = f"{level}:{_host(self.base_url)}"

    def __repr__(self) -> str:  # never leak the key through a debug print
        return f"{type(self).__name__}(level={self.level!r}, host={_host(self.base_url)!r}, model={self.model!r}, key={'set' if self._key else 'none'})"

    # -- to implement ------------------------------------------------------
    async def _complete(self, task: Task, messages: list[dict[str, str]], attempt: int) -> str:
        raise NotImplementedError

    # -- shared ------------------------------------------------------------
    async def _post_json(self, url: str, body: dict[str, Any], headers: dict[str, str]) -> Any:
        """POST and return the parsed JSON answer; HTTP and provider-body errors
        become the matching :class:`BackendError`."""
        check_outgoing(body)  # a private person's address never goes to a model
        chunks: list[bytes] = []
        size = 0
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            async with client.stream("POST", url, json=body, headers=headers) as resp:
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_RESPONSE_BYTES:
                        raise BackendError("the answer is too large", resp.status_code)
                    chunks.append(chunk)
        raw = b"".join(chunks)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except ValueError:  # includes bad UTF-8
            parsed = None
        err = map_status(resp.status_code, parsed if parsed is not None else raw[:200].decode('utf-8', 'replace'))
        if err is not None:
            raise err
        if parsed is None:
            raise ValueError("the answer was not JSON")
        err = plan_limit_in_body(parsed)
        if err is not None:
            raise err
        return parsed

    async def run(self, task: Task, payload: dict[str, Any]) -> TaskResult:
        messages = build_messages(task, payload, remote=self.remote)
        if messages is None:
            return TaskResult(None, "nothing_to_send", self.name, self.model)
        sent = sent_ids(task, payload, self.remote)
        calls = 0
        last = "invalid"
        for attempt in (0, 1):  # one retry, only for an answer that fails the schema
            calls += 1
            try:
                text = await self._complete(task, messages, attempt)
            except PlanLimitReached:
                return TaskResult(None, "plan_limit", self.name, self.model, "Plan limit reached", calls)
            except BackendAuth as exc:
                return TaskResult(None, "auth", self.name, self.model, str(exc), calls)
            except BackendRefused as exc:
                return TaskResult(None, "refused", self.name, self.model, str(exc), calls)
            except BackendBusy as exc:
                return TaskResult(None, "busy", self.name, self.model, str(exc), calls, exc.status)
            except BackendError as exc:
                if exc.status == 400 and attempt == 0:  # server may not take json_schema: ask once more plainly
                    last = "unavailable"
                    continue
                return TaskResult(None, "unavailable", self.name, self.model, str(exc), calls)
            except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
                log.warning("ai backend %s: %s", self.name, type(exc).__name__)
                return TaskResult(None, "unavailable", self.name, self.model, type(exc).__name__, calls)
            data = restrict_to_sent_ids(task, validate_output(task, text), sent)
            if data is not None:
                return TaskResult(data, "ok", self.name, self.model, "", calls)
            last = "invalid"
        return TaskResult(None, last, self.name, self.model, "", calls)

    async def test(self) -> TestResult:
        task = get_task("needs")
        messages = build_messages(task, FICTIONAL_MAIL, remote=self.remote)
        assert messages is not None
        res = TestResult(model=self.model)
        t0 = time.monotonic()
        try:
            text = await self._complete(task, messages, 0)
        except PlanLimitReached:
            res.reachable = res.auth = res.plan_limit = True
        except BackendAuth:
            res.reachable = True
            res.detail = "The server answered but refused the key."
        except (BackendBusy, BackendRefused) as exc:
            res.reachable = res.auth = True
            res.detail = f"The server answered {exc.status}: {exc}"
        except BackendError as exc:
            res.reachable = res.auth = True
            res.detail = (
                "The server does not know this model." if exc.status in (400, 404) else f"The server answered {exc.status}."
            )
        except httpx.HTTPError as exc:
            res.detail = f"Could not connect ({type(exc).__name__})."
        except (ValueError, KeyError, IndexError, TypeError):
            res.reachable = res.auth = res.model_ok = True
            res.detail = "The answer was not in the expected format."
        else:
            res.reachable = res.auth = res.model_ok = True
            res.json_ok = validate_output(task, text) is not None
            if not res.json_ok:
                res.detail = "The model answered, but not with valid JSON for the task."
        res.latency_ms = int((time.monotonic() - t0) * 1000)
        return res

    def disclosure(self) -> Disclosure:
        task = get_task("draft")  # the widest set of fields any task sends
        notes: list[str] = []
        if self.level == "platform":
            notes.append("The platform may keep this text in its own sessions and memory.")
        if self.remote:
            notes.append("Quarantined and held mail is never sent.")
        return Disclosure(
            level=self.level,
            remote=self.remote,
            host=_host(self.base_url),
            fields=disclosed_fields(task),
            price_in_per_1m=self.price_in_per_1m,
            price_out_per_1m=self.price_out_per_1m,
            notes=tuple(notes),
        )

    def estimate(self, tokens_in: int, tokens_out: int) -> float | None:
        if not self.remote:
            return 0.0
        if self.price_in_per_1m is None or self.price_out_per_1m is None:
            return None
        return tokens_in / 1e6 * self.price_in_per_1m + tokens_out / 1e6 * self.price_out_per_1m
