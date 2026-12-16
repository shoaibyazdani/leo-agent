"""Generate the third-party notices shipped inside the frozen backend.

The frozen payload bundles CPython, the project's runtime dependencies and
(where the platform wheel exists) the Codex CLI. Their licences must travel
with the binary, so the PyInstaller spec calls :func:`write_notices` at build
time and collects the result as payload data.

The inventory comes from the build environment's installed distributions -
the same set PyInstaller can bundle - minus the build-only tooling. Nothing is
fetched from the network: a release build is reproducible from the lockfile.
"""

from __future__ import annotations

from importlib import metadata
from pathlib import Path

# Build tooling that is installed to produce the bundle but never shipped in it.
_BUILD_ONLY = {
    "pyinstaller",
    "pyinstaller-hooks-contrib",
    "altgraph",
    "macholib",
    "setuptools",
    "wheel",
    "pip",
}

_HEADER = """\
LEO desktop backend - third-party notices
==========================================

This file is generated at build time from the Python distributions in the
build environment (see packaging/backend/leo_backend_notices.py). LEO itself
is MIT licensed; its LICENSE, NOTICE and THIRD_PARTY_NOTICES.md are shipped
next to this file. Full licence texts are distributed inside the respective
packages' metadata.

"""


def _license(dist: metadata.Distribution) -> str:
    value = (dist.metadata.get("License-Expression") or dist.metadata.get("License") or "").strip()
    if value and len(value) <= 100 and "\n" not in value:
        return value
    classifiers = dist.metadata.get_all("Classifier") or []
    families = sorted(
        {
            classifier.rsplit("::", 1)[-1].strip()
            for classifier in classifiers
            if "license" in classifier.lower() and not classifier.endswith("License :: OSI Approved")
        }
    )
    return ", ".join(families) or "see package metadata"


def _url(dist: metadata.Distribution) -> str:
    url = (dist.metadata.get("Home-page") or "").strip()
    if url:
        return url
    for entry in dist.metadata.get_all("Project-URL") or []:
        if "," in entry:
            return entry.split(",", 1)[1].strip()
    return ""


def write_notices(destination: Path) -> Path:
    """Write the notices file and return its path."""
    components: dict[tuple[str, str], tuple[str, str]] = {}
    for dist in metadata.distributions():
        name = (dist.metadata.get("Name") or "").strip()
        if not name or name.lower() in _BUILD_ONLY:
            continue
        components[(name, dist.version or "unknown")] = (_license(dist), _url(dist))

    lines = [_HEADER]
    for (name, version), (license_name, url) in sorted(
        components.items(), key=lambda item: (item[0][0].lower(), item[0][1])
    ):
        suffix = f" - {url}" if url else ""
        lines.append(f"{name} {version} - {license_name}{suffix}\n")

    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text("".join(lines), encoding="utf-8")
    return destination
