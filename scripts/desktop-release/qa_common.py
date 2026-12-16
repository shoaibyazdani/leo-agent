"""Shared helpers for the desktop release QA scripts.

Stdlib only on purpose: these scripts run on clean machines against an
installed LEO Agent package, where the LEO development environment (and its
third-party dependencies) is not available.

All scripts report through :class:`Checks` and write a JSON + Markdown report
so the CI job can publish private evidence artifacts.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

PASS = "pass"
FAIL = "fail"
SKIP = "skip"


# --------------------------------------------------------------------------- #
# Checks and reports
# --------------------------------------------------------------------------- #
@dataclass
class Check:
    name: str
    status: str
    seconds: float
    detail: str = ""


@dataclass
class Checks:
    """Run named checks, keep going after a failure, print as they go."""

    items: list[Check] = field(default_factory=list)

    def run(self, name: str, fn: Callable[[], Any], *, skip_reason: str | None = None) -> Check:
        if skip_reason:
            check = Check(name, SKIP, 0.0, skip_reason)
        else:
            started = time.monotonic()
            try:
                detail = fn()
                check = Check(name, PASS, time.monotonic() - started, str(detail or ""))
            except Exception as exc:  # noqa: BLE001 - a QA check reports, never crashes the run
                check = Check(name, FAIL, time.monotonic() - started, f"{type(exc).__name__}: {exc}")
        self.items.append(check)
        suffix = f" - {check.detail}" if check.detail else ""
        print(f"[qa] {check.status.upper():4} {name} ({check.seconds:.2f}s){suffix}", flush=True)
        return check

    @property
    def ok(self) -> bool:
        return all(item.status != FAIL for item in self.items)

    def summary(self) -> dict[str, int]:
        return {
            status: sum(1 for item in self.items if item.status == status)
            for status in (PASS, FAIL, SKIP)
        }


def write_reports(
    checks: Checks,
    *,
    kind: str,
    platform: str,
    arch: str,
    json_out: Path | None,
    md_out: Path | None,
    extra: dict[str, Any] | None = None,
    notes: list[str] | None = None,
) -> dict[str, Any]:
    """Write the machine-readable and human-readable QA report."""
    payload: dict[str, Any] = {
        "kind": kind,
        "platform": platform,
        "arch": arch,
        "ok": checks.ok,
        "summary": checks.summary(),
        "checks": [asdict(item) for item in checks.items],
        "notes": notes or [],
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        **(extra or {}),
    }
    if json_out:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    if md_out:
        md_out.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            f"# Desktop QA - {kind} - {platform}-{arch}",
            "",
            f"- Result: **{'PASS' if checks.ok else 'FAIL'}**",
            f"- Summary: {checks.summary()}",
            f"- Generated: {payload['generated_at']}",
            "",
            "| Check | Result | Time | Detail |",
            "|---|---|---|---|",
        ]
        for item in checks.items:
            detail = item.detail.replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {item.name} | {item.status} | {item.seconds:.2f}s | {detail} |")
        if extra:
            lines += ["", "## Baselines", ""]
            for key, value in extra.items():
                lines.append(f"- {key}: {value}")
        if notes:
            lines += ["", "## Notes", ""] + [f"- {note}" for note in notes]
        md_out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return payload


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def http(
    base: str,
    path: str,
    *,
    token: str | None = None,
    method: str = "GET",
    body: Any = None,
    timeout: float = 60.0,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """One HTTP request; HTTP errors are returned, never raised."""
    url = base.rstrip("/") + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request_headers = {"Accept": "application/json"}
    if body is not None:
        request_headers["Content-Type"] = "application/json"
    if token:
        request_headers["Authorization"] = f"Bearer {token}"
    request_headers.update(headers or {})
    request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - loopback only
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read()
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError):
        raise


def json_body(payload: bytes) -> Any:
    return json.loads(payload.decode("utf-8"))


class SseStream:
    """Read a server-sent-event response from /chat/stream."""

    def __init__(self, base: str, path: str, *, token: str | None, body: Any, timeout: float = 180.0):
        data = json.dumps(body).encode("utf-8")
        headers = {"Accept": "text/event-stream", "Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(base.rstrip("/") + path, data=data, headers=headers, method="POST")
        self._response = urllib.request.urlopen(request, timeout=timeout)  # noqa: S310 - loopback only
        self.status = self._response.status

    def events(self) -> Iterator[dict[str, Any]]:
        for raw in self._response:
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload:
                    yield json.loads(payload)

    def close(self) -> None:
        try:
            self._response.close()
        except Exception:  # noqa: BLE001 - closing a finished stream is best effort
            pass

    def __enter__(self) -> "SseStream":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


# --------------------------------------------------------------------------- #
# Processes and environment
# --------------------------------------------------------------------------- #
def sanitized_env(extra: dict[str, str] | None = None, *, minimal_path: bool = False) -> dict[str, str]:
    """Environment with every LEO_* variable (and Python injection) removed."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("LEO_")}
    for name in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP"):
        env.pop(name, None)
    if minimal_path:
        env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin" if os.name != "nt" else env.get("PATH", "")
    env.update(extra or {})
    return env


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_until(
    predicate: Callable[[], Any],
    *,
    timeout: float,
    interval: float = 0.25,
    description: str = "condition",
) -> Any:
    """Poll ``predicate`` until truthy; raise with the last value on timeout."""
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        try:
            last = predicate()
        except Exception as exc:  # noqa: BLE001 - transient during startup
            last = exc
        else:
            if last:
                return last
        time.sleep(interval)
    raise TimeoutError(f"timed out after {timeout:.0f}s waiting for {description} (last: {last!r})")


