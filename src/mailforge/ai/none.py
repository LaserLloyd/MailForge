"""The no-AI level: nothing is sent anywhere; every task falls back to its rules."""

from __future__ import annotations

from typing import Any

from .base import Disclosure, Task, TaskResult, TestResult


class NoneBackend:
    level = "none"
    remote = False
    name = "none"

    async def run(self, task: Task, payload: dict[str, Any]) -> TaskResult:
        return TaskResult(None, "none", self.name)

    async def test(self) -> TestResult:
        return TestResult(reachable=True, auth=True, model_ok=True, json_ok=True, detail="No AI backend is chosen.")

    def disclosure(self) -> Disclosure:
        return Disclosure(level="none", remote=False, host="", fields=(), notes=("No mail text leaves this machine.",))

    def estimate(self, tokens_in: int, tokens_out: int) -> float | None:
        return 0.0
