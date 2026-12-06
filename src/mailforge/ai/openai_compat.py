"""OpenAI-compatible chat backend (local servers, hosted OpenAI-style APIs, platforms)."""

from __future__ import annotations

from typing import Any

from ..llm.bridge import _inline_refs, _strip_think
from ..llm.structured import json_schema_for
from ._http import HttpBackend
from .base import BackendError, Task


class OpenAICompatBackend(HttpBackend):
    async def _complete(self, task: Task, messages: list[dict[str, str]], attempt: int) -> str:
        schema = _inline_refs(json_schema_for(task.output))
        if attempt == 0:
            response_format: dict[str, Any] = {
                "type": "json_schema",
                "json_schema": {"name": task.name, "strict": True, "schema": schema},
            }
        else:
            response_format = {"type": "json_object"}
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": task.temperature,
            "max_tokens": task.max_output_tokens,
            "response_format": response_format,
        }
        headers: dict[str, str] = {}
        if self.level == "local":
            body["priority"] = 3  # background work, never a person waiting
            headers["X-SF-Client"] = "mailforge"
        else:
            for k, v in self.extra_body.items():  # provider extras, never overriding ours
                body.setdefault(str(k), v)
        if self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        answer = await self._post_json(f"{self.base_url}/chat/completions", body, headers)
        msg = answer["choices"][0]["message"]
        text = msg.get("content") or ""  # never reasoning_content: that is the model thinking, not the answer
        if not isinstance(text, str):
            raise BackendError("unexpected answer shape")
        return _strip_think(text)
