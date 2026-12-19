#!/usr/bin/env python3
"""End-to-end smoke test for the frozen LEO desktop backend.

Proves the bundled executable (not the source checkout) can:

1. start from an arbitrary cwd whose path contains spaces and Unicode,
2. read ``LEO_HOME`` and ``LEO_API_TOKEN`` from the environment,
3. answer ``GET /health`` with 200,
4. serve the renderer at ``GET /desktop`` with reachable ``main.js``/``styles.css``,
5. initialize SQLite under ``LEO_HOME``,
6. answer one chat turn through the local API using the offline mock provider.

No live model provider is contacted: the run forces ``LEO_ALLOW_MOCK_FALLBACK``
and strips provider environment variables. Stdlib only, so it runs on the
Windows and macOS CI runners without installing anything.

Usage::

    python packaging/backend/smoke.py
    python packaging/backend/smoke.py --work-dir "$RUNNER_TEMP/leo-smoke"
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DEFAULT_EXE = (
    ROOT
    / "desktop"
    / "resources"
    / "backend"
    / "leo-backend"
    / ("leo-backend.exe" if os.name == "nt" else "leo-backend")
)


def log(message: str) -> None:
    print(f"[smoke] {message}", flush=True)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def request(url: str, token: str, *, body: dict | None = None, timeout: float = 60.0):
    data = None
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as response:  # noqa: S310 - localhost only
        return response.status, response.headers.get("content-type", ""), response.read()


def wait_for_health(base: str, proc: subprocess.Popen, log_path: Path, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    last_error = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"backend exited early with code {proc.returncode}")
        try:
            status, _ctype, payload = request(f"{base}/health", token="", timeout=5.0)
            if status == 200 and json.loads(payload).get("status") not in {"error"}:
                log("GET /health -> 200")
                return
        except (urllib.error.URLError, ConnectionError, TimeoutError, json.JSONDecodeError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        time.sleep(0.5)
    raise RuntimeError(f"/health did not become ready in {timeout:.0f}s (last: {last_error})\n{tail(log_path)}")


def tail(path: Path, lines: int = 80) -> str:
    if not path.is_file():
        return f"(no log at {path})"
    content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(content[-lines:])


def wait_for_db(db_path: Path, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if db_path.is_file() and db_path.stat().st_size > 0:
            with db_path.open("rb") as handle:
                if handle.read(16) == b"SQLite format 3\x00":
                    return
        time.sleep(0.25)
    raise RuntimeError(f"SQLite database was not created at {db_path}")


def check_renderer(base: str, token: str) -> None:
    status, ctype, payload = request(f"{base}/desktop", token)
    if status != 200 or not ctype.startswith("text/html"):
        raise RuntimeError(f"GET /desktop -> {status} ({ctype})")
    html = payload.decode("utf-8", errors="replace")
    refs = sorted(set(re.findall(r'(?:src|href)="(/desktop/assets/[^"]+)"', html)))
    log(f"GET /desktop -> 200 (asset refs: {', '.join(refs) or 'none'})")
    paths = {urllib.parse.urlsplit(ref).path for ref in refs}
    for expected in ("/desktop/assets/app/main.js", "/desktop/assets/app/styles.css"):
        if expected not in paths:
            raise RuntimeError(f"index.html does not reference {expected}")
    for ref in refs:
        status, _ctype, asset = request(f"{base}{ref}", token)
        if status != 200 or len(asset) < 1000:
            raise RuntimeError(f"GET {ref} -> {status} ({len(asset)} bytes)")
        log(f"GET {ref} -> 200 ({len(asset)} bytes)")


def check_chat(base: str, token: str) -> None:
    status, _ctype, payload = request(
        f"{base}/chat", token, body={"message": "smoke test ping"}, timeout=180.0
    )
    if status != 200:
        raise RuntimeError(f"POST /chat -> {status}: {payload[:500]!r}")
    result = json.loads(payload)
    content = str(result.get("content") or "")
    if result.get("status") == "error" or not content:
        raise RuntimeError(f"mock chat turn failed: {json.dumps(result)[:800]}")
    if "smoke test ping" not in content:
        raise RuntimeError(f"mock reply does not echo the prompt: {content[:200]!r}")
    log(f"POST /chat -> 200 (mock reply: {content[:60]!r})")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--exe", type=Path, default=DEFAULT_EXE, help="frozen backend executable")
    parser.add_argument("--work-dir", type=Path, default=None, help="where the run directory is created")
    parser.add_argument("--timeout", type=float, default=240.0, help="seconds to wait for /health")
    args = parser.parse_args()

    exe = args.exe.resolve()
    if not exe.is_file():
        raise SystemExit(f"frozen backend not found: {exe}\nbuild it first: python packaging/backend/build.py")

    base_work = args.work_dir or Path(tempfile.gettempdir())
    base_work.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="leo-smoke-", dir=base_work))
    # The whole point: spaces and non-ASCII in both the home and the cwd.
    home = work / "LÉO hômé with spaces"
    cwd = work / "wörk dir" / "sub dir"
    home.mkdir(parents=True)
    cwd.mkdir(parents=True)
    data_dir = home / "data"
    config = home / "leo.yaml"
    config.write_text(f"paths:\n  data: {json.dumps(str(data_dir))}\n", encoding="utf-8")
    log_path = work / "backend.log"
    token = secrets.token_hex(16)
    port = free_port()
    base = f"http://127.0.0.1:{port}"

    env = {k: v for k, v in os.environ.items() if not k.startswith("LEO_")}
    for name in (
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_MODEL",
        "ANTHROPIC_AUTH_TOKEN",
        "PYTHONPATH",
        "PYTHONHOME",
    ):
        env.pop(name, None)
    env.update(
        {
            "LEO_HOME": str(home),
            "LEO_CONFIG": str(config),
            "LEO_API_TOKEN": token,
            "LEO_ALLOW_MOCK_FALLBACK": "true",
            "LEO_NO_NOTIFY": "1",
        }
    )

    cmd = [str(exe), "serve", "--host", "127.0.0.1", "--port", str(port)]
    log(f"exe:  {exe}")
    log(f"home: {home}")
    log(f"cwd:  {cwd}")
    log(f"cmd:  {' '.join(cmd)}")
    log_file = log_path.open("wb")
    proc = subprocess.Popen(  # noqa: S603 - our own frozen executable
        cmd,
        cwd=cwd,
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        start_new_session=(os.name != "nt"),
    )
    ok = False
    try:
        wait_for_health(base, proc, log_path, args.timeout)
        check_renderer(base, token)

        db_path = data_dir / "leo.db"
        wait_for_db(db_path)
        connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            tables = connection.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table'"
            ).fetchone()[0]
        finally:
            connection.close()
        if tables < 1:
            raise RuntimeError(f"SQLite at {db_path} has no tables")
        log(f"SQLite initialized under LEO_HOME: {db_path} ({tables} tables)")

        check_chat(base, token)
        log("PASS: frozen backend serves /health, /desktop, SQLite and a mock chat turn")
        ok = True
        return 0
    except Exception as exc:  # noqa: BLE001 - report, never mask the log
        print(f"[smoke] FAIL: {exc}", file=sys.stderr, flush=True)
        print(f"[smoke] backend log ({log_path}):\n{tail(log_path)}", file=sys.stderr, flush=True)
        print(f"[smoke] work dir kept for inspection: {work}", file=sys.stderr, flush=True)
        return 1
    finally:
        if proc.poll() is None:
            if os.name == "nt":
                proc.terminate()
            else:
                import signal

                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
        # Close the log handle and reap the child before deleting the tree:
        # Windows refuses to remove files that are still open.
        log_file.close()
        if ok:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
