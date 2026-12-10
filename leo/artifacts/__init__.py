"""Artifact Library: first-class records for the outputs the agent produces.

The bytes stay on disk and the ``artifacts`` row indexes them; :class:`ArtifactService`
owns path confinement, retention and approval-bound sharing.
"""

from .service import (
    SHARE_ACTION,
    ArtifactError,
    ArtifactNotFound,
    ArtifactPathError,
    ArtifactService,
    ArtifactShareError,
    ArtifactTooLarge,
)
from .store import ArtifactStore

__all__ = [
    "ArtifactError",
    "ArtifactNotFound",
    "ArtifactPathError",
    "ArtifactService",
    "ArtifactShareError",
    "ArtifactStore",
    "ArtifactTooLarge",
    "SHARE_ACTION",
]
