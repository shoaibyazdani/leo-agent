"""Declarative plugins: manifests, loading and resolution against live state."""

from .manifest import (
    MANIFEST_FILENAME,
    PluginManifestError,
    PluginRecord,
    discover_manifest_dirs,
    load_manifest_file,
    load_plugins,
    parse_manifest,
)
from .resolve import load_and_resolve, resolve_plugins

__all__ = [
    "MANIFEST_FILENAME",
    "PluginManifestError",
    "PluginRecord",
    "discover_manifest_dirs",
    "load_and_resolve",
    "load_manifest_file",
    "load_plugins",
    "parse_manifest",
    "resolve_plugins",
]
