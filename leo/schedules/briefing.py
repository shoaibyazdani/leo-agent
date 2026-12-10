"""Opt-in briefing/digest template compiled onto an ordinary schedule.

A briefing is not a new schedule kind and owns no table: it is a normal agent
schedule whose prompt is a briefing prompt and whose ``config["briefing"]``
records the structured sources and cadence. It is created through the one
:class:`~leo.schedules.service.ScheduleService` proposal/consent path like any
other job, so a model-proposed briefing still gets a card and an operator
briefing is still audited.

The prompt is editable with the ordinary schedule update path, and the sources
stay inspectable in the schedule config. At run time the execution adapter
appends any source that a later config edit added but the prompt does not yet
mention.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

BRIEFING_CONFIG_KEY = "briefing"
MAX_SOURCES = 20
MAX_SOURCE_CHARS = 500


class BriefingError(ValueError):
    """A stable briefing-template rejection."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _clean_source(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in text):
        raise BriefingError(
            "invalid_briefing_source",
            "briefing sources must be single-line text (URL, path or topic).",
        )
    return text[:MAX_SOURCE_CHARS]


def parse_sources(value: Any) -> list[str]:
    """Normalize one source string, a comma/newline list, or a sequence."""
    if value is None:
        return []
    if isinstance(value, str):
        items: Iterable[Any] = re.split(r"[,\n]", value)
    elif isinstance(value, Sequence):
        items = []
        for item in value:
            if isinstance(item, str):
                items.extend(re.split(r"[,\n]", item))
            else:
                items.append(item)
    else:
        items = [value]
    seen: list[str] = []
    for item in items:
        cleaned = _clean_source(item)
        if cleaned and cleaned not in seen:
            seen.append(cleaned)
    if len(seen) > MAX_SOURCES:
        raise BriefingError(
            "too_many_briefing_sources",
            f"a briefing takes at most {MAX_SOURCES} sources.",
        )
    return seen


def validate_briefing_config(value: Any) -> dict[str, Any]:
    """Validate the operator-only ``briefing`` schedule argument.

    Stored under ``ScheduleSpec.config["briefing"]`` so the sources stay
    inspectable and editable without a second table or a hidden prompt.
    """
    if isinstance(value, str):
        value = {"sources": value}
    if not isinstance(value, Mapping):
        raise BriefingError(
            "invalid_briefing", "briefing must be a mapping with at least sources."
        )
    sources = parse_sources(value.get("sources"))
    if not sources:
        raise BriefingError(
            "briefing_sources_required", "a briefing needs at least one source."
        )
    cadence = str(value.get("cadence") or "daily").strip().lower() or "daily"
    return {"sources": sources, "cadence": cadence}


def briefing_schedule_expression(cadence: str, at: str = "08:00") -> str:
    """Map a friendly cadence onto the existing schedule grammar."""
    text = str(cadence or "daily").strip().lower()
    clock = str(at or "08:00").strip()
    if text in ("daily", "day", "every day", "everyday"):
        return f"every day at {clock}"
    if text in ("weekdays", "weekday"):
        return f"weekdays at {clock}"
    if text in ("weekly", "week"):
        return f"every monday {clock}"
    if text in ("hourly", "hour"):
        return "every hour"
    # Anything else is passed through as a schedule expression; the compiler is
    # the validator, so a typo is rejected before anything is persisted.
    return str(cadence).strip()


def default_briefing_prompt(sources: Sequence[str], cadence: str = "daily") -> str:
    listing = "\n".join(f"- {source}" for source in sources)
    return (
        f"Prepare a concise {cadence} briefing from these sources:\n{listing}\n\n"
        "Read each source with the available read-only tools. Focus on what is new "
        "or changed since the previous brief; do not repeat background that has not "
        "moved. If a source cannot be reached, say so in one line instead of "
        "guessing. Keep the brief under 400 words and finish with at most three "
        "action items."
    )


def default_briefing_name(sources: Sequence[str], cadence: str = "daily") -> str:
    seed = hashlib.sha256("\n".join(sources).encode("utf-8")).hexdigest()[:6]
    first = re.sub(r"[^a-z0-9]+", "-", str(sources[0]).lower()).strip("-")[:24]
    return f"brief-{cadence}-{first or 'digest'}-{seed}"[:64]


@dataclass(frozen=True)
class BriefingRequest:
    """One ``/briefing create`` request, before compilation."""

    sources: Any
    cadence: str = "daily"
    at: str = "08:00"
    deliver: str | None = None
    name: str | None = None
    prompt: str | None = None
    important: bool = False
    timezone: str | None = None


def briefing_create_arguments(request: BriefingRequest) -> dict[str, Any]:
    """The ordinary ``schedule_create`` arguments for one briefing.

    The result is fed to ``ScheduleService.create`` verbatim: consent, tiers,
    delivery resolution and persistence stay owned by that one path.
    """
    sources = parse_sources(request.sources)
    if not sources:
        raise BriefingError(
            "briefing_sources_required", "a briefing needs at least one source."
        )
    cadence = str(request.cadence or "daily").strip().lower() or "daily"
    deliver = str(request.deliver or "").strip()
    if deliver:
        # Validate the token with the same resolver the schedule compiler uses,
        # so a typo fails here with usage text instead of inside create().
        from .delivery import DeliveryResolver

        try:
            DeliveryResolver().resolve(deliver, lane="result", mode="create", strict=True)
        except Exception as exc:  # noqa: BLE001 - any resolver rejection is a bad token
            raise BriefingError(
                "invalid_briefing_delivery",
                f"invalid --deliver {deliver!r}: {exc}. "
                "usage: --deliver local|home|all|<platform>:<chat>[:<thread>]",
            ) from None
    arguments: dict[str, Any] = {
        "name": str(request.name or "").strip()
        or default_briefing_name(sources, cadence),
        "schedule": briefing_schedule_expression(cadence, request.at),
        "prompt": str(request.prompt or "").strip()
        or default_briefing_prompt(sources, cadence),
        "deliver": deliver or "local",
        "briefing": {"sources": sources, "cadence": cadence},
    }
    if request.timezone:
        arguments["timezone"] = str(request.timezone)
    if request.important:
        arguments["important"] = True
    return arguments


def briefing_sources_block(prompt: str, sources: Sequence[str]) -> str:
    """Sources added to the config after the prompt was written.

    Sources already named in the prompt are not repeated; the block exists so a
    config edit takes effect on the next run without rewriting the prompt.
    """
    text = str(prompt or "")
    missing = [str(source) for source in sources if str(source) not in text]
    if not missing:
        return ""
    return "Briefing sources (from the schedule config):\n" + "\n".join(
        f"- {item}" for item in missing
    )


__all__ = [
    "BRIEFING_CONFIG_KEY",
    "MAX_SOURCES",
    "BriefingError",
    "BriefingRequest",
    "briefing_create_arguments",
    "briefing_schedule_expression",
    "briefing_sources_block",
    "default_briefing_name",
    "default_briefing_prompt",
    "parse_sources",
    "validate_briefing_config",
]