def process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            out = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True, text=True, timeout=30,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return False
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _ps_rows() -> list[tuple[int, int, int]]:
    """(pid, ppid, rss_kb) for every process, via ps or PowerShell."""
    if os.name == "nt":
        script = (
            "Get-CimInstance Win32_Process | "
            "Select-Object ProcessId,ParentProcessId,WorkingSetSize | ConvertTo-Json -Compress"
        )
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=120,
        ).stdout
        rows = json.loads(out) if out.strip() else []
        if isinstance(rows, dict):
            rows = [rows]
        return [(int(r["ProcessId"]), int(r["ParentProcessId"]), int(r["WorkingSetSize"]) // 1024) for r in rows]
    out = subprocess.run(
        ["ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "rss="],
        capture_output=True, text=True, timeout=60,
    ).stdout
    rows = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 3:
            rows.append((int(parts[0]), int(parts[1]), int(parts[2])))
    return rows


def process_tree(pid: int) -> set[int]:
    """All descendants of ``pid`` (including ``pid``) from one process snapshot."""
    rows = _ps_rows()
    tree = {pid}
    changed = True
    while changed:
        changed = False
        for child, parent, _rss in rows:
            if parent in tree and child not in tree:
                tree.add(child)
                changed = True
    return tree


def process_tree_rss_bytes(pid: int) -> int:
    rows = {row[0]: row[2] for row in _ps_rows()}
    return sum(rows.get(item, 0) for item in process_tree(pid)) * 1024


def directory_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                pass
    return total


def tail(path: Path, lines: int = 80) -> str:
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(content[-lines:])


def human_bytes(value: int | float) -> str:
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GiB"


def platform_tag() -> tuple[str, str]:
    """(platform, arch) in the release pipeline's vocabulary."""
    machine = os.uname().machine if hasattr(os, "uname") else os.environ.get("PROCESSOR_ARCHITECTURE", "")
    arch = "x64" if machine.lower() in {"x86_64", "amd64"} else "arm64"
    return ("win" if os.name == "nt" else "mac", arch)


def redact_paths(text: str) -> str:
    """Strip the runner's home directory from logs copied into reports."""
    home = str(Path.home())
    return text.replace(home, "~") if home else text


__all__ = [
    "PASS", "FAIL", "SKIP", "Check", "Checks", "write_reports", "http", "json_body",
    "SseStream", "sanitized_env", "free_port", "wait_until", "process_alive",
    "process_tree", "process_tree_rss_bytes", "directory_size", "tail", "human_bytes",
    "platform_tag", "redact_paths", "sys",
]
