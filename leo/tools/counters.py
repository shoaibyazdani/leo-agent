"""Durable per-tool call counters.

``tool_calls`` is the per-call audit trail; it is not a counter, and the
executor had no running total of its own at all. This module keeps one
upserted row per ``(tool, scope)`` in ``tool_counters`` plus an in-memory
cache, so a restart can report the same totals it had before:

* :meth:`ToolCounterStore.record` bumps the process-local tally immediately,
  then applies one atomic SQL upsert (``calls = calls + 1`` ...). SQLite is in
  WAL mode and serializes writers, so concurrent workers cannot lose an
  increment, and the statement is a single short transaction on aiosqlite's
  own thread rather than a read-modify-write in Python.
* :meth:`ToolCounterStore.hydrate` loads the durable rows once at startup.
* :meth:`ToolCounterStore.snapshot` reads only the cache;
  :func:`durable_summary` re-reads SQLite when a caller wants fresh truth.

A counter write is telemetry: a failure is logged and dropped, never allowed
to fail the tool call it describes. ``scope`` is the calling actor, the same
identity tool quotas are bucketed by, or ``"anonymous"`` when absent.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Any

from .. import db
from ..contracts import utcnow
from ..logging import get_logger

_LOG = get_logger("tools.counters")

# Scope used when the caller has no actor identity.
ANONYMOUS_SCOPE = "anonymous"

_COUNTER_KEYS = ("calls", "successes", "failures")


def _empty() -> dict[str, int]:
    return {key: 0 for key in _COUNTER_KEYS}


def _normalize_scope(scope: str | None) -> str:
    value = str(scope or "").strip()
    return value or ANONYMOUS_SCOPE


def _summarize(
    rows: Iterable[tuple[str, str, int, int, int]],
) -> dict[str, Any]:
    """Aggregate ``(tool, scope, calls, successes, failures)`` rows.

    Totals sum every row; ``by_tool`` and ``by_scope`` keep the granularity
    the table stores, sorted so the payload is deterministic.
    """
    totals = _empty()
    by_tool: dict[str, dict[str, int]] = {}
    by_scope: dict[str, dict[str, int]] = {}
    for tool, scope, calls, successes, failures in rows:
        values = (int(calls), int(successes), int(failures))
        for target, key in ((by_tool, str(tool)), (by_scope, str(scope))):
            bucket = target.setdefault(key, _empty())
            for name, value in zip(_COUNTER_KEYS, values):
                bucket[name] += value
        for name, value in zip(_COUNTER_KEYS, values):
            totals[name] += value
    return {
        "totals": totals,
        "by_tool": dict(sorted(by_tool.items())),
        "by_scope": dict(sorted(by_scope.items())),
    }


async def durable_summary() -> dict[str, Any]:
    """Read the persisted counters straight from SQLite (fresh truth)."""
    rows = await db.fetchall(
        "SELECT tool, scope, calls, successes, failures FROM tool_counters"
    )
    return _summarize(
        (row["tool"], row["scope"], row["calls"], row["successes"], row["failures"])
        for row in rows
    )


class ToolCounterStore:
    """Durable tool-call counters with a process-local cache.

    One instance can be shared by several executors in the same process (the
    main and operator executors do), so the process tally is complete; every
    process still writes through the same SQLite upsert.
    """

    def __init__(self) -> None:
        # Cache of what this process has read or written durably. It is only
        # complete for rows after hydrate(); ``hydrated`` says so explicitly.
        self._durable: dict[tuple[str, str], dict[str, int]] = {}
        # This process's own increments since boot (never restored).
        self._process: dict[tuple[str, str], dict[str, int]] = {}
        self._hydrated = False

    @property
    def hydrated(self) -> bool:
        return self._hydrated

    async def hydrate(self) -> None:
        """Load persisted counters into the cache, replacing stale entries.

        Called once at startup before tools run. Rows this process already
        wrote before hydration are in SQLite too, so replacing is safe.
        """
        summary_rows = await db.fetchall(
            "SELECT tool, scope, calls, successes, failures FROM tool_counters"
        )
        self._durable = {
            (str(row["tool"]), str(row["scope"])): {
                "calls": int(row["calls"]),
                "successes": int(row["successes"]),
                "failures": int(row["failures"]),
            }
            for row in summary_rows
        }
        self._hydrated = True

    async def record(
        self, tool: str, *, success: bool, scope: str | None = None
    ) -> None:
        """Count one recorded call durably, then in the cache.

        The process tally moves first, so it is truthful even when the write
        fails. ``failures`` means the recorded call had ``success`` false,
        the same definition as the ``tool_calls.success`` column.
        """
        key = (str(tool or "unknown"), _normalize_scope(scope))
        local = self._process.setdefault(key, _empty())
        local["calls"] += 1
        local["successes" if success else "failures"] += 1
        try:
            await db.execute(
                "INSERT INTO tool_counters(tool,scope,calls,successes,failures,updated_at) "
                "VALUES(?,?,1,?,?,?) ON CONFLICT(tool,scope) DO UPDATE SET "
                "calls=calls+1, successes=successes+excluded.successes, "
                "failures=failures+excluded.failures, updated_at=excluded.updated_at",
                (
                    key[0],
                    key[1],
                    int(success),
                    int(not success),
                    utcnow(),
                ),
            )
        except Exception as exc:  # noqa: BLE001 - telemetry never fails a call
            _LOG.warning(
                "tool counter write failed",
                extra={"tool": key[0], "error": str(exc)[:200]},
            )
            return
        cached = self._durable.setdefault(key, _empty())
        cached["calls"] += 1
        cached["successes" if success else "failures"] += 1

    def process_summary(self) -> dict[str, Any]:
        """This process's own counts since boot (cache-only, no I/O)."""
        return _summarize(self._rows(self._process))

    def snapshot(self) -> dict[str, Any]:
        """Cached durable totals plus this process's share, clearly labeled.

        ``durable`` is what the cache knows of the persisted table (complete
        after hydrate, ``hydrated`` says which); ``process`` is never
        persisted and resets on restart. Neither performs a query.
        """
        durable = _summarize(self._rows(self._durable))
        durable["hydrated"] = self._hydrated
        return {"durable": durable, "process": self.process_summary()}

    @staticmethod
    def _rows(
        source: dict[tuple[str, str], dict[str, int]],
    ) -> Iterator[tuple[str, str, int, int, int]]:
        for (tool, scope), values in source.items():
            yield (
                tool,
                scope,
                values["calls"],
                values["successes"],
                values["failures"],
            )


__all__ = ["ANONYMOUS_SCOPE", "ToolCounterStore", "durable_summary"]
