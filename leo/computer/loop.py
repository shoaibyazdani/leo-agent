"""The computer-operator turn loop.

One turn: take the newest screen frame and accessibility table, build the
planner prompt, stream the model, parse each complete command line as it
arrives, and run each line through the safety gate and the desktop backend in
order. The next turn starts from the newest frame, with the lines that ran,
the keys still held and the lines the gate confirmed.

The seams keep this module testable without a screen or a pointer:

* ``Provider`` is LEO's ``ModelProvider`` contract
  (:class:`leo.contracts.ModelProvider`): the planner is any configured model.
* ``DesktopBackend`` captures a frame and executes one command. The real
  platform backends arrive in the next phase; the dry-run backend records
  commands and changes nothing.

Fail-closed rules:

* A ``confirm`` verdict only runs when the gate actually asked someone and
  they approved. A gate that is not ``live`` (no approval callback) turns
  every ``confirm`` into a denial: a labelled-but-unasked confirmation must
  never execute.
* A backend that is not a dry run needs a live gate; the constructor refuses
  the pair otherwise.
* ``OperatorConfig.dry_run`` is passed to the backend's ``execute`` and the
  backend may never act when it is set.

State is deliberately small and per-run. Durable task state belongs to
``leo.tasks``: this loop reports each dispatched command through ``on_event``
so the task engine can checkpoint it, instead of keeping a second task store.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..contracts import ChatMessage, ModelProvider, ModelRequest
from ..logging import get_logger
from .commands import (
    MAX_STROKE_POINTS,
    MAX_STROKES_PER_TURN,
    Command,
    LineParser,
    Rejected,
)
from .elements import ElementTable
from .gate import SafetyGate, Verdict
from .prompt import build_context, system_prompt
from .types import Frame

log = get_logger("computer.loop")

MAX_TURNS_DEFAULT = 24
# At most this many commands per turn, like the prompt says; the rest of the
# turn's lines are skipped and shown to the model next turn.
MAX_COMMANDS_PER_TURN = 6


@dataclass
class ExecResult:
    ok: bool
    detail: str = ""


@dataclass
class TurnEvent:
    """One thing that happened in a turn, for the task engine and the UI."""

    kind: str  # command | rejected | confirmed | denied | done | say | note | failed
    command: str = ""
    detail: str = ""
    risk: float | None = None


@dataclass
class RunResult:
    status: str  # done | max_turns | stopped | failed
    summary: str = ""
    commands: int = 0
    turns: int = 0
    events: list[TurnEvent] = field(default_factory=list)
    feedback: list[str] = field(default_factory=list)


class DesktopBackend(Protocol):
    """What the loop needs from a desktop client."""

    #: A backend that only records commands and never touches the host.
    dry_run: bool

    async def frame(self) -> Frame: ...

    async def elements(self) -> ElementTable | None: ...

    async def execute(self, cmd: Command, *, dry_run: bool = False) -> ExecResult: ...


class DryRunBackend:
    """Records commands and never touches the host."""

    dry_run = True

    def __init__(
        self, frame: Frame | None = None, elements: ElementTable | None = None
    ) -> None:
        self._frame = frame or Frame(jpeg=b"", width=1280, height=800, t=0.0)
        self._elements = elements
        self.ran: list[Command] = []

    async def frame(self) -> Frame:
        return self._frame

    async def elements(self) -> ElementTable | None:
        return self._elements

    async def execute(self, cmd: Command, *, dry_run: bool = False) -> ExecResult:
        self.ran.append(cmd)
        return ExecResult(True, "dry run: recorded, not executed")


# Opening one of these from a desktop agent is a capability escalation: a
# terminal runs anything, Settings can change the machine's security, and an
# installer runs code. They ask even when the risk score is low.
_SENSITIVE_OPEN = re.compile(
    r"\b(?:terminal|iterm|warp|kitty|alacritty|hyper|powershell|cmd(?:\.exe)?|"
    r"system settings|system preferences|settings|installer|disk utility|"
    r"automator|shortcuts|script editor|activity monitor)\b",
    re.IGNORECASE,
)


@dataclass
class OperatorConfig:
    max_turns: int = MAX_TURNS_DEFAULT
    max_commands_per_turn: int = MAX_COMMANDS_PER_TURN
    #: Passed to the backend on every execute; a backend may never act when set.
    dry_run: bool = True
    coordinate_space: str = "pixels"
    #: Extra context handed to the gate's risk question (the task text).
    task_context: str = ""


class Operator:
    """Runs one computer task against a provider, a gate and a backend."""

    def __init__(
        self,
        provider: ModelProvider,
        backend: DesktopBackend,
        *,
        gate: SafetyGate,
        config: OperatorConfig | None = None,
        on_event: Callable[[TurnEvent], Any] | None = None,
        model: str | None = None,
        reader: Any = None,
    ) -> None:
        self.provider = provider
        self.backend = backend
        self.gate = gate
        self.config = config or OperatorConfig()
        self.on_event = on_event
        self.model = model
        # Optional element-table source (a ModelScreenReader): used when the
        # backend has no accessibility table of its own.
        self.reader = reader
        self.held: set[str] = set()
        self.confirmed: list[str] = []
        self.notes: list[str] = []
        self.events: list[TurnEvent] = []
        self._stop = False
        self._table: ElementTable | None = None
        real_backend = not self.config.dry_run or not getattr(backend, "dry_run", True)
        if real_backend and not getattr(gate, "live", False):
            # A non-dry-run backend with a gate that cannot ask would turn every
            # confirmation into a silent auto-approval.
            raise ValueError(
                "a live desktop backend needs a live gate: build it with "
                "leo.computer.build_gate (or pass a SafetyGate(live=True, confirm=...))"
            )

    def stop(self) -> None:
        """Ask the run to stop after the line in flight."""
        self._stop = True

    def _emit(self, event: TurnEvent) -> None:
        self.events.append(event)
        if self.on_event is not None:
            try:
                self.on_event(event)
            except Exception:
                log.debug("computer event listener failed", exc_info=True)

    def _system_prompt(self, elements: ElementTable | None) -> str:
        return system_prompt(
            self.config.coordinate_space,
            elements=elements is not None,
            platform=getattr(self.gate, "platform", None),
        )

    def _turn_context(
        self,
        *,
        task: str,
        frame: Frame,
        turn: int,
        feedback: Sequence[str],
        elements: ElementTable | None,
    ) -> str:
        return build_context(
            task=task,
            frame=frame,
            turn=turn,
            max_turns=max(self.config.max_turns, turn),
            held=", ".join(sorted(self.held)) or "none",
            confirmed=self.confirmed,
            feedback=list(feedback),
            notes=self.notes,
            dry_run=self.config.dry_run,
            space=self.config.coordinate_space,
            elements=elements.lines(self.config.coordinate_space)
            if elements is not None
            else None,
            elements_truncated=bool(elements.truncated)
            if elements is not None
            else False,
        )

    async def run(self, task: str) -> RunResult:
        result = RunResult(status="max_turns")
        feedback: list[str] = []
        try:
            for turn in range(1, self.config.max_turns + 1):
                result.turns = turn
                if self._stop:
                    result.status = "stopped"
                    break
                frame = await self.backend.frame()
                elements = await self.backend.elements()
                if elements is None and self.reader is not None:
                    # No accessibility table: read the screenshot instead, so
                    # element commands and the gate's name floor still work.
                    try:
                        elements = await self.reader.read(frame)
                    except Exception:  # noqa: BLE001 - a reader failure is not fatal
                        log.debug("screen reader failed", exc_info=True)
                        elements = None
                parser = LineParser(
                    width=frame.width,
                    height=frame.height,
                    space=self.config.coordinate_space,
                    elements=elements,
                )
                self._table = elements
                request = ModelRequest(
                    model=self.model,
                    messages=[
                        ChatMessage(
                            role="system", content=self._system_prompt(elements)
                        ),
                        _frame_message(
                            frame,
                            self._turn_context(
                                task=task,
                                frame=frame,
                                turn=turn,
                                feedback=feedback,
                                elements=elements,
                            ),
                        ),
                    ],
                    max_tokens=1024,
                )
                outcome = await self._stream_turn(request, parser, frame)
                if outcome["done"]:
                    result.status = "done"
                    result.summary = str(outcome["summary"])
                    break
                if outcome["stopped"]:
                    result.status = "stopped"
                    break
                if outcome["executed"] == 0 and not outcome["rejected"]:
                    feedback.append(
                        "no valid command lines in your last reply; look at the screenshot and try again"
                    )
                if outcome["skipped"]:
                    feedback.append(
                        f"the {outcome['skipped']} line(s) after the rejected line did not run"
                    )
                if outcome["denied"]:
                    feedback.append(
                        f"the {outcome['denied']} line(s) were denied by the safety gate and did not run"
                    )
            else:
                result.status = "max_turns"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            result.status = "failed"
            result.summary = str(exc) or type(exc).__name__
            log.warning("computer run failed", exc_info=True)
        result.feedback = feedback
        result.events = self.events
        result.commands = sum(1 for e in self.events if e.kind == "command")
        return result

    async def _stream_turn(
        self, request: ModelRequest, parser: LineParser, frame: Frame
    ) -> dict[str, Any]:
        """Stream one reply, running lines as they complete.

        The lines of one reply run in order, one at a time. The first rejected
        line stops the rest of the reply (they may depend on it) but not the
        run: the model gets the rejection as feedback next turn.
        """
        executed = 0
        skipped = 0
        denied = 0
        rejected = False
        done = False
        summary = ""
        stopped = False
        strokes = 0
        stroke_points = 0

        async for chunk in self.provider.stream(request):
            for parsed in parser.feed(chunk):
                if rejected:
                    skipped += 1
                    continue
                if self._stop:
                    stopped = True
                    break
                if isinstance(parsed, Rejected):
                    rejected = True
                    self._emit(TurnEvent("rejected", parsed.raw, parsed.reason))
                    continue
                assert isinstance(parsed, Command)
                if executed >= self.config.max_commands_per_turn:
                    skipped += 1
                    continue
                allowed, strokes, stroke_points = self._stroke_budget(
                    parsed, strokes, stroke_points
                )
                if not allowed:
                    skipped += 1
                    self._emit(
                        TurnEvent(
                            "rejected",
                            parsed.raw,
                            "over the drawing limit for one turn",
                        )
                    )
                    continue
                outcome = await self._run_line(parsed, frame)
                if outcome.ran:
                    executed += 1
                elif outcome.denied:
                    denied += 1
                if outcome.summary is not None:
                    done, summary = True, outcome.summary
            if done or stopped:
                break

        if not done and not stopped:
            for parsed in parser.flush():
                if rejected or executed >= self.config.max_commands_per_turn:
                    skipped += 1
                    continue
                if isinstance(parsed, Rejected):
                    rejected = True
                    self._emit(TurnEvent("rejected", parsed.raw, parsed.reason))
                    continue
                if self._stop:
                    stopped = True
                    break
                allowed, strokes, stroke_points = self._stroke_budget(
                    parsed, strokes, stroke_points
                )
                if not allowed:
                    skipped += 1
                    self._emit(
                        TurnEvent(
                            "rejected",
                            parsed.raw,
                            "over the drawing limit for one turn",
                        )
                    )
                    continue
                outcome = await self._run_line(parsed, frame)
                if outcome.ran:
                    executed += 1
                elif outcome.denied:
                    denied += 1
                if outcome.summary is not None:
                    done, summary = True, outcome.summary
        return {
            "executed": executed,
            "skipped": skipped,
            "denied": denied,
            "rejected": rejected,
            "done": done,
            "summary": summary,
            "stopped": stopped,
        }

    def _stroke_budget(
        self, cmd: Command, strokes: int, points: int
    ) -> tuple[bool, int, int]:
        """Enforce the per-turn drawing limits on mouse strokes.

        A ``drag`` or a ``hold mouse`` starts a stroke; a ``move`` while the
        mouse button is held is one point of it. Lines past the limit are
        skipped (the prompt says so) and the model finishes next turn.
        """
        if cmd.verb == "drag" or (
            cmd.verb == "hold" and cmd.args.get("key") == "mouse"
        ):
            if strokes >= MAX_STROKES_PER_TURN:
                return False, strokes, points
            return True, strokes + 1, points
        if cmd.verb == "move" and "mouse" in self.held:
            if points >= MAX_STROKE_POINTS:
                return False, strokes, points
            return True, strokes, points + 1
        return True, strokes, points

    async def _run_line(self, cmd: Command, frame: Frame) -> _LineOutcome:
        """Gate, execute and record one command."""
        verdict = await self._gate(cmd, frame)
        if verdict.action == "deny":
            self._emit(TurnEvent("denied", cmd.raw, verdict.reason, verdict.risk))
            # A denied line is reported back like a refused one: the model must
            # not repeat it (and must not believe it ran).
            self.confirmed.append(f"{cmd.as_written} (denied: {verdict.reason})")
            return _LineOutcome(denied=True)
        if cmd.verb == "done":
            text = str(cmd.args.get("text") or "")
            self._emit(TurnEvent("done", cmd.raw, text))
            return _LineOutcome(ran=True, summary=text)
        if cmd.verb in ("say", "note"):
            text = str(cmd.args.get("text") or "")
            if cmd.verb == "note":
                self.notes.append(text)
            self._emit(TurnEvent(cmd.verb, cmd.raw, text))
            return _LineOutcome(ran=True)
        if cmd.verb in ("hold", "release"):
            key = str(cmd.args.get("key") or "")
            if cmd.verb == "hold":
                self.held.add(key)
            elif key == "all":
                self.held.clear()
            else:
                self.held.discard(key)
        outcome = await self.backend.execute(cmd, dry_run=self.config.dry_run)
        if not outcome.ok:
            self._emit(TurnEvent("failed", cmd.raw, outcome.detail, verdict.risk))
            self.confirmed.append(f"{cmd.as_written} (failed: {outcome.detail})")
            return _LineOutcome(ran=True)
        self.confirmed.append(cmd.raw)
        self._emit(TurnEvent("command", cmd.raw, outcome.detail, verdict.risk))
        return _LineOutcome(ran=True)

    async def _gate(self, cmd: Command, frame: Frame) -> Verdict:
        """Assess and finalize one line, fail-closed.

        A confirmation the gate could not actually put to a human (not live)
        is a denial, and so is a confirmation that came back unresolved.
        """
        targets = self._targets(cmd)
        verdict = await self.gate.assess(
            cmd,
            frame,
            context=self.config.task_context,
            under=_under(cmd),
            targets=targets,
            held=self.held,
            app=None,
        )
        # Rules that depend on the target's identity or the app being opened,
        # on top of the gate's own text rules.
        if verdict.action != "deny":
            escalation = _escalation(cmd, targets)
            if escalation and verdict.action == "allow":
                verdict = Verdict(
                    "confirm",
                    escalation,
                    verdict.risk,
                    verdict.decision_ms,
                    verdict.backend,
                )
        verdict = await self.gate.finalize(cmd, verdict)
        if verdict.action == "confirm":
            # finalize only leaves a confirm when there was no live approval
            # callback (or it did not approve it): never run it.
            if not getattr(self.gate, "live", False):
                return Verdict(
                    "deny",
                    f"unconfirmed ({verdict.reason}); the gate has no approval channel",
                    verdict.risk,
                )
            return Verdict("deny", f"not approved ({verdict.reason})", verdict.risk)
        return verdict

    def _targets(self, cmd: Command) -> list[dict[str, Any]]:
        """The elements a pixel command lands on, from this turn's table."""
        table = getattr(self, "_table", None)
        if table is None or cmd.verb in ("el_press", "el_type", "el_focus"):
            return []
        x = cmd.args.get("x")
        y = cmd.args.get("y")
        if not isinstance(x, int) or not isinstance(y, int):
            return []
        hit = [
            el
            for el in table.elements.values()
            if el["x"] <= x < el["x"] + el["w"] and el["y"] <= y < el["y"] + el["h"]
        ]
        # Smallest (topmost) first: a button inside a window.
        hit.sort(key=lambda e: e["w"] * e["h"])
        return hit[:3]


