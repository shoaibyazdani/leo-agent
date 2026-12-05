"""Declarative plugin manifests: contribution without code execution.

A plugin is a ``plugin.yaml`` file that *references* capabilities LEO already
has — tool names from the live registry, channel adapter names, MCP server
entries — and carries a risk tier and optional integrity digest. Nothing in a
manifest is executed, imported or downloaded. That is the whole security
argument: a third party can contribute configuration, and the worst a hostile
manifest can do is name a tool that does not exist (rejected) or grant
something the operator could grant by hand anyway (visible, audited).

Code-executing plugins stay out of scope until an execution-backend seam
exists (see LEO_KNOWN_ISSUES.md on OS-level sandboxing). This module states
that boundary in its errors rather than implying more.

A manifest looks like::

    name: deploy-helpers
    version: 1.2.0
    description: Expose the deploy runbooks as first-class tools.
    risk: medium
    tools: [run_tools, task_tools]        # registrar modules or tool names
    channels: [slack, discord]            # adapter names
    mcp_servers: [github]                 # requires MCP support (future)
    digest: sha256:...                    # optional, over the manifest bytes

Validation is strict: unknown fields, bad semver, an empty name, a name with
path separators, or a reference to nothing real is a load error naming the
field. A plugin that fails validation never half-loads.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

MANIFEST_FILENAME = "plugin.yaml"
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?$")
RISK_TIERS = frozenset({"low", "medium", "high"})
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")

_KNOWN_FIELDS = frozenset(
    {"name", "version", "description", "risk", "tools", "channels",
     "mcp_servers", "digest", "author", "homepage"}
)


class PluginManifestError(ValueError):
    """A manifest is invalid; the message names the field and the reason."""


@dataclass(frozen=True)
class PluginRecord:
    """A validated manifest, plus where it came from and what it grants."""

    name: str
    version: str
    description: str
    risk: str
    tools: tuple[str, ...]
    channels: tuple[str, ...]
    mcp_servers: tuple[str, ...]
    author: str
    homepage: str
    digest: str
    path: Path
    # Filled in by the loader after validation against the live registry:
    # a reference that names nothing real is a load error, so everything in
    # these tuples was real at load time.
    resolved_tools: tuple[str, ...] = field(default_factory=tuple)

    def summary(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "risk": self.risk,
            "tools": list(self.resolved_tools or self.tools),
            "channels": list(self.channels),
            "mcp_servers": list(self.mcp_servers),
            "path": str(self.path),
        }


def _require_str(raw: dict[str, Any], key: str, source: Path) -> str:
    value = raw.get(key)
    if value is None:
        return ""
    if not isinstance(value, str) or not value.strip():
        raise PluginManifestError(f"{source}: field {key!r} must be non-empty text")
    return value.strip()


def _require_list(raw: dict[str, Any], key: str, source: Path) -> tuple[str, ...]:
    value = raw.get(key)
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise PluginManifestError(f"{source}: field {key!r} must be a list of strings")
    stripped = [item.strip() for item in value if item.strip()]
    if len(stripped) != len(set(stripped)):
        raise PluginManifestError(f"{source}: field {key!r} has duplicate entries")
    return tuple(dict.fromkeys(stripped))


# A manifest is a few dozen lines. These caps are not polish: PyYAML expands
# anchors/aliases into a full object graph in memory, so a 40-byte manifest
# can demand gigabytes before ``safe_load`` returns. The size cap bounds the
# input; the alias cap bounds graph reuse, which is the expansion primitive.
MAX_MANIFEST_BYTES = 256 * 1024
MAX_ANCHORS_AND_ALIASES = 100


def parse_manifest(data: bytes, source: Path) -> PluginRecord:
    """Parse and validate one manifest's bytes; raise on the first bad field."""
    if len(data) > MAX_MANIFEST_BYTES:
        raise PluginManifestError(
            f"{source}: manifest is {len(data)} bytes; the limit is "
            f"{MAX_MANIFEST_BYTES} — a plugin manifest is not a data file"
        )
    anchors = data.count(b"&")
    aliases = data.count(b"*")
    if anchors + aliases > MAX_ANCHORS_AND_ALIASES:
        raise PluginManifestError(
            f"{source}: too many YAML anchors/aliases ({anchors + aliases}; "
            f"limit {MAX_ANCHORS_AND_ALIASES}) — alias expansion is the one "
            "way a small file can blow up the parser, so it is bounded"
        )
    try:
        raw = yaml.safe_load(data.decode("utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise PluginManifestError(f"{source}: not valid YAML: {type(exc).__name__}") from exc
    if not isinstance(raw, dict):
        raise PluginManifestError(f"{source}: manifest must be a mapping")

    unknown = sorted(set(raw) - _KNOWN_FIELDS)
    if unknown:
        raise PluginManifestError(
            f"{source}: unknown field(s) {', '.join(unknown)}; allowed: "
            + ", ".join(sorted(_KNOWN_FIELDS))
        )

    name = _require_str(raw, "name", source)
    if not NAME_RE.match(name):
        raise PluginManifestError(
            f"{source}: field 'name' must match {NAME_RE.pattern!r} (got {name!r})"
        )
    version = _require_str(raw, "version", source)
    if not VERSION_RE.match(version):
        raise PluginManifestError(
            f"{source}: field 'version' must be semver (major.minor.patch), got {version!r}"
        )
    risk = str(raw.get("risk") or "medium").strip().lower()
    if risk not in RISK_TIERS:
        raise PluginManifestError(
            f"{source}: field 'risk' must be one of {sorted(RISK_TIERS)}, got {risk!r}"
        )
    digest = _require_str(raw, "digest", source)
    if digest and not DIGEST_RE.match(digest):
        raise PluginManifestError(
            f"{source}: field 'digest' must be 'sha256:<64 hex chars>'"
        )
    tools = _require_list(raw, "tools", source)
    channels = _require_list(raw, "channels", source)
    mcp_servers = _require_list(raw, "mcp_servers", source)
    if not (tools or channels or mcp_servers):
        raise PluginManifestError(
            f"{source}: a plugin must contribute something; set at least one of "
            "'tools', 'channels' or 'mcp_servers'"
        )
    return PluginRecord(
        name=name,
        version=version,
        description=_require_str(raw, "description", source),
        risk=risk,
        tools=tools,
        channels=channels,
        mcp_servers=mcp_servers,
        author=_require_str(raw, "author", source),
        homepage=_require_str(raw, "homepage", source),
        digest=digest,
        path=source,
    )


def _digest_payload(data: bytes) -> bytes:
    """The bytes a manifest digest covers: everything except the digest line.

    A digest over a file that contains the digest is self-referential and
    therefore uncomputable, so the line carrying it is excluded. Only the
    top-level ``digest:`` line is excluded — the line must start at column 0
    — because an indented ``digest:`` inside a block scalar (say, inside a
    multi-line description) is manifest *content* and must affect the hash.
    Removing one known line is deterministic, which is all an integrity check
    needs.
    """
    return b"\n".join(
        line for line in data.split(b"\n")
        if not line.lower().startswith(b"digest:")
    )


def load_manifest_file(path: Path) -> PluginRecord:
    """Load one ``plugin.yaml``, verifying its self-declared digest if present.

    The digest is sha256 over the manifest bytes with the ``digest:`` line
    removed (see :func:`_digest_payload`). It is an integrity check against
    accidental edits, not a signature chain: it proves the file on disk is the
    file someone hashed, nothing more. Claiming cryptographic authorship here
    would be dishonest.

    The size cap is enforced here, before the whole file is read: a multi-
    gigabyte ``plugin.yaml`` would otherwise occupy that memory inside
    ``path.read_bytes()`` before ``parse_manifest``'s check ever ran. Reading
    at most ``MAX_MANIFEST_BYTES + 1`` bytes bounds the memory AND closes the
    stat/read race (a file swapped between stat and read still cannot be
    parsed past the cap).
    """
    with path.open("rb") as handle:
        data = handle.read(MAX_MANIFEST_BYTES + 1)
    if len(data) > MAX_MANIFEST_BYTES:
        raise PluginManifestError(
            f"{path}: manifest is larger than {MAX_MANIFEST_BYTES} bytes — "
            "a plugin manifest is not a data file"
        )
    record = parse_manifest(data, path)
    if record.digest:
        actual = "sha256:" + hashlib.sha256(_digest_payload(data)).hexdigest()
        if actual != record.digest:
            raise PluginManifestError(
                f"{path}: digest mismatch (manifest says {record.digest[:17]}..., "
                f"file hashes to {actual[:17]}...); the file changed after signing"
            )
    return record


def discover_manifest_dirs(paths: list[Path]) -> list[Path]:
    """Directories that may contain plugins, existing ones only, deduplicated."""
    seen: list[Path] = []
    for base in paths:
        resolved = Path(base).expanduser()
        if resolved.is_dir() and resolved not in seen:
            seen.append(resolved)
    return seen


def load_plugins(paths: list[Path]) -> tuple[list[PluginRecord], list[str]]:
    """Load every manifest under ``paths``; return (records, problems).

    One broken manifest is a problem line, not a crash: a single bad plugin
    must not take down the rest of the roster. The same plugin name twice is
    a problem too — the first wins, and the operator is told.
    """
    records: list[PluginRecord] = []
    problems: list[str] = []
    seen_names: dict[str, Path] = {}
    for directory in discover_manifest_dirs(paths):
        for manifest_path in sorted(directory.rglob(MANIFEST_FILENAME)):
            try:
                record = load_manifest_file(manifest_path)
            except PluginManifestError as exc:
                problems.append(str(exc))
                continue
            except OSError as exc:
                problems.append(f"{manifest_path}: unreadable ({type(exc).__name__})")
                continue
            if record.name in seen_names:
                problems.append(
                    f"{manifest_path}: plugin {record.name!r} is already loaded from "
                    f"{seen_names[record.name]}; the first one wins"
                )
                continue
            seen_names[record.name] = manifest_path
            records.append(record)
    return records, problems


__all__ = [
    "MANIFEST_FILENAME",
    "PluginManifestError",
    "PluginRecord",
    "discover_manifest_dirs",
    "load_manifest_file",
    "load_plugins",
    "parse_manifest",
]
