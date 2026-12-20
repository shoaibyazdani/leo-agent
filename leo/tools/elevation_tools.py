"""Administrator-command toolset: one sudo command behind a protected prompt.

The model can ask for an elevated command, but it can never see or supply the
owner's password. The executor's approval gate runs first (the card names the
command); after approval the tool asks the surface's protected prompt for the
password, hands it to :mod:`leo.security.elevation` for exactly one command,
and overwrites it. Only a local operator surface has such a prompt, so a chat
channel, a scheduled run or a subagent gets a truthful refusal instead.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

from ..contracts import RiskLevel, ToolSpec
from ..security.elevation import (
    ElevationAuthError,
    ElevationUnavailable,
    run_elevated,
    sudo_available,
)
from ..security.protected_input import (
    REQUEST_TIMEOUT_SECONDS,
    ProtectedInputCancelled,
    ProtectedInputUnavailable,
    request_secret,
)
from .builtins import _safe_path
from .shell_policy import preflight as shell_preflight

NAME = "run_as_admin"

#: The prompt and the command share one executor deadline; the prompt is the
#: part that depends on a human, so it gets the clarify bound, and the command
#: keeps the shell's own (configurable, capped at one hour) bound.
SPEC_TIMEOUT_SECONDS = REQUEST_TIMEOUT_SECONDS + 3600.0 + 60.0

_TERMINAL_SURFACES = frozenset({"tui", "web", "electron"})


async def run_as_admin(args: dict[str, Any], ctx: dict[str, Any]) -> Any:
    settings = ctx["settings"]
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ValueError("command must be a non-empty string")
    if os.name != "posix" or not sudo_available():
        raise ElevationUnavailable(
            "administrator elevation is not available on this host"
        )
    # Same policy floor as the shell tool: this is a shell command, only its
    # privilege is elevated. The executor checks this before the approval card;
    # repeating it here keeps a direct handler call honest.
    violation = shell_preflight("run_as_admin", {"command": command}, settings)
    if violation:
        raise PermissionError(violation)

    if int(ctx.get("agent_depth") or 0) > 0:
        raise ElevationUnavailable(
            "administrator elevation is never available to delegated agent work"
        )
    turn = ctx.get("turn_context") or {}
    surface = str(turn.get("surface") or "")
    if turn and surface not in _TERMINAL_SURFACES:
        raise ElevationUnavailable(
            "administrator elevation needs the owner's protected prompt on a "
            "local terminal or desktop surface"
        )

    cwd = _safe_path(args.get("cwd") or ctx.get("workdir") or str(settings.root), ctx)
    if not cwd.is_dir():
        raise ValueError(f"cwd is not a directory: {cwd}")
    configured_timeout = float(settings.security.shell_timeout_seconds)
    try:
        timeout = float(args.get("timeout") or configured_timeout)
    except (TypeError, ValueError):
        timeout = configured_timeout
    timeout = max(1.0, min(timeout, configured_timeout))

    short = " ".join(command.split())
    if len(short) > 160:
        short = short[:157] + "..."
    try:
        secret = await request_secret(
            prompt=f"sudo password to run: {short}", purpose="sudo"
        )
    except ProtectedInputUnavailable as exc:
        raise ElevationUnavailable(str(exc)) from exc
    except ProtectedInputCancelled as exc:
        raise PermissionError("the owner cancelled the sudo prompt") from exc

    try:
        # The password is only ever held here and inside the runner.
        from .process_tools import credential_env_names

        env = {
            key: value
            for key, value in os.environ.items()
            if key not in credential_env_names()
        }
        result = await asyncio.to_thread(
            run_elevated,
            command,
            secret,
            cwd=str(cwd),
            timeout=timeout,
            env=env,
        )
    except ElevationAuthError as exc:
        raise PermissionError(str(exc)) from exc
    finally:
        secret.destroy()
    return result.as_dict()


def _schema(properties: dict[str, Any], required: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


SPEC = ToolSpec(
    name=NAME,
    description=(
        "Run ONE shell command with administrator (sudo) privileges. The owner "
        "types the password into a protected prompt: you never see it and it is "
        "never stored. Only available on a local terminal or desktop surface; "
        "chat channels refuse it. The command still passes the normal shell "
        "policy and needs the owner's approval first. Do not put a password in "
        "the command -- if sudo needs one the owner is asked directly."
    ),
    category="development",
    risk=RiskLevel.HIGH,
    permissions=["terminal:execute"],
    # One approval, one elevated command: a replayed call cannot run twice.
    consume_approval=True,
    # A password pasted into the command text is refused before it is recorded.
    secret_scan=True,
    # The executor refuses this tool before the approval card on a surface
    # that cannot show the owner's protected prompt.
    requires_operator_prompt=True,
    input_schema=_schema(
        {
            "command": {"type": "string", "minLength": 1},
            "cwd": {"type": "string"},
            "timeout": {"type": "number", "minimum": 0.1},
        },
        ("command",),
    ),
    timeout_seconds=SPEC_TIMEOUT_SECONDS,
    resource_field="cwd",
)


def register(registry: Any, services: Any = None) -> list[str]:
    registry.register(SPEC, run_as_admin)
    return [NAME]


__all__ = ["NAME", "SPEC", "register", "run_as_admin"]
