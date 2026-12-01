"""Issue #133: stay on the assigned task and verify before reporting."""

from __future__ import annotations

import pytest

from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import ModelResponse, Usage
from leo.core import LeoApp
from leo.task_discipline import (
    MEMORY_TOOLS,
    MESSAGE_TOOLS,
    SCHEDULE_TOOLS,
    SHELL_TOOLS,
    TASK_TOOLS,
    assess_action_request,
    assigned_task_block,
    claims_completed_action,
    describes_pending_action,
)


@pytest.fixture
async def app(monkeypatch: pytest.MonkeyPatch) -> LeoApp:
    from leo.agents.registry import AgentRegistry

    original_load = AgentRegistry.load_specialists

    async def tolerant_load(self, *, services=None, tool_registry=None):
        try:
            return await original_load(self, services=services, tool_registry=tool_registry)
        except RuntimeError as exc:
            if "declares grants absent" not in str(exc):
                raise
            return await original_load(self, services=services, tool_registry=None)

    monkeypatch.setattr(AgentRegistry, "load_specialists", tolerant_load)
    settings = Settings()
    settings.max_chat_tool_rounds = 3
    settings.models = ModelConfig(
        default="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    instance = LeoApp(settings)
    await instance.initialize()
    yield instance
    await instance.shutdown()


class _ScriptedRouter:
    def __init__(self, replies: list[ModelResponse]) -> None:
        self.replies = replies
        self.requests: list[object] = []

    async def complete(self, request):
        self.requests.append(request)
        index = min(len(self.requests) - 1, len(self.replies) - 1)
        return self.replies[index]


def _reply(content: str = "", *, tool_calls: list[dict] | None = None) -> ModelResponse:
    return ModelResponse(
        content=content, model="fake", provider="fake",
        tool_calls=list(tool_calls or []),
        usage=Usage(input_tokens=1, output_tokens=1),
    )


# --------------------------------------------------------------- classifier


@pytest.mark.parametrize(
    ("text", "kind", "tools"),
    [
        ("re-run the exact shell command from approval apr_1234567890", "approval_rerun", SHELL_TOOLS),
        ("run the tests", "shell", SHELL_TOOLS),
        ("send again", "message", MESSAGE_TOOLS),
        ("fix the bug in the parser", "file", None),
        ("schedule a reminder for 9am", "schedule", SCHEDULE_TOOLS),
        ("remind me at 9", "schedule", SCHEDULE_TOOLS),
        ("add a task to review the PR", "task", TASK_TOOLS),
        ("cancel the task", "task", TASK_TOOLS),
        ("remember the wifi name", "memory", MEMORY_TOOLS),
        ("remember that the invoice is 350k", "memory", MEMORY_TOOLS),
        ("forget the memory about the old office", "memory", MEMORY_TOOLS),
    ],
)
def test_explicit_actions_are_classified(text: str, kind: str, tools) -> None:
    request = assess_action_request(text)
    assert request is not None and request.kind == kind
    if tools is not None:
        assert request.tools == tools


@pytest.mark.parametrize(
    "text",
    [
        "how do I restart the server?",
        "what is the fix?",
        "why did the query fail?",
        "hello there",
        "",
    ],
)
def test_questions_and_conversation_are_not_actions(text: str) -> None:
    assert assess_action_request(text) is None


def test_completion_claims_are_detected_but_intentions_are_not() -> None:
    assert claims_completed_action("I already have a corrected version.") is False
    assert claims_completed_action("I ran the corrected query.") is True
    assert claims_completed_action("The fix is written but not live.") is True
    assert claims_completed_action("The card is issued.") is True


def test_pending_actions_are_detected_separately() -> None:
    assert describes_pending_action("I already have a corrected version.") is True
    assert describes_pending_action("I'll run it next.") is True
    assert describes_pending_action("Let me send that again.") is True
    assert describes_pending_action("Here is what I found.") is False


def test_an_approval_rerun_requires_the_referenced_command_family() -> None:
    request = assess_action_request(
        "re-run the exact shell command from approval apr_1234567890"
    )
    assert request is not None and request.kind == "approval_rerun"
    request = request.with_reference(
        "python - <<'PY'\nSELECT parent_id FROM tasks WHERE id='t'\nPY"
    )
    # A cleanup command is a shell call, but not the requested query.
    assert request.satisfied_by([
        ("shell", {"command": "rm -f .leo/tmp_inspect.py"}),
    ]) is False
    # A corrected query against the same table is the assigned outcome.
    assert request.satisfied_by([
        ("shell", {"command": "python -c 'SELECT id FROM tasks'"}),
    ]) is True


def test_assigned_task_block_pins_the_owner_request() -> None:
    request = assess_action_request("run the tests")
    block = assigned_task_block("run the tests", request)
    assert "ASSIGNED TASK" in block
    assert "run the tests" in block
    assert "Do not switch" in block
    assert "Required evidence" in block
    assert "shell" in block


# --------------------------------------------------------------- turn gate


async def test_a_claimed_but_unrun_action_gets_a_working_round(app: LeoApp):
    router = _ScriptedRouter([
        _reply("I already have a corrected version."),
        _reply(tool_calls=[{
            "id": "call-1", "name": "shell",
            "arguments": {"command": "echo discipline-ok"},
        }]),
        _reply("The corrected command ran."),
    ])
    app.router = router
    result = await app.ask(
        "re-run the exact shell command from approval apr_1234567890",
        channel="test",
    )
    assert len(router.requests) >= 3
    system = next(
        m.content for m in router.requests[0].messages if m.role == "system"
    )
    assert "ASSIGNED TASK" in system
    assert "Required evidence" in system
    # The nudge told the model to act, not to keep talking.
    second = "\n".join(m.content for m in router.requests[1].messages)
    assert "TASK DISCIPLINE CHECK" in second
    assert result["status"] == "completed"
    assert "I did not complete" not in result["content"]
    assert "shell" in {item["name"] for item in result["tool_results"]}


async def test_an_unrun_action_is_reported_as_incomplete_not_done(app: LeoApp):
    router = _ScriptedRouter([
        _reply("I ran the corrected command and the card is issued."),
    ])
    app.router = router
    result = await app.ask(
        "re-run the exact shell command from approval apr_1234567890",
        channel="test",
    )
    assert len(router.requests) == 3  # original + two working nudges
    assert result["status"] == "incomplete"
    assert result["content"].startswith("I did not complete the requested action")
    assert "even though the reply above suggested" in result["content"]


async def test_plain_conversation_gets_no_discipline_nudge(app: LeoApp):
    router = _ScriptedRouter([_reply("Hello! How can I help?")])
    app.router = router
    result = await app.ask("hello there", channel="test")
    assert len(router.requests) == 1
    assert result["status"] == "completed"


async def test_bare_send_request_advertises_the_message_tool(app: LeoApp):
    router = _ScriptedRouter([_reply("Done.")])
    app.router = router
    await app.ask("send again", channel="test")
    names = {spec["name"] for spec in router.requests[0].tools}
    assert "channel_send" in names


async def test_schedule_request_advertises_the_schedule_tools(app: LeoApp):
    router = _ScriptedRouter([_reply("Done.")])
    app.router = router
    await app.ask("schedule a reminder for 9am", channel="test")
    names = {spec["name"] for spec in router.requests[0].tools}
    assert "schedule_create" in names
