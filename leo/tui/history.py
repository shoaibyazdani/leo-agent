"""Durable input history (R9).

One JSON string per line, so a multi-line message survives a restart intact.
The file is private (0600), capped at ``limit`` entries, and deduplicated
against the newest entry — pressing Enter twice on the same text should not
take two Up presses to escape. Every operation degrades to a no-op on I/O
failure: losing history is annoying, never fatal.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Iterable


DEFAULT_LIMIT = 500
MAX_ENTRY_CHARS = 100_000


def default_history_path() -> Path:
    """``$XDG_CONFIG_HOME/leo/history`` (``~/.config/leo/history`` by default)."""
    override = os.getenv("LEO_TUI_HISTORY", "").strip()
    if override:
        return Path(override).expanduser()
    config_home = os.getenv("XDG_CONFIG_HOME", "").strip()
    base = Path(config_home).expanduser() if config_home else Path.home() / ".config"
    return base / "leo" / "history"


def history_path(settings: Any | None = None) -> Path:
    display = getattr(settings, "display", None) if settings is not None else None
    configured = getattr(display, "history_file", None) if display is not None else None
    if configured:
        return Path(str(configured)).expanduser()
    return default_history_path()


class HistoryStore:
    """Load and append input history entries."""

    def __init__(self, path: Path | None = None, *, limit: int = DEFAULT_LIMIT) -> None:
        self.path = Path(path) if path is not None else default_history_path()
        self.limit = max(1, int(limit))
        self.entries: list[str] = []
        self.load()

    def load(self) -> list[str]:
        try:
            raw = self.path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            self.entries = []
            return []
        entries: list[str] = []
        for line in raw.splitlines():
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except (ValueError, TypeError):
                continue
            if isinstance(value, str) and value.strip():
                entries.append(value)
        self.entries = entries[-self.limit :]
        return list(self.entries)

    def append(self, text: str) -> bool:
        """Record one submitted message; ignores blanks and immediate repeats."""
        entry = str(text or "")
        if not entry.strip():
            return False
        entry = entry[:MAX_ENTRY_CHARS]
        if self.entries and self.entries[-1] == entry:
            return False
        self.entries.append(entry)
        if len(self.entries) > self.limit:
            self.entries = self.entries[-self.limit :]
        return self.save()

    def seed(self, entries: Iterable[str]) -> None:
        for entry in entries:
            if str(entry or "").strip():
                self.entries.append(str(entry))

    def save(self) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(
                prefix=".history-", dir=str(self.path.parent), text=True
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    for entry in self.entries:
                        handle.write(json.dumps(entry) + "\n")
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError:
            return False
        return True
