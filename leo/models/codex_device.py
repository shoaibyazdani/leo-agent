"""Use an ephemeral Codex turn for inference, with LEO retaining tool execution."""
from __future__ import annotations

import json
import time
from pathlib import Path

from ..chatgpt import PlanError
from ..codex_device import catalog, server
from ..contracts import ModelRequest, ModelResponse, StreamChunk
from .provider import ModelError, normalize_tool_calls, normalize_tool_spec, usage_from_counts

# A turn proposes calls only. LEO validates and approves them before execution.
CALL_FORMAT = {
    "type": "object", "additionalProperties": False, "required": ["answer", "calls"],
    "properties": {
        "answer": {"type": "string"},
        "calls": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["name", "arguments"],
            "properties": {"name": {"type": "string"}, "arguments": {"type": "string"}},
        }},
    },
}


class CodexProvider:
    def __init__(self, config, name: str, data: Path):
        self.config, self.name, self.data = config, name, data
        self.model = config.model
        self.capabilities = frozenset(config.capabilities)
        self.context_window = config.context_window

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    async def complete(self, request: ModelRequest) -> ModelResponse:
        if self.model not in catalog(self.data):
            raise ModelError("🔒 Reconnect with /chatgpt login or switch with /model.")
        start = time.monotonic()
        tools = [normalize_tool_spec(spec, "responses") for spec in request.tools]
        prompt = json.dumps({
            "history": [m.model_dump(mode="json", exclude_none=True) for m in request.messages],
            "available_tools": tools,
        }, ensure_ascii=False)
        instructions = (
            "Answer as LEO using the supplied conversation history, respecting its role order. "
            "Do not run commands or use local tools. If tools are offered, return proposed "
            "calls with JSON-encoded object arguments, or a final answer and an empty calls list."
        )
        fmt = request.response_format or {}
        schema = CALL_FORMAT if tools else (fmt.get("json_schema") or {}).get("schema")
        if fmt and not schema:
            instructions += " Return valid JSON only."
        usage, answer = {}, ""
        try:
            async with server(self.data, self.config.timeout_seconds) as client:
                account = (await client.rpc("account/read")).get("account") or {}
                if account.get("type") != "chatgpt":
                    raise ModelError("🔒 Sign in with /chatgpt login.")
                thread = await client.rpc(
                    "thread/start", model=self.model, ephemeral=True, sandbox="read-only",
                    approvalPolicy="never", environments=[], baseInstructions=instructions,
                    allowProviderModelFallback=False,
                )
                turn = await client.rpc(
                    "turn/start", threadId=thread["thread"]["id"], outputSchema=schema,
                    input=[{"type": "text", "text": prompt, "text_elements": []}],
                )
                turn_id = turn["turn"]["id"]
                while True:
                    method, params = await client.event()
                    if params.get("turnId", turn_id) != turn_id:
                        continue
                    if method == "thread/tokenUsage/updated":
                        usage = params["tokenUsage"]["total"]
                    elif method == "item/completed" and params["item"]["type"] == "agentMessage":
                        answer = params["item"]["text"]
                    elif method == "turn/completed" and params["turn"]["id"] == turn_id:
                        if params["turn"]["status"] != "completed" or not answer:
                            raise ModelError("⚠️ Codex turn failed. Check /chatgpt usage or /chatgpt status.")
                        break
            calls = []
            if tools:
                output = json.loads(answer)
                answer = output["answer"]
                names = {tool["name"] for tool in tools}
                for call in output["calls"]:
                    if call["name"] not in names or not isinstance(json.loads(call["arguments"]), dict):
                        raise ValueError
                calls = normalize_tool_calls(output["calls"], "openai")
            if fmt and not calls:
                json.loads(answer)
            if not answer and not calls:
                raise ValueError
        except PlanError as exc:
            raise ModelError(str(exc)) from None
        except (ValueError, TypeError, KeyError):
            raise ModelError("Codex returned an invalid response.") from None
        return ModelResponse(
            content=answer, model=self.model, provider=self.name, tool_calls=calls,
            finish_reason="tool_calls" if calls else "stop",
            usage=usage_from_counts(usage.get("inputTokens"), usage.get("outputTokens"),
                                    self.config, request, answer, (time.monotonic() - start) * 1000),
        )

    async def stream_events(self, request):
        # Buffer the structured envelope so chat never sees partial tool JSON.
        result = await self.complete(request)
        self.last_usage = result.usage
        self.last_content = result.content
        self.last_tool_calls = result.tool_calls
        self.last_finish_reason = result.finish_reason
        if result.content:
            yield StreamChunk(kind="text", text=result.content)

    async def stream(self, request):
        async for chunk in self.stream_events(request):
            yield chunk.text

    async def aclose(self):
        pass  # each turn owns its subprocess
