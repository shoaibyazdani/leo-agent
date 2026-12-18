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

from leo.computer import (
    Command,
    DryRunBackend,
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
from leo.contracts import RiskLevel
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


async def test_a_gate_confirmation_is_a_leo_approval(policy_env, monkeypatch):
    monkeypatch.setenv("LEO_NO_NOTIFY", "1")
    requester = LeoApprovalRequester(policy_env.permissions)
    verdict = await run_gate("press #15", risk=0.0)
    assert verdict.action == "confirm"

    decision = await requester.request(cmd("press #15", elements=FORM), verdict)

    assert decision.requires_approval is True
    assert decision.allowed is False
    assert decision.approval_id
    pending = await policy_env.permissions.pending_approvals()
    row = next(r for r in pending if r["id"] == decision.approval_id)
    metadata = json.loads(row["metadata"])
    assert metadata["action_class"] == "computer"
    assert row["risk"] == RiskLevel.HIGH.value
    assert row["action"] == "computer.exec"


async def test_build_gate_uses_the_approval_callback(policy_env, monkeypatch):
    monkeypatch.setenv("LEO_NO_NOTIFY", "1")
    asked: list[str] = []

    async def confirm(command, verdict):
        asked.append(command.raw)
        return True

    gate = build_gate(FakeDecider({"risk": 0.0}), policy_env.permissions)
    gate.confirm = confirm
    verdict = await gate.check(cmd("press #15", elements=FORM))
    assert verdict.action == "allow" and "confirmed by user" in verdict.reason
    assert asked == ["press #15"]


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


def make_operator(script: list[str], **cfg):
    provider = ScriptedProvider(script)
    backend = DryRunBackend()
    gate = SafetyGate(FakeDecider({"risk": 0.0}), platform="macos")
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
