"""LEO memory engine: durable storage, retrieval, consolidation, evaluation.

All components communicate through :mod:`leo.contracts` types and the shared
``leo.db`` persistence layer; no module outside this package is modified.
"""

from __future__ import annotations

from .consolidation import (
    ConsolidationResult,
    Consolidator,
    content_similarity,
    normalize_content,
    purge_expired,
)
from .evaluation import (
    EvaluationReport,
    LabelledQuery,
    MemoryEvaluation,
    RetrievalMetrics,
)
from .instructions import (
    INSTRUCTION_CHANGED,
    InstructionStore,
    StandingInstruction,
)
from .intent import MemoryIntent, classify_memory_intent
from .provenance import (
    CorrectionReference,
    MemoryProvenance,
    ProvenanceResolver,
    resolve_provenance,
)
from .recall import format_recall, provenance_line
from .recall_state import RecallState
from .secrets import (
    assert_memory_safe,
    contains_secret,
    find_secret,
    redact_secrets,
)
from .search import (
    MemorySearch,
    cosine_similarity,
    hash_embedding,
    tokenize,
)
from .store import (
    MEMORY_CHANGED,
    NON_FACT_KINDS,
    MemoryStore,
    is_expired,
    parse_timestamp,
)

__all__ = [
    "INSTRUCTION_CHANGED",
    "MEMORY_CHANGED",
    "NON_FACT_KINDS",
    "ConsolidationResult",
    "Consolidator",
    "CorrectionReference",
    "EvaluationReport",
    "InstructionStore",
    "LabelledQuery",
    "MemoryEvaluation",
    "MemoryIntent",
    "MemoryProvenance",
    "MemorySearch",
    "MemoryStore",
    "ProvenanceResolver",
    "RecallState",
    "RetrievalMetrics",
    "StandingInstruction",
    "assert_memory_safe",
    "classify_memory_intent",
    "contains_secret",
    "content_similarity",
    "cosine_similarity",
    "find_secret",
    "format_recall",
    "hash_embedding",
    "is_expired",
    "normalize_content",
    "parse_timestamp",
    "provenance_line",
    "purge_expired",
    "redact_secrets",
    "resolve_provenance",
    "tokenize",
]
