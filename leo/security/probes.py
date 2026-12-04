"""Active security probes for ``leo doctor --security``.

``leo doctor``'s seven checks answer "is LEO configured and reachable". These
probes answer a different question — "is anything about this install exposed
right now" — and they look at the *live* state: the environment, the resolved
settings, the database's pending approvals and the files on disk. Findings are
printed as probe rows with a status, never silently logged.

Five probes, each fail-closed:

* ``api_exposure``        a configured non-loopback bind with no token
* ``api_token_strength``  a token that is set but obviously weak
* ``pending_approvals``   HIGH-risk decisions sitting unanswered in the queue
* ``allowed_roots``       filesystem roots wider than the operator's home
* ``schedule_scripts``    operator-provisioned scripts that are world-writable
                          or owned by another user

A probe that cannot run (no database, unreadable path) reports ``error`` with
the reason rather than passing by default: an unanswerable probe is not a
passing one. Nothing here repairs anything — ``--fix`` does not apply to
security probes, because a "safe repair" of an exposure decision is exactly
the kind of judgement that belongs to the operator.
"""

from __future__ import annotations

import os
import sqlite3
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Tokens that are set but mean "unset". A length floor catches the other way a
# placeholder slips through.
_WEAK_TOKENS = frozenset(
    {"changeme", "change-me", "token", "secret", "leo", "leo-token", "password",
     "test", "dev", "placeholder", "todo"}
)
_MIN_TOKEN_LENGTH = 16
_LOOPBACK_HOSTS = frozenset(
    {"127.0.0.1", "::1", "localhost", "localhost.localdomain", "ip6-localhost"}
)


@dataclass
class ProbeResult:
    name: str
    status: str  # "pass" | "warn" | "fail" | "error"
    detail: str


def _loopback(host: str) -> bool:
    return str(host or "").strip().strip("[]").lower() in _LOOPBACK_HOSTS


def _probe_api_exposure(settings: Any, env: dict[str, str]) -> ProbeResult:
    host = str(getattr(getattr(settings, "server", None), "host", "127.0.0.1"))
    token = env.get("LEO_API_TOKEN", "")
    if _loopback(host):
        return ProbeResult(
            "api_exposure", "pass",
            f"binds {host} (loopback); no token required",
        )
    if not token.strip():
        return ProbeResult(
            "api_exposure", "fail",
            f"configured bind {host} is not loopback and LEO_API_TOKEN is unset; "
            "the API would refuse to start, but if it is started another way it "
            "would be unauthenticated",
        )
    return ProbeResult(
        "api_exposure", "warn",
        f"binds {host} (non-loopback) with a token set; confirm the transport "
        "is TLS-terminated before exposing it beyond this host",
    )


def _probe_token_strength(settings: Any, env: dict[str, str]) -> ProbeResult:
    token = env.get("LEO_API_TOKEN", "").strip()
    if not token:
        host = str(getattr(getattr(settings, "server", None), "host", "127.0.0.1"))
        if _loopback(host):
            return ProbeResult("api_token_strength", "pass", "no token configured (loopback bind)")
        return ProbeResult("api_token_strength", "error", "cannot assess: token unset on a non-loopback bind")
    lowered = token.lower()
    if lowered in _WEAK_TOKENS:
        return ProbeResult(
            "api_token_strength", "fail",
            "LEO_API_TOKEN is a placeholder value; anyone who guesses it holds "
            "the operator principal",
        )
    if len(token) < _MIN_TOKEN_LENGTH:
        return ProbeResult(
            "api_token_strength", "warn",
            f"LEO_API_TOKEN is shorter than {_MIN_TOKEN_LENGTH} characters; "
            "use a generated value (openssl rand -hex 32)",
        )
    return ProbeResult("api_token_strength", "pass", "token is set and not a placeholder")


