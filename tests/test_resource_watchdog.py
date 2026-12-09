"""Resource guard: CPU/thread sampling, strike policy, cooldown and emission."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from leo.selfheal.watchdog import (
    ResourceAlert,
    ResourceSample,
    ResourceWatchdog,
    thread_stacks,
)


class _Clock:
    """Deterministic wall clock and process CPU counter."""

    def __init__(self) -> None:
        self.now = 0.0
        self.cpu = 0.0

    def tick(self, seconds: float, cpu: float) -> None:
        self.now += seconds
        self.cpu += cpu


def _config(**overrides):
    values = {
        "interval_seconds": 60.0,
        "cpu_percent": 85.0,
        "consecutive_samples": 3,
        "threads": 200,
        "cooldown_seconds": 1800.0,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _watchdog(clock: _Clock, threads: int = 4, **config):
    return ResourceWatchdog(
        _config(**config),
        clock=lambda: clock.now,
        cpu_time=lambda: clock.cpu,
        thread_count=lambda: threads,
    )


def test_sample_reports_cpu_share_of_one_core():
    clock = _Clock()
    guard = _watchdog(clock)
    clock.tick(10.0, 5.0)
    sample = guard.sample()
    assert sample.cpu_percent == 50.0
    assert sample.threads == 4


def test_cpu_alert_needs_consecutive_samples():
    clock = _Clock()
    guard = _watchdog(clock)
    clock.tick(10.0, 9.0)  # 90%
    assert guard.evaluate(guard.sample()) is None
    clock.tick(10.0, 9.0)
    assert guard.evaluate(guard.sample()) is None
    clock.tick(10.0, 9.0)
    alert = guard.evaluate(guard.sample())
    assert isinstance(alert, ResourceAlert)
    assert alert.kind == "cpu"


def test_a_calm_sample_resets_the_streak():
    clock = _Clock()
    guard = _watchdog(clock)
    for _ in range(2):
        clock.tick(10.0, 9.0)
        guard.evaluate(guard.sample())
    clock.tick(10.0, 1.0)  # 10%
    assert guard.evaluate(guard.sample()) is None
    for _ in range(2):
        clock.tick(10.0, 9.0)
        assert guard.evaluate(guard.sample()) is None


def test_alert_cooldown_suppresses_a_second_alert():
    clock = _Clock()
    guard = _watchdog(clock)
    for _ in range(3):
        clock.tick(10.0, 9.0)
        first = guard.evaluate(guard.sample())
    assert first is not None
    for _ in range(3):
        clock.tick(10.0, 9.0)
        assert guard.evaluate(guard.sample()) is None
    for _ in range(3):
        clock.tick(700.0, 630.0)  # still 90%, cooldown elapsed
        second = guard.evaluate(guard.sample())
    assert second is not None


def test_thread_growth_alert_is_labelled():
    clock = _Clock()
    guard = _watchdog(clock, threads=250)
    alert = None
    for _ in range(3):
        clock.tick(10.0, 0.1)
        alert = guard.evaluate(guard.sample())
    assert alert is not None
    assert alert.kind == "threads"
    assert alert.sample.threads == 250


def test_thread_stacks_are_named_and_bounded():
    stacks = thread_stacks(limit=3)
    assert stacks
    assert len(stacks) <= 3
    assert all(lines for lines in stacks.values())


async def test_run_emits_pressure_and_keeps_going():
    clock = _Clock()
    guard = _watchdog(clock, interval_seconds=0.01, consecutive_samples=1)
    emitted: list[dict] = []
    seen = asyncio.Event()

    async def emit(topic, **payload):
        emitted.append({"topic": topic, **payload})
        seen.set()

    guard.emit = emit
    task = asyncio.create_task(guard.run())
    try:
        clock.tick(1.0, 0.95)  # 95% CPU on the next sample
        await asyncio.wait_for(seen.wait(), timeout=5)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    assert emitted[0]["topic"] == "selfheal.resource_pressure"
    assert emitted[0]["kind"] == "cpu"
    assert emitted[0]["stacks"]
