"""Process resource guard: detect runaway CPU or thread growth early.

Read-only by design. It samples LEO's own process, logs a warning and emits a
``selfheal.resource_pressure`` event with the busiest thread stacks; it never
cancels a task, drops a connection or restarts anything. Diagnosis stays with
a human (or the self-healing engine), but a sustained burn is no longer silent.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..logging import get_logger

_LOG = get_logger("selfheal.watchdog")

_MAX_STACK_FRAMES = 5
_MAX_THREADS_REPORTED = 12

Emit = Callable[..., Awaitable[Any]]


@dataclass(frozen=True)
class ResourceSample:
    """One delta measurement of the process."""

    at: float
    cpu_percent: float
    threads: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "at": round(self.at, 3),
            "cpu_percent": round(self.cpu_percent, 1),
            "threads": self.threads,
        }


@dataclass(frozen=True)
class ResourceAlert:
    """A sustained threshold breach, with evidence for the next investigation."""

    kind: str
    sample: ResourceSample
    stacks: dict[str, list[str]] = field(default_factory=dict)

    def message(self) -> str:
        if self.kind == "threads":
            return (
                f"LEO process holds {self.sample.threads} threads "
                f"(CPU {self.sample.cpu_percent:.0f}% since the last sample)"
            )
        return f"LEO process is burning {self.sample.cpu_percent:.0f}% CPU across {self.sample.threads} threads"

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            **self.sample.as_dict(),
            "stacks": self.stacks,
            "message": self.message(),
        }


def thread_stacks(limit: int = _MAX_THREADS_REPORTED) -> dict[str, list[str]]:
    """Bounded snapshot of live thread stacks (name -> innermost frames)."""
    names = {thread.ident: thread.name for thread in threading.enumerate()}
    stacks: dict[str, list[str]] = {}
    for ident, frame in list(sys._current_frames().items())[:limit]:
        frames = traceback.extract_stack(frame, limit=_MAX_STACK_FRAMES)
        label = f"{names.get(ident, '?')} ({ident})"
        stacks[label] = [
            f"{item.name} ({Path(item.filename).name}:{item.lineno})" for item in frames
        ]
    return stacks


class ResourceWatchdog:
    """Periodically sample process CPU/threads and alert on sustained pressure."""

    def __init__(
        self,
        config: Any,
        *,
        emit: Emit | None = None,
        clock: Callable[[], float] = time.monotonic,
        cpu_time: Callable[[], float] = time.process_time,
        thread_count: Callable[[], int] = threading.active_count,
    ) -> None:
        self.config = config
        self.emit = emit
        self.clock = clock
        self.cpu_time = cpu_time
        self.thread_count = thread_count
        self._last_at = clock()
        self._last_cpu = cpu_time()
        self._strikes = 0
        self._last_alert_at = float("-inf")

    def sample(self) -> ResourceSample:
        """CPU percentage since the previous sample, plus the live thread count."""
        now = self.clock()
        cpu = self.cpu_time()
        elapsed = max(now - self._last_at, 1e-9)
        percent = max(0.0, 100.0 * (cpu - self._last_cpu) / elapsed)
        self._last_at, self._last_cpu = now, cpu
        return ResourceSample(at=now, cpu_percent=percent, threads=int(self.thread_count()))

    def evaluate(self, sample: ResourceSample) -> ResourceAlert | None:
        """Apply consecutive-sample and cooldown policy to one sample."""
        config = self.config
        cpu_over = sample.cpu_percent >= float(getattr(config, "cpu_percent", 85.0))
        threads_over = sample.threads >= int(getattr(config, "threads", 200))
        if not (cpu_over or threads_over):
            self._strikes = 0
            return None
        self._strikes += 1
        if self._strikes < int(getattr(config, "consecutive_samples", 3)):
            return None
        if sample.at - self._last_alert_at < float(getattr(config, "cooldown_seconds", 1800.0)):
            return None
        self._strikes = 0
        self._last_alert_at = sample.at
        return ResourceAlert(
            kind="threads" if threads_over and not cpu_over else "cpu",
            sample=sample,
            stacks=thread_stacks(),
        )

    async def run(self) -> None:
        """Sample forever on the configured cadence; never die on one bad sample."""
        interval = max(1.0, float(getattr(self.config, "interval_seconds", 60.0)))
        while True:
            try:
                self.latest = self.sample()
                alert = self.evaluate(self.latest)
                if alert is not None:
                    _LOG.warning(
                        "resource pressure detected",
                        extra={"kind": alert.kind, **alert.sample.as_dict()},
                    )
                    if self.emit is not None:
                        await self.emit("selfheal.resource_pressure", **alert.as_dict())
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - a monitor must keep monitoring
                _LOG.warning("resource guard sample failed", extra={"error": str(exc)[:200]})
            await asyncio.sleep(interval)
