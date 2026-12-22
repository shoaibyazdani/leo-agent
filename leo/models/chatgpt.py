"""ChatGPT subscription transport. Always stream, even for complete()."""
from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx

from leo.chatgpt import RESOURCE, PlanError, manage
from leo.config import ModelProviderConfig
from leo.contracts import ModelRequest, ModelResponse, StreamChunk
from leo.models.provider import (
    ModelEmptyOutputError,
    ModelError,
    ModelTransportError,
    OpenAIResponsesProvider,
    iter_sse,
)


def _failure(error: Any) -> ModelError:
    code = error.get("code") if isinstance(error, dict) else None
    if code == "subscription_sharing_usage_limit_exceeded":
        return ModelError(
            "ChatGPT plan limit reached. Wait for reset or switch with /model.",
            code=code, kind="auth_quota",
        )
    if code == "subscription_sharing_usage_unavailable":
        return ModelError(
            "ChatGPT plan usage unavailable. Check plan access or switch with /model.",
            code=code, kind="auth_quota",
        )
    return ModelError("ChatGPT request failed. Check the connection and model under Models.")


class ChatGPTProvider(OpenAIResponsesProvider):
    def __init__(self, config: ModelProviderConfig, name: str, data: Path) -> None:
        super().__init__(config, name=name)
        self.data = data

    async def _events(self, request: ModelRequest) -> AsyncIterator[StreamChunk | ModelResponse]:
        body = self._body(request, stream=True)
        body["model"] = self.model
        body.pop("temperature", None)
        rejected = ""
        started = time.perf_counter()
        try:
            for attempt in range(2):
                token = await asyncio.to_thread(manage, self.data, "token", model=self.model, rejected=rejected)
                # Never send OAuth to a configurable gateway or follow redirects.
                async with self._client.stream(
                    "POST", RESOURCE + "/responses", headers={"Authorization": "Bearer " + token},
                    json=body, follow_redirects=False, timeout=self.timeout,
                ) as response:
                    if response.status_code == 401 and not attempt:
                        rejected = token
                        continue
                    if not response.is_success:
                        await response.aread()
                        try:
                            detail = response.json()
                        except ValueError:
                            detail = {}
                        raise _failure(detail.get("error") if isinstance(detail, dict) else None)
                    state = self._new_state(request)
                    async for event in iter_sse(response):
                        kind = event.get("type")
                        payload = event.get("response") or {}
                        if kind in ("response.failed", "error") or event.get("error"):
                            raise _failure(payload.get("error") or event.get("error") or event)
                        if kind == "response.incomplete":
                            raise ModelError("ChatGPT response was incomplete.")
                        if kind == "response.completed":
                            if payload.get("status") != "completed":
                                raise ModelError("ChatGPT returned an invalid completion.")
                            result = self._parse(payload, request, (time.perf_counter() - started) * 1000)
                            if not result.content and not result.tool_calls:
                                raise ModelEmptyOutputError(self.name, result.finish_reason)
                            if result.content and not state["text"]:
                                yield StreamChunk(kind="text", text=result.content)
                            yield result
                            return
                        for text in self._event_chunks(event, state):
                            yield StreamChunk(kind="text", text=text)
                        for text in self._event_reasoning(event, state):
                            yield StreamChunk(kind="reasoning", text=text)
                    raise ModelTransportError("ChatGPT stream interrupted — connection dropped mid-response.")
        except PlanError as exc:
            raise ModelError(str(exc)) from None
        except httpx.HTTPError:
            raise ModelTransportError("ChatGPT connection interrupted.") from None

    async def complete(self, request: ModelRequest) -> ModelResponse:
        result = None
        async for item in self._events(request):
            if isinstance(item, ModelResponse):
                result = item
        if result is None:
            raise ModelError("ChatGPT returned no completion.")
        return result

    async def stream_events(self, request: ModelRequest) -> AsyncIterator[StreamChunk]:
        self.last_usage = None
        self.last_tool_calls = []
        self.last_content = ""
        self.last_finish_reason = None
        text_parts: list[str] = []
        reasoning_yielded = False
        try:
            async for item in self._events(request):
                if isinstance(item, StreamChunk):
                    if item.kind == "text" and item.text:
                        text_parts.append(item.text)
                    elif item.kind == "reasoning" and item.text:
                        reasoning_yielded = True
                    yield item
                    continue
                self.last_usage = item.usage
                self.last_content = item.content
                self.last_tool_calls = item.tool_calls
                self.last_finish_reason = item.finish_reason
                self.last_reasoning = item.reasoning
                self.last_reasoning_summary = item.reasoning_summary
        except ModelError as error:
            # Same three-state contract as the HTTP providers, so the turn
            # loop can discard/continue instead of replaying delivered text.
            partial = "".join(text_parts)
            if partial.strip():
                error.partial_state = "final_text"
                error.partial_text = partial
            elif reasoning_yielded:
                error.partial_state = "reasoning_tool"
            raise
