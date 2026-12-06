"""Anthropic-compatible (Messages API) backend over httpx; no SDK dependency."""

from __future__ import annotations

from typing import Any

import httpx

from ._http import HttpBackend, map_status
from .base import BackendError, Task

ANTHROPIC_VERSION = "2023-06-01"


class AnthropicCompatBackend(HttpBackend):
    def _messages_url(self) -> str:
        base = self.base_url
        if base.endswith("/v1"):
            base = base[: -len("/v1")]
        return f"{base}/v1/messages"

    async def _complete(self, task: Task, messages: list[dict[str, str]], attempt: int) -> str:
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        convo = [m for m in messages if m["role"] != "system"]
        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": task.max_output_tokens,
            "temperature": task.temperature,
            "system": system,
            "messages": convo,
        }
        for k, v in self.extra_body.items():
            body.setdefault(str(k), v)
        headers = {"anthropic-version": ANTHROPIC_VERSION, "content-type": "application/json"}
        if self._key:
            headers["x-api-key"] = self._key
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(self._messages_url(), json=body, headers=headers)
        try:
            err_body = resp.json() if resp.status_code >= 400 else None
        except ValueError:
            err_body = resp.text[:200] if resp.status_code >= 400 else None
        err = map_status(resp.status_code, err_body)
        if err is not None:
            raise err
        blocks = resp.json().get("content")
        if not isinstance(blocks, list):
            raise BackendError("unexpected answer shape")
        return "".join(str(b.get("text", "")) for b in blocks if isinstance(b, dict) and b.get("type") == "text")