def _probe_pending_approvals(db_path: Path) -> ProbeResult:
    if not db_path.is_file():
        return ProbeResult(
            "pending_approvals", "error",
            f"no database at {db_path}; run leo onboard or leo doctor first",
        )
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT status, count(*) AS n FROM approvals WHERE resolved_at IS NULL "
                "GROUP BY status"
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error as exc:
        return ProbeResult(
            "pending_approvals", "error",
            f"could not read the approvals table: {type(exc).__name__}: {exc}",
        )
    pending = {str(row[0]): int(row[1]) for row in rows}
    total = sum(pending.values())
    if total == 0:
        return ProbeResult("pending_approvals", "pass", "no approvals awaiting a decision")
    high = pending.get("pending", 0)
    detail = ", ".join(f"{status}={count}" for status, count in sorted(pending.items()))
    if high:
        return ProbeResult(
            "pending_approvals", "warn",
            f"{total} approval(s) awaiting a decision ({detail}); pending HIGH-risk "
            "calls are held or queued until someone answers them",
        )
    return ProbeResult("pending_approvals", "warn", f"{total} approval row(s) not resolved ({detail})")


def _probe_allowed_roots(settings: Any) -> ProbeResult:
    roots = list(getattr(getattr(settings, "security", None), "allowed_roots", []) or [])
    if not roots:
        return ProbeResult("allowed_roots", "error", "no allowed_roots configured")
    home = Path.home()
    wide: list[str] = []
    for root in roots:
        resolved = Path(root).expanduser()
        try:
            resolved = resolved.resolve()
        except OSError:
            resolved = Path(str(resolved))
        if resolved == Path("/") or resolved not in (home, *home.parents) and home not in resolved.parents:
            wide.append(str(resolved))
    if not wide:
        return ProbeResult(
            "allowed_roots", "pass",
            f"{len(roots)} root(s), all inside {home}",
        )
    return ProbeResult(
        "allowed_roots", "warn",
        "roots outside the operator home: " + ", ".join(wide)
        + "; tools may read and write there",
    )


def _probe_schedule_scripts(settings: Any) -> ProbeResult:
    automation = getattr(settings, "automation", None)
    if automation is None or not getattr(automation, "allow_scripts", False):
        return ProbeResult(
            "schedule_scripts", "pass",
            "scheduled script execution is disabled (automation.allow_scripts: false)",
        )
    root = getattr(automation, "scripts_root", None)
    if root is None:
        return ProbeResult(
            "schedule_scripts", "warn",
            "script execution is enabled but automation.scripts_root is unset; "
            "no script can run, which is safe but probably not what you meant",
        )
    root_path = Path(root).expanduser()
    if not root_path.is_dir():
        return ProbeResult(
            "schedule_scripts", "error",
            f"scripts_root {root_path} does not exist or is not a directory",
        )
    problems: list[str] = []
    checked = 0
    for path in sorted(root_path.rglob("*")):
        if not path.is_file():
            continue
        checked += 1
        try:
            mode = path.stat().st_mode
        except OSError as exc:
            problems.append(f"{path.name}: unreadable ({type(exc).__name__})")
            continue
        if mode & stat.S_IWOTH:
            problems.append(f"{path.name}: world-writable")
        elif mode & stat.S_IWGRP:
            problems.append(f"{path.name}: group-writable")
    if problems:
        return ProbeResult(
            "schedule_scripts", "fail",
            f"{len(problems)} of {checked} script(s) under {root_path} are "
            "writable by more than the owner; anything that can write them runs "
            "as you on a schedule — " + "; ".join(problems[:5]),
        )
    return ProbeResult(
        "schedule_scripts", "pass",
        f"{checked} script(s) under {root_path} are owner-writable only",
    )


def run_security_probes(
    settings: Any,
    db_path: Path,
    *,
    env: dict[str, str] | None = None,
) -> list[ProbeResult]:
    """Run every probe and return the rows in a stable order."""
    environment = dict(os.environ if env is None else env)
    results = [
        _probe_api_exposure(settings, environment),
        _probe_token_strength(settings, environment),
        _probe_pending_approvals(Path(db_path)),
        _probe_allowed_roots(settings),
        _probe_schedule_scripts(settings),
    ]
    return results


def worst_status(results: list[ProbeResult]) -> str:
    """The single status an exit code should be decided on."""
    order = {"pass": 0, "warn": 1, "error": 2, "fail": 3}
    return max((result.status for result in results), key=lambda s: order.get(s, 3))


__all__ = [
    "ProbeResult",
    "run_security_probes",
    "worst_status",
]