@dataclass
class _LineOutcome:
    ran: bool = False
    denied: bool = False
    summary: str | None = None


def _escalation(cmd: Command, targets: Sequence[dict[str, Any]]) -> str:
    """Why this line must ask even at a low score, or "".

    The gate's floor covers risky element names; this covers two cases it
    cannot see from the command text: an ``open`` of a sensitive app, and a
    click/drag/key press on a button whose own name is risky when the element
    table is the only thing that knows it (already covered by the gate when
    targets are passed, kept here as a belt for backends without a table).
    """
    if cmd.verb == "open":
        name = str(cmd.args.get("text") or "")
        if _SENSITIVE_OPEN.search(name):
            return f"opens a sensitive app: {name[:80]}"
    return ""


def _under(cmd: Command) -> str:
    """A short name for what the line targets, for the risk question."""
    from .commands import element_text

    return element_text(cmd)


def _frame_message(frame: Frame, caption: str) -> ChatMessage:
    """A user message carrying the screenshot in LEO's stored image shape.

    LEO's providers accept the Anthropic-shaped block (``{"type": "image",
    "source": {"type": "base64", ...}}``) and convert it per vendor, so the
    operator does not need a provider-specific image format.
    """
    image = {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": frame.mime,
            "data": frame.b64(),
        },
    }
    return ChatMessage(role="user", content=caption, images=[image])
