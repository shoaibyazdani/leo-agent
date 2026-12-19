"""Launcher for the Tier-2 Ink frontend behind ``leo --tui``.

The Python side owns no screen here: it locates the built Node bundle, forwards
launch options as environment variables, and waits for the child. The frontend
connects to LEO's local API (``/tui/connect``, ``/tui/stream``, ``/tui/rpc``)
and can be pointed at another instance with ``--url`` or ``LEO_API_URL``.

If Node or the bundle is missing, :func:`launch_ink` returns ``None`` and the
caller keeps the existing ``rich`` TUI as the fallback. That is the documented
contract: Tier 2 is opt-in, Tier 1 never regresses.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from ..gateway.tui_protocol import TUI_PROTOCOL_VERSION

#: Default local API for an unconfigured launch. ``leo serve`` binds 8765.
DEFAULT_API_URL = "http://127.0.0.1:8765"

#: Relative to the checkout root in a source install.
BUNDLE_RELATIVE = Path("ui-tui") / "dist" / "index.mjs"


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def ink_bundle_path() -> Path:
    override = os.getenv("LEO_TUI_DIST", "").strip()
    if override:
        return Path(override).expanduser()
    return repo_root() / BUNDLE_RELATIVE


def node_executable() -> str | None:
    override = os.getenv("LEO_NODE", "").strip()
    if override:
        return override
    return shutil.which("node")


def api_url(explicit: str | None = None) -> str:
    candidate = (explicit or os.getenv("LEO_API_URL") or DEFAULT_API_URL).strip()
    return candidate.rstrip("/") or DEFAULT_API_URL


def ink_unavailable_reason(
    *, bundle: Path | None = None, node: str | None = None
) -> str | None:
    """Why the Ink frontend cannot start, or ``None`` when it can."""
    node_path = node or node_executable()
    bundle_path = bundle or ink_bundle_path()
    if not node_path:
        return "Node.js was not found on PATH (set LEO_NODE to its binary)"
    if not bundle_path.is_file():
        return (
            f"Ink bundle not found at {bundle_path} "
            "(run: npm --prefix ui-tui install && npm --prefix ui-tui run build)"
        )
    return None


def launch_ink(
    conversation_id: str | None = None,
    *,
    url: str | None = None,
    model: str = "",
    provider: str = "",
    cwd: str | None = None,
    bundle: Path | None = None,
    node: str | None = None,
) -> int | None:
    """Run the Ink frontend; ``None`` means unavailable (use the rich TUI).

    The child inherits the terminal, so Ink owns alternate-screen entry and
    exit. Only non-secret launch facts cross the boundary as environment; the
    API token, when configured, is forwarded because the frontend is the same
    authenticated local operator.
    """
    bundle_path = bundle or ink_bundle_path()
    node_path = node or node_executable()
    reason = ink_unavailable_reason(bundle=bundle_path, node=node_path)
    if reason is not None:
        print(reason, file=sys.stderr)
        return None

    env = dict(os.environ)
    env.update(
        {
            "LEO_TUI_API_URL": api_url(url),
            "LEO_TUI_PROTOCOL": TUI_PROTOCOL_VERSION,
            "LEO_TUI_CWD": cwd or os.getcwd(),
            "LEO_TUI_MODEL": model,
            "LEO_TUI_PROVIDER": provider,
        }
    )
    if conversation_id:
        env["LEO_TUI_CONVERSATION"] = conversation_id
    else:
        env.pop("LEO_TUI_CONVERSATION", None)
    try:
        return subprocess.run(
            [str(node_path), str(bundle_path)], env=env, check=False
        ).returncode
    except KeyboardInterrupt:
        return 130
    except OSError as exc:
        print(f"could not start the Ink frontend: {exc}", file=sys.stderr)
        return None


__all__ = [
    "DEFAULT_API_URL",
    "api_url",
    "ink_bundle_path",
    "ink_unavailable_reason",
    "launch_ink",
    "node_executable",
    "repo_root",
]
