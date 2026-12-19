"""LEO — a modular autonomous agent platform.

One agent. Every capability. Maximum intelligence. Minimum waste.
"""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("leo-agent-os")
except PackageNotFoundError:
    __version__ = "0.1.2"  # Source checkout without installed package metadata.
