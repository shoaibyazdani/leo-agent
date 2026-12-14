"""Measure actual executor dispatches, excluding duplicate cache hits."""
from __future__ import annotations

from dataclasses import dataclass, field
from time import perf_counter

from ..logging import get_logger

_LOG = get_logger("leo.tool_phases")


@dataclass
class ToolPhases:
    """One conversation turn. Keep inter-round model latency in the wall span."""

    batches: list[int] = field(default_factory=list)
    first: float | None = None
    last_start: float = 0
    last_end: float = 0
    _count: int = 0
    _phase_start: float = 0

    async def execute(self, executor, call):
        start = perf_counter()
        if self.first is None:
            self.first = start
        if not self._count:
            self._phase_start = start
        self.last_start = start
        self._count += 1
        try:
            return await executor.execute(call)
        finally:
            self.last_end = perf_counter()

    def finish(self, conversation_id: str) -> None:
        if not self._count:
            return
        self.batches.append(self._count)
        _LOG.info("tool phase completed", extra={
            "conversation_id": conversation_id,
            "tool_phase": len(self.batches),
            "batch_size": self._count,
            "phase_wall_ms": round((self.last_end - self._phase_start) * 1000, 3),
            "tool_wall_ms": self.wall_ms,
        })
        self._count = 0

    @property
    def wall_ms(self) -> float:
        return round((self.last_end - self.first) * 1000, 3) if self.first is not None else 0

    def summary(self) -> dict:
        if not self.batches or self.first is None:
            return {}
        return {"tool_timing": {
            "batch_sizes": list(self.batches),
            "wall_ms": self.wall_ms,
            "start_spread_ms": round((self.last_start - self.first) * 1000, 3),
        }}

    def update_instructions(self, messages, system: str) -> None:
        """Refresh model-facing timing without adding turns or altering tool results."""
        if not self.batches:
            return
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if message.role == "system" and message.content.startswith(system):
                note = (
                    f"\nTool timing so far: {self.wall_ms} ms wall-clock from first start to "
                    f"last finish, including gaps across {len(self.batches)} batches. "
                    "Use this for total tool time. Never sum call durations."
                )
                if self.batches[-1] == 1:
                    note += " Last batch had one call. Group any remaining independent reads now."
                messages[index] = message.model_copy(update={"content": system + note})
                return
