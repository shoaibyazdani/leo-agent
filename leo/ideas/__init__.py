"""Durable Ideas inbox: proactive suggestions with explicit operator decisions.

Generation is a bounded, read-only pass over memory, goals and recent events
that can only insert idea rows. The model may list and add ideas, but only the
operator can accept, dismiss or snooze one.
"""

from .generator import (
    IdeaGenerationError,
    IdeaGenerator,
    MAX_PER_PASS,
    parse_ideas,
)
from .service import IdeaService, StartConversation
from .store import (
    GENERATION_ORIGINS,
    OPEN_STATUSES,
    ORIGINS,
    STATUSES,
    IdeaRecord,
    IdeaStore,
    normalize_title,
)

__all__ = [
    "GENERATION_ORIGINS",
    "IdeaGenerationError",
    "IdeaGenerator",
    "IdeaRecord",
    "IdeaService",
    "IdeaStore",
    "MAX_PER_PASS",
    "OPEN_STATUSES",
    "ORIGINS",
    "STATUSES",
    "StartConversation",
    "normalize_title",
    "parse_ideas",
]
