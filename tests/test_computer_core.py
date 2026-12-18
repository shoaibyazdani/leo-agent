"""The LEO computer operator core: command grammar, safety gate, approvals, loop.

The grammar and gate cases come from the upstream Freefall suite (MIT); the
approval and loop cases are LEO's own, checking that a desktop confirmation is
an ordinary LEO approval and that one bad line never runs the rest of its reply.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from leo import db
from leo.computer import (
    Command,
    DryRunBackend,
    Frame,
    LineParser,
    Operator,
    OperatorConfig,
    Rejected,
    SafetyGate,
    build_gate,
    parse_line,
)
from leo.computer.approvals import LeoApprovalRequester
from leo.computer.decide.fake import FakeDecider
from leo.computer.decide.local import risky
from leo.computer.elements import parse_table
from leo.config import Settings
from leo.contracts import RiskLevel, RiskReason
from leo.events import EventBus
from leo.security.permissions import PermissionManagerImpl


def cmd(line: str, **kw) -> Command:
    parsed = parse_line(line, **kw)
    assert isinstance(parsed, Command), parsed
    return parsed


# -- grammar ---------------------------------------------------------------


def test_basic_verbs():
    assert cmd("move 10 20").args == {"x": 10, "y": 20}
    assert cmd("click 5 6").args == {"x": 5, "y": 6, "button": "left", "count": 1}
    assert cmd("click 5 6 right x2").args == {
        "x": 5,
        "y": 6,
        "button": "right",
        "count": 2,
    }
    assert cmd("drag 1 2 3 4").args == {"x1": 1, "y1": 2, "x2": 3, "y2": 4}
    assert cmd('type "hello world"').args == {"text": "hello world"}
    assert cmd("press cmd+shift+t").args == {"keys": ["cmd", "shift", "t"]}
    assert cmd("press Enter").args == {"keys": ["return"]}
    assert cmd("wait 250").args == {"ms": 250}
    assert cmd('done "searched"').args == {"text": "searched"}


def test_lenient_forms():
    assert cmd("- click 10, 20").args["x"] == 10
    assert cmd("1. click(10, 20)").args["y"] == 20
    assert cmd("`press cmd+l`").args["keys"] == ["cmd", "l"]
    assert cmd("click 10.6 20.2").args == {
        "x": 11,
        "y": 20,
        "button": "left",
        "count": 1,
    }
    assert cmd("type “smart quotes”").args["text"] == "smart quotes"


def test_prose_is_ignored_and_bad_lines_are_rejected():
    assert parse_line("I will open the browser now.") is None
    assert parse_line("") is None
    assert isinstance(parse_line("click 10"), Rejected)
    assert isinstance(parse_line("press cmd+notakey"), Rejected)
    assert isinstance(parse_line("wait 999999"), Rejected)
    assert isinstance(parse_line("click 2000 10", width=1280, height=800), Rejected)
    assert isinstance(parse_line('type ""'), Rejected)


def test_cut_off_quoted_text_is_rejected():
    for line in (
        'type "rm -rf ~/Doc',
        'say "half',
        "type 'x",
        'type "',
        'done "all good',
    ):
        parsed = parse_line(line)
        assert isinstance(parsed, Rejected) and "unterminated" in parsed.reason, line


def test_incremental_parser_emits_only_complete_lines():
    parser = LineParser(width=1280, height=800)
    assert parser.feed("click 1") == []
    assert parser.feed("0 20\npre") and parser.buffer == "pre"


# -- gate ------------------------------------------------------------------


def el(n, role, title, x, y, w=24, h=8, **kw):
    return dict(n=n, role=role, title=title, x=x, y=y, w=w, h=h, **kw)


def table(*elements):
    return parse_table(
        {
            "table": "t1",
            "frame_seq": 1,
            "frame": [1280, 800],
            "elements": list(elements),
        }
    )


FORM = table(
    el(1, "AXButton", "Home", 40, 2),
    el(4, "AXTextField", "Name", 2, 14, w=80),
    el(5, "AXTextField", "Email", 2, 24, w=80),
    el(10, "AXButton", "Submit", 2, 54, id="form-submit"),
    el(15, "AXButton", "Delete selected", 60, 70, w=40),
)


async def run_gate(
    line: str, *, risk: float = 0.0, elements=FORM, confirm=None, **kw
) -> object:
    gate = SafetyGate(
        FakeDecider({"risk": risk, "step_done": 1.0}),
        confirm=confirm,
        live=confirm is not None,
        **kw,
    )
    command = cmd(line, elements=elements)
    return await gate.check(command)


async def test_risky_names_ask_whatever_the_score():
    low = await run_gate("press #15", risk=0.0)
    assert low.action == "confirm" and "Delete selected" in low.reason


async def test_a_denied_line_never_runs():
    verdict = await run_gate('type "rm -rf ~/Documents"', risk=0.0)
    assert verdict.action == "deny"


async def test_a_plain_click_is_allowed_at_low_risk():
    verdict = await run_gate("click 10 10", risk=0.0)
    assert verdict.action == "allow"


def test_the_offline_heuristic_is_conservative():
    assert risky("Delete the report")
    assert risky("Send email")
    assert risky("Pay now")
    assert not risky("Open the settings window")


# -- approvals -------------------------------------------------------------


@pytest.fixture
async def policy_env(tmp_path, monkeypatch):
    from leo import db

    monkeypatch.chdir(tmp_path)
    db.set_db_path(tmp_path / "test.db")
    await db.initialize()
    settings = Settings()
    settings.security.allowed_roots = [tmp_path]
    return SimpleNamespace(
        settings=settings, permissions=PermissionManagerImpl(settings, EventBus())
    )


async def _resolve_when_pending(
    permissions, approval_id: str, approved: bool = True
) -> None:
    """Tap the card: resolve the pending approval as soon as it exists."""
    for _ in range(200):
        row = await db.fetchone(
            "SELECT status FROM approvals WHERE id=?", (approval_id,)
        )
        if row is not None and row["status"] == "pending":
            await permissions.resolve_approval(
                approval_id, approved, resolver="operator"
            )
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"approval {approval_id} never became pending")


async def _pending_id(permissions) -> str:
    for _ in range(200):
        pending = await permissions.pending_approvals()
        if pending:
            return str(pending[0]["id"])
        await asyncio.sleep(0.01)
    raise AssertionError("no approval became pending")


async def test_a_gate_confirmation_is_a_leo_approval_and_runs_once(
    policy_env, monkeypatch
):
    monkeypatch.setenv("LEO_NO_NOTIFY", "1")
    requester = LeoApprovalRequester(policy_env.permissions, poll_s=0.05)
    verdict = await run_gate("press #15", risk=0.0)
    assert verdict.action == "confirm"

    task = asyncio.create_task(
        requester.request(cmd("press #15", elements=FORM), verdict)
    )
    approval_id = await _pending_id(policy_env.permissions)
    row = await db.fetchone("SELECT * FROM approvals WHERE id=?", (approval_id,))
    metadata = json.loads(row["metadata"])
    assert metadata["action_class"] == "computer"
    assert row["risk"] == RiskLevel.HIGH.value
    assert row["action"] == "computer.exec"
    # The operator taps the card.
    await policy_env.permissions.resolve_approval(
        approval_id, True, resolver="operator"
    )
    decision = await task
    assert decision.allowed and decision.verified_approval
    # Consumed: the same approval cannot run the command twice.
    assert not await policy_env.permissions.consume_approval(approval_id)


async def test_a_denied_gate_confirmation_does_not_run(policy_env, monkeypatch):
    monkeypatch.setenv("LEO_NO_NOTIFY", "1")
    requester = LeoApprovalRequester(policy_env.permissions, poll_s=0.05)
    verdict = await run_gate("press #15", risk=0.0)
    task = asyncio.create_task(
        requester.request(cmd("press #15", elements=FORM), verdict)
    )
    approval_id = await _pending_id(policy_env.permissions)
    await policy_env.permissions.resolve_approval(
        approval_id, False, resolver="operator"
    )
    decision = await task
    assert decision.allowed is False and "denied" in decision.reason


async def test_build_gate_wires_the_real_approval_callback(policy_env, monkeypatch):
    monkeypatch.setenv("LEO_NO_NOTIFY", "1")
    gate = build_gate(FakeDecider({"risk": 0.0}), policy_env.permissions)
    assert gate.live is True and gate.confirm is not None


async def test_typed_text_is_not_persisted_in_approval_metadata(
    policy_env, monkeypatch
):
    monkeypatch.setenv("LEO_NO_NOTIFY", "1")
    requester = LeoApprovalRequester(policy_env.permissions, poll_s=0.05)
    secret = "hunter2-my-password"
    # Typing a line break presses Return mid-text, which always asks.
    verdict = await run_gate(f'type "{secret}\\n"', risk=0.0, elements=None)
    assert verdict.action == "confirm", verdict

    task = asyncio.create_task(
        requester.request(cmd(f'type "{secret}\\n"', elements=None), verdict)
    )
    approval_id = await _pending_id(policy_env.permissions)
    row = await db.fetchone("SELECT * FROM approvals WHERE id=?", (approval_id,))
    assert secret not in str(row["metadata"])
    assert secret not in str(row["reason"])
    assert "<" in str(row["metadata"])  # the preview says how much, not what

    await policy_env.permissions.resolve_approval(
        approval_id, False, resolver="operator"
    )
    await task


async def test_the_session_grant_button_is_what_a_computer_approval_consults(
    policy_env, monkeypatch
):
    """An "Always" tap on a computer card mints the exact grant the next call finds."""
    from leo.security import approval_buttons
    from leo.security.permissions import arguments_digest

    monkeypatch.setenv("LEO_NO_NOTIFY", "1")
    permissions = policy_env.permissions
    digest = arguments_digest({"command": "press #15", "verb": "press"})

    # The card offers only "Always this command", never workspace trust.
    keyboard = approval_buttons.build_keyboard(
        "apr_x", "computer.exec", resource="computer", arguments_digest=digest
    )
    labels = [b["text"] for row in keyboard["inline_keyboard"] for b in row]
    assert any("Always this command" in label for label in labels)
    assert not any("Trust workspace" in label for label in labels)

    # What the exact tap does (the gateway's "exact" branch).
    await permissions.grant_session(
        "computer.exec", "computer", 600, "operator", arguments_digest=digest
    )
    again = await permissions.authorize(
        "local",
        "computer.exec",
        "computer",
        RiskLevel.HIGH,
        arguments_digest=digest,
        risk_reason=RiskReason("computer: operator action", trustable=True),
    )
    assert again.allowed is True

    # The shell-only grant APIs refuse a computer action outright.
    with pytest.raises(ValueError):
        await permissions.grant_command_pattern(
            "press *", granted_by="operator", action="computer.exec"
        )
    with pytest.raises(ValueError):
        await permissions.grant_workspace("computer.exec", "/tmp", 600, "operator")


async def test_an_always_grant_for_a_computer_command_is_exact(policy_env, monkeypatch):
    monkeypatch.setenv("LEO_NO_NOTIFY", "1")
    permissions = policy_env.permissions
    grant_id = await permissions.grant_session(
        "computer.exec",
        "computer",
        600,
        "operator",
        arguments_digest="digest-3",
    )
    trusted = RiskReason("computer: operator action", trustable=True)
    granted = await permissions.authorize(
        "local",
        "computer.exec",
        "computer",
        RiskLevel.HIGH,
        arguments_digest="digest-3",
        risk_reason=trusted,
    )
    assert granted.allowed is True
    # A different command is not covered by that grant.
    other = await permissions.authorize(
        "local",
        "computer.exec",
        "computer",
        RiskLevel.HIGH,
        arguments_digest="digest-4",
        risk_reason=trusted,
    )
    assert other.allowed is False and other.requires_approval
    grants = await permissions.list_grants()
    assert any(g["id"] == grant_id for g in grants)


# -- loop ------------------------------------------------------------------


class ScriptedProvider:
    """LEO ModelProvider shape: one scripted reply per turn, streamed in chunks."""

    name = "scripted"

    def __init__(self, replies: list[str], chunk: int = 7) -> None:
        self.replies = replies
        self.chunk = chunk
        self.requests = []

    async def complete(self, request):  # pragma: no cover - the loop streams
        raise NotImplementedError

    async def stream(self, request):
        self.requests.append(request)
        reply = self.replies[min(len(self.requests) - 1, len(self.replies) - 1)]
        for i in range(0, len(reply), self.chunk):
            yield reply[i : i + self.chunk]


def make_operator(script: list[str], *, gate=None, backend=None, **cfg):
    provider = ScriptedProvider(script)
    backend = backend or DryRunBackend()
    gate = gate or SafetyGate(FakeDecider({"risk": 0.0}), platform="macos")
    config = OperatorConfig(max_turns=cfg.pop("max_turns", 3), **cfg)
    return Operator(provider, backend, gate=gate, config=config), provider, backend


def test_a_run_completes_and_records_commands():
    op, provider, backend = make_operator(['click 10 10\ndone "ok"\n'])
    result = asyncio.run(op.run("click somewhere"))
    assert result.status == "done" and result.summary == "ok"
    assert [c.verb for c in backend.ran] == ["click"]
    assert len(provider.requests) == 1
    # the prompt carries the screenshot in LEO's stored image shape
    image = provider.requests[0].messages[1].images[0]
    assert image["type"] == "image" and image["source"]["type"] == "base64"


def test_lines_after_done_never_run():
    op, _, backend = make_operator(['click 10 10\ndone "ok"\nclick 20 20\n'])
    result = asyncio.run(op.run("t"))
    assert result.status == "done"
    assert [c.verb for c in backend.ran] == ["click"]


def test_a_rejected_line_stops_the_rest_of_its_reply_but_not_the_run():
    op, provider, backend = make_operator(
        ['click 99999 10\ntype "hello"\ndone "ok"\n', 'done "ok"\n']
    )
    result = asyncio.run(op.run("t"))
    assert result.status == "done" and len(provider.requests) == 2
    assert not backend.ran
    assert any("did not run" in line for line in result.feedback)


def test_an_unconfirmed_gate_never_executes():
    # A confirm verdict from a gate with no approval channel is a denial: the
    # click on "Delete selected" must not run.
    gate = SafetyGate(FakeDecider({"risk": 0.0}), platform="macos")
    table = FORM
    backend = DryRunBackend(elements=table)
    op, _, _ = make_operator(['press #15\ndone "ok"\n'], gate=gate, backend=backend)
    result = asyncio.run(op.run("delete it"))
    assert result.status == "done"
    assert not backend.ran
    assert any(
        e.kind == "denied" and "approval channel" in e.detail for e in result.events
    )


def test_a_confirm_that_is_not_approved_never_executes():
    gate = SafetyGate(FakeDecider({"risk": 0.0}), platform="macos", live=True)

    async def refuse(command, verdict):
        return False

    gate.confirm = refuse
    backend = DryRunBackend(elements=FORM)
    op, _, _ = make_operator(['press #15\ndone "ok"\n'], gate=gate, backend=backend)
    result = asyncio.run(op.run("delete it"))
    assert not backend.ran
    assert any(
        e.kind == "denied" and "not confirmed" in e.detail for e in result.events
    )


def test_a_confirmed_line_runs_once_after_approval():
    gate = SafetyGate(FakeDecider({"risk": 0.0}), platform="macos", live=True)
    asked: list[str] = []

    async def approve(command, verdict):
        asked.append(command.raw)
        return True

    gate.confirm = approve
    backend = DryRunBackend(elements=FORM)
    op, _, _ = make_operator(['press #15\ndone "ok"\n'], gate=gate, backend=backend)
    result = asyncio.run(op.run("delete it"))
    assert asked == ["press #15"]
    assert [c.raw for c in backend.ran] == ["press #15"]
    assert result.status == "done"


def test_a_pixel_click_on_a_delete_button_asks():
    # The name floor must see the element under a pixel click, not only an
    # element command's own id.
    gate = SafetyGate(FakeDecider({"risk": 0.0}), platform="macos")
    backend = DryRunBackend(elements=FORM)
    op, _, _ = make_operator(['click 80 74\ndone "ok"\n'], gate=gate, backend=backend)
    result = asyncio.run(op.run("tidy"))
    assert not backend.ran
    assert any(e.kind == "denied" for e in result.events)


def test_a_live_backend_requires_a_live_gate():
    class RealBackend(DryRunBackend):
        dry_run = False

    with pytest.raises(ValueError, match="live gate"):
        make_operator(
            ['done "ok"\n'],
            gate=SafetyGate(FakeDecider({"risk": 0.0})),
            backend=RealBackend(),
            dry_run=False,
        )


def test_sensitive_open_asks():
    gate = SafetyGate(FakeDecider({"risk": 0.0}), platform="macos")
    backend = DryRunBackend()
    op, _, _ = make_operator(
        ['open "Terminal"\ndone "ok"\n'], gate=gate, backend=backend
    )
    result = asyncio.run(op.run("open a terminal"))
    assert not backend.ran
    assert any(e.kind == "denied" for e in result.events)


def test_a_real_backend_is_refused_whatever_the_config_says():
    class RealBackend(DryRunBackend):
        dry_run = False

    with pytest.raises(ValueError, match="live gate"):
        make_operator(
            ['done "ok"\n'],
            gate=SafetyGate(FakeDecider({"risk": 0.0})),
            backend=RealBackend(),
            dry_run=True,
        )


def test_build_gate_cannot_turn_confirmations_off(policy_env, monkeypatch):
    monkeypatch.setenv("LEO_NO_NOTIFY", "1")
    with pytest.raises(TypeError):
        build_gate(
            FakeDecider({"risk": 0.0}), policy_env.permissions, confirmations=False
        )


def test_a_failed_command_is_reported_not_counted_as_done():
    class FailingBackend(DryRunBackend):
        async def execute(self, cmd, *, dry_run=False):
            from leo.computer.loop import ExecResult

            return ExecResult(False, "stale target")

    op, _, _ = make_operator(['click 10 10\ndone "ok"\n'], backend=FailingBackend())
    result = asyncio.run(op.run("t"))
    assert result.status == "done"
    assert any(e.kind == "failed" and e.detail == "stale target" for e in result.events)


# -- model decider and screen reader ----------------------------------------


class JsonProvider:
    """LEO ModelProvider shape that streams one canned JSON reply."""

    name = "json"

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.requests = []

    async def complete(self, request):  # pragma: no cover - the decider streams
        raise NotImplementedError

    async def stream(self, request):
        self.requests.append(request)
        for i in range(0, len(self.reply), 11):
            yield self.reply[i : i + 11]


async def test_the_model_decider_validates_a_reply():
    from leo.computer.decide.base import MalformedDecision, Question
    from leo.computer.decide.model import ModelDecider

    reply = '{"answers": [{"name": "risk", "type": "score", "score": 3}]}'
    decider = ModelDecider(JsonProvider(reply))
    answers = await decider.decide([Question("risk", "score", "how risky?", levels=5)])
    assert answers[0].score == 3.0

    bad = ModelDecider(
        JsonProvider('{"answers": [{"name": "risk", "type": "score", "score": 9}]}')
    )
    with pytest.raises(MalformedDecision):
        await bad.decide([Question("risk", "score", "how risky?", levels=5)])
    with pytest.raises(MalformedDecision):
        await ModelDecider(JsonProvider("not json")).decide(
            [Question("risk", "score", "how risky?", levels=5)]
        )


async def test_the_model_decider_sends_the_frame_as_an_image():
    from leo.computer.decide.base import Question
    from leo.computer.decide.model import ModelDecider

    reply = '{"answers": [{"name": "risk", "type": "score", "score": 0}]}'
    provider = JsonProvider(reply)
    frame = Frame(jpeg=b"jpeg", width=10, height=10, t=0.0)
    await ModelDecider(provider).decide(
        [Question("risk", "score", "?", levels=5)], images=[frame]
    )
    image = provider.requests[0].messages[1].images[0]
    assert image["type"] == "image" and image["source"]["media_type"] == "image/jpeg"


async def test_the_screen_reader_drops_off_frame_rows_and_clamps_overflow():
    from leo.computer.reader import ModelScreenReader

    reply = (
        '{"elements": ['
        '{"role": "AXButton", "title": "Save", "x": 10, "y": 20, "w": 80, "h": 24},'
        '{"role": "AXButton", "title": "Off", "x": 9000, "y": -5, "w": 100, "h": 20},'
        '{"role": "AXButton", "title": "Overflow", "x": 80, "y": 30, "w": 100, "h": 100},'
        '{"role": "AXButton", "title": "Bool", "x": true, "y": 1, "w": 10, "h": 10},'
        '{"role": "AXButton", "title": "Missing", "y": 1, "w": 10, "h": 10},'
        '{"role": "AXButton", "title": "Inf", "x": 1e999, "y": 1, "w": 10, "h": 10},'
        '{"role": "", "title": "bad", "x": 1, "y": 1, "w": 20, "h": 20}'
        "]}"
    )
    frame = Frame(jpeg=b"", width=100, height=50, t=0.0)
    table = await ModelScreenReader(JsonProvider(reply)).read(frame)
    assert table is not None
    assert table.width == 100 and table.height == 50
    # "Off" (fully outside), "Bool" (bool coordinate) and "Inf" (infinite) are
    # dropped; the rest fit the frame.
    titles = [el.get("title") for el in table.elements.values()]
    assert titles == ["Save", "Overflow"]
    for el in table.elements.values():
        assert 0 <= el["x"] < 100 and 0 <= el["y"] < 50
        assert el["w"] <= 100 - el["x"] and el["h"] <= 50 - el["y"]


async def test_the_screen_reader_returns_no_table_for_a_malformed_reply():
    from leo.computer.reader import ModelScreenReader

    frame = Frame(jpeg=b"", width=100, height=50, t=0.0)
    assert (
        await ModelScreenReader(JsonProvider("I clicked the button")).read(frame)
        is None
    )
    assert await ModelScreenReader(JsonProvider('{"elements": []}')).read(frame) is None


def test_the_operator_uses_the_reader_when_the_backend_has_no_table():

    class Backend(DryRunBackend):
        async def elements(self):
            return None

    class Reader:
        called = 0

        async def read(self, frame):
            self.called += 1
            return parse_table(
                {
                    "table": "lm",
                    "frame_seq": 0,
                    "frame": [1280, 800],
                    "elements": [
                        {
                            "n": 1,
                            "role": "AXButton",
                            "title": "Delete selected",
                            "x": 60,
                            "y": 60,
                            "w": 40,
                            "h": 40,
                        }
                    ],
                }
            )

    reader = Reader()
    gate = SafetyGate(FakeDecider({"risk": 0.0}), platform="macos")
    op = Operator(
        ScriptedProvider(['press #1\ndone "ok"\n']),
        Backend(),
        gate=gate,
        config=OperatorConfig(max_turns=1),
        reader=reader,
    )
    result = asyncio.run(op.run("delete it"))
    assert reader.called == 1
    # The gate's name floor saw the element the reader produced: it asked,
    # and with no approval channel the press was denied.
    assert result.status == "done"
    assert any(e.kind == "denied" for e in result.events)


async def test_a_malformed_value_field_is_malformed_not_a_crash():
    """A missing or mistyped value must be MalformedDecision (the gate asks),
    never a KeyError (which the gate reads as a failed decider and falls back
    to the offline heuristic, which can allow)."""
    from leo.computer.decide.base import MalformedDecision, Question
    from leo.computer.decide.model import ModelDecider

    cases = [
        '{"answers": [{"name": "risk", "type": "score"}]}',
        '{"answers": [{"name": "risk", "type": "score", "score": "high"}]}',
        '{"answers": [{"name": "risk", "type": "score", "score": 1e999}]}',
        '{"answers": [{"name": "p", "type": "predicate"}]}',
        '{"answers": [{"name": "c", "type": "choice"}]}',
        '{"answers": [{"name": "c", "type": "choice", "choice": "x", "probabilities": [{"value": "x"}]}]}',
        '{"answers": [{"name": "c", "type": "choice", "choice": "x", "probabilities": [1, 2]}]}',
    ]
    questions = [
        Question("risk", "score", "?", levels=5),
        Question("p", "predicate", "?"),
        Question("c", "choice", "?", options=["x", "y"]),
    ]
    for reply in cases:
        with pytest.raises(MalformedDecision):
            await ModelDecider(JsonProvider(reply)).decide(questions)


async def test_the_gate_asks_when_the_decider_reply_is_malformed():
    from leo.computer.decide.model import ModelDecider

    reply = '{"answers": [{"name": "risk", "type": "score"}]}'
    gate = SafetyGate(ModelDecider(JsonProvider(reply)), platform="macos")
    verdict = await gate.check(cmd("click 10 10"))
    # Not an allow from the heuristic fallback: the gate asks.
    assert verdict.action == "confirm"


def test_a_denied_line_is_reported_to_the_planner():
    gate = SafetyGate(FakeDecider({"risk": 0.0}), platform="macos")
    backend = DryRunBackend(elements=FORM)
    op, _, _ = make_operator(['press #15\ndone "ok"\n'], gate=gate, backend=backend)
    asyncio.run(op.run("delete it"))
    assert any("(denied:" in line for line in op.confirmed)


def test_the_cli_never_goes_live_without_the_setting():
    from types import SimpleNamespace

    from leo.computer.cli import resolve_live

    settings = SimpleNamespace(computer=SimpleNamespace(live_actions=False))
    assert resolve_live(settings, True) is False
    assert resolve_live(settings, False) is False
    settings.computer.live_actions = True
    assert resolve_live(settings, True) is True
    assert resolve_live(settings, False) is False


async def test_the_cli_dry_run_uses_capture_capable_backends(monkeypatch, tmp_path):
    """A dry run needs frames for the reader, so it takes the read-only capture
    seam (recording input), not the null-capture dry backends."""
    from types import SimpleNamespace

    from leo.computer import cli as computer_cli
    from leo.integrations.desktop import registry

    picked: list[str] = []
    real_capture = registry.capture_backends
    real_live = registry.live_backends

    def spy_capture(display):
        picked.append("capture")
        return real_capture(display)

    def spy_live(display):
        picked.append("live")
        return real_live(display)

    monkeypatch.setattr(registry, "capture_backends", spy_capture)
    monkeypatch.setattr(registry, "live_backends", spy_live)
    monkeypatch.setattr(computer_cli, "_run", computer_cli._run)  # no-op, clarity

    class Backend:
        dry_run = True

        async def frame(self):
            from leo.computer.types import Frame

            return Frame(jpeg=b"", width=100, height=100, t=0.0)

        async def elements(self):
            return None

        async def execute(self, cmd, *, dry_run=False):
            from leo.computer.loop import ExecResult

            return ExecResult(True, "ok")

    class Provider:
        name = "p"

        async def complete(self, request):
            raise NotImplementedError

        async def stream(self, request):
            yield 'done "ok"\n'

    class App:
        settings = SimpleNamespace(computer=SimpleNamespace(live_actions=False))
        router = Provider()
        permissions = object()

    # Replace the session with an injected fake so no real display or thread runs.
    from leo.integrations.desktop import session as session_module

    class FakeSession:
        def __init__(self, backends, **kw):
            self.backends = backends
            self.dry_run = not kw.get("live", False)

        def start(self):
            return self

        def stop(self):
            pass

        async def frame(self):
            from leo.computer.types import Frame

            return Frame(jpeg=b"", width=100, height=100, t=0.0)

        async def elements(self):
            return None

        async def execute(self, cmd, *, dry_run=False):
            from leo.computer.loop import ExecResult

            return ExecResult(True, "ok")

    monkeypatch.setattr(session_module, "DesktopSession", FakeSession)
    monkeypatch.setattr(computer_cli, "build_gate", None, raising=False)
    # pick_display would import Quartz off macOS; give it a display.
    from leo.computer.types import DisplayGeometry

    monkeypatch.setattr(
        "leo.integrations.desktop.displays.pick_display",
        lambda i: DisplayGeometry(1, 0.0, 0.0, 100.0, 100.0, 1.0),
    )
    from leo.computer.approvals import build_gate as real_build_gate
    from leo.computer.decide.local import LocalDecider

    def fake_build_gate(decider, permissions, **kw):
        return real_build_gate(decider, permissions, platform="macos", live=False)

    monkeypatch.setattr(computer_cli, "build_gate", fake_build_gate, raising=False)
    # The real app permissions are needed for the gate; use a policy env instead.
    from leo.config import Settings
    from leo.events import EventBus
    from leo.security.permissions import PermissionManagerImpl

    app = App()
    app.settings = Settings()
    app.settings.security.allowed_roots = [tmp_path]
    app.permissions = PermissionManagerImpl(app.settings, EventBus())
    import leo.computer.cli as real_cli

    monkeypatch.setattr(real_cli, "LocalDecider", LocalDecider, raising=False)
    result = await real_cli._run(
        app, "t", live=False, decider_spec="local", max_turns=1, read_screen=False
    )
    assert picked == ["capture"]
    assert result.status == "done"
