#!/usr/bin/env python3
"""Functional QA against an installed (frozen) LEO backend executable.

Runs the real server binary - from the installed app bundle, not the source
checkout - with a fresh LEO_HOME and explicit offline mock providers. No live
model provider is contacted and no network access is needed.

Covered (issue #350, release gate G3):
  * offline first launch and provider onboarding state (no provider configured)
  * streaming chat (/chat/stream)
  * stop/cancel (/conversations/{id}/stop and /runs/{id}/cancel)
  * settings persistence across restart (POST /models/default -> leo.yaml)
  * memory write + search, including after a restart
  * one synthetic approval flow (409 -> /approvals -> resolve -> approved run)
  * backup and restore through the bundled CLI (integrity + row counts)

Usage::

    python scripts/desktop-release/qa_backend.py --exe /path/to/leo-backend
    python scripts/desktop-release/qa_backend.py --exe ... --json-out report.json --md-out report.md
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from qa_common import (  # noqa: E402
    Checks,
    SseStream,
    free_port,
    http,
    json_body,
    platform_tag,
    process_alive,
    sanitized_env,
    tail,
    wait_until,
    write_reports,
)

MOCK_CAPABILITIES = "[text, streaming, tools, structured, usage, vision]"


class Backend:
    """The frozen executable as a server or CLI, always with this run's LEO_HOME."""

    def __init__(self, exe: Path, root: Path) -> None:
        self.exe = exe
        self.root = root
        self.home = root / "home"
        self.cwd = root / "cwd"
        self.home.mkdir(parents=True)
        self.cwd.mkdir(parents=True)
        self.config = self.home / "leo.yaml"
        self.log_path = root / "backend.log"
        self.proc: subprocess.Popen | None = None
        self.port: int | None = None
        self._log_handle = None

    # -- configuration ----------------------------------------------------- #
    @property
    def data_dir(self) -> Path:
        return self.home / "data"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "leo.db"

    def write_config(self, models: str = "", security: str = "") -> None:
        self.config.write_text(
            "paths:\n"
            f"  data: {json.dumps(str(self.data_dir))}\n"
            f"{models}{security}",
            encoding="utf-8",
        )

    def mock_models_config(self) -> str:
        return (
            "models:\n"
            "  default: mock\n"
            "  fallback: mock-2\n"
            "  providers:\n"
            "    mock:\n"
            "      kind: mock\n"
            "      model: mock-1\n"
            f"      capabilities: {MOCK_CAPABILITIES}\n"
            "    mock-2:\n"
            "      kind: mock\n"
            "      model: mock-2\n"
            f"      capabilities: {MOCK_CAPABILITIES}\n"
        )

    # -- lifecycle --------------------------------------------------------- #
    def env(self) -> dict[str, str]:
        return sanitized_env(
            {
                "LEO_HOME": str(self.home),
                "LEO_CONFIG": str(self.config),
                "LEO_NO_NOTIFY": "1",
            }
        )

    @property
    def base(self) -> str:
        if self.port is None:
            raise RuntimeError("backend is not running")
        return f"http://127.0.0.1:{self.port}"

    def get(self, path: str, **kwargs):
        return http(self.base, path, **kwargs)

    def post(self, path: str, body=None, **kwargs):
        return http(self.base, path, method="POST", body=body, **kwargs)

    def _healthy(self) -> bool:
        if self.proc is None or self.proc.poll() is not None:
            return False
        try:
            status, _headers, payload = self.get("/health", timeout=5)
        except Exception:  # noqa: BLE001 - not up yet
            return False
        return status == 200 and json_body(payload).get("status") == "ok"

    def start(self, timeout: float = 300.0) -> "Backend":
        self.port = free_port()
        self._log_handle = self.log_path.open("ab")
        self.proc = subprocess.Popen(  # noqa: S603 - the installed LEO backend
            [str(self.exe), "serve", "--host", "127.0.0.1", "--port", str(self.port)],
            cwd=self.cwd,
            env=self.env(),
            stdin=subprocess.DEVNULL,
            stdout=self._log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=(os.name != "nt"),
        )
        wait_until(self._healthy, timeout=timeout, interval=0.5, description="backend /health")
        return self

    def stop(self, timeout: float = 30.0) -> int | None:
        if self.proc is not None and self.proc.poll() is None:
            if os.name == "nt":
                self.proc.terminate()
            else:
                try:
                    os.killpg(self.proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            try:
                self.proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)
        code = self.proc.returncode if self.proc is not None else None
        self.proc = None
        if self._log_handle is not None:
            self._log_handle.close()
            self._log_handle = None
        return code

    def restart(self) -> None:
        self.stop()
        self.start()

    def cli(self, *args: str, timeout: float = 180.0) -> subprocess.CompletedProcess:
        return subprocess.run(  # noqa: S603 - the installed LEO backend
            [str(self.exe), *args],
            cwd=self.cwd,
            env=self.env(),
            capture_output=True,
            text=True,
            timeout=timeout,
        )


# --------------------------------------------------------------------------- #
# Assertions
# --------------------------------------------------------------------------- #
def expect(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def expect_status(response, expected: int, label: str) -> bytes:
    status, _headers, payload = response
    expect(status == expected, f"{label}: expected HTTP {expected}, got {status}: {payload[:300]!r}")
    return payload


def table_counts(db_path: Path) -> dict[str, int]:
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        names = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        return {name: connection.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0] for name in names}
    finally:
        connection.close()


def integrity_ok(db_path: Path) -> bool:
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        connection.close()


def read_stream_events(stream: SseStream) -> list[dict]:
    return list(stream.events())


# --------------------------------------------------------------------------- #
# Scenarios
# --------------------------------------------------------------------------- #
def run_offline_first_launch(checks: Checks, backend: Backend, state: dict) -> None:
    backend.write_config()
    backend.start()

    def health():
        payload = json_body(expect_status(backend.get("/health"), 200, "GET /health"))
        expect(not payload.get("providers"), f"fresh home must have no provider, got {payload.get('providers')}")
        expect(payload.get("catalog") == [], f"catalog must be empty, got {payload.get('catalog')}")
        expect(payload.get("tools", 0) > 0, "no tools registered")
        expect(Path(payload["db"]).is_relative_to(backend.home), f"db outside LEO_HOME: {payload['db']}")
        return f"providers={payload.get('providers')} catalog={payload.get('catalog')} tools={payload.get('tools')}"

    checks.run("offline first launch: healthy, no provider, DB under LEO_HOME", health)

    def onboarding():
        status, headers, payload = backend.get("/onboarding/pair")
        expect(status == 200, f"GET /onboarding/pair -> {status}")
        expect("text/html" in headers.get("content-type", ""), f"unexpected content type {headers.get('content-type')}")
        expect(len(payload) > 200, "onboarding page is empty")
        return f"{len(payload)} bytes of setup page"

    checks.run("provider onboarding state: setup page reachable offline", onboarding)

    def blocked_state():
        payload = json_body(expect_status(backend.get("/status"), 200, "GET /status"))
        health_payload = payload["health"]
        expect(health_payload.get("provider") is None, f"provider should be null, got {health_payload.get('provider')}")
        expect(health_payload.get("providers") == {}, f"providers should be empty, got {health_payload.get('providers')}")
        return "status reports no configured provider (honest blocked state)"

    checks.run("provider onboarding state: /status is honestly blocked", blocked_state)
    backend.stop()
    state["phase1_stopped"] = True


def run_mock_scenarios(checks: Checks, backend: Backend, state: dict) -> None:
    security = (
        "security:\n"
        "  high_risk_requires_approval: true\n"
        "  wait_for_approval: false\n"
        "  shell_mode: manual\n"
    )
    backend.write_config(backend.mock_models_config(), security)
    backend.start()

    def simulated_state():
        payload = json_body(expect_status(backend.get("/health"), 200, "GET /health"))
        expect(set(payload.get("providers", {})) == {"mock", "mock-2"}, f"providers={payload.get('providers')}")
        expect(payload.get("default_provider") == "mock", f"default={payload.get('default_provider')}")
        return f"providers={payload['providers']} default={payload['default_provider']}"

    checks.run("mock provider state: two offline providers, default mock", simulated_state)

    def streaming_chat():
        with SseStream(backend.base, "/chat/stream", token=None, body={"message": "stream smoke"}) as stream:
            events = read_stream_events(stream)
        types = [event.get("type") for event in events]
        expect("run.started" in types, f"no run.started: {types}")
        expect("run.finished" in types, f"no run.finished: {types}")
        finished = next(event for event in events if event["type"] == "run.finished")
        expect(finished.get("status") == "completed", f"run.finished={finished}")
        content = "".join(
            event.get("delta", "") for event in events if event.get("type") == "message.delta"
        )
        final = next((event for event in events if event.get("type") == "message.finished"), {})
        expect("stream smoke" in (content or final.get("content", "")), f"mock echo missing: {content!r}")
        return f"{len(events)} events, {len(content)} streamed chars"

    checks.run("streaming chat: /chat/stream completes with mock output", streaming_chat)

    def seed_backlog(conversation_id: str, messages: int = 8000) -> None:
        """Give a conversation enough history that a turn runs long enough to interrupt.

        This is test data, not a fake check: the turn loads and processes the
        real backlog through the normal code path, which is what makes the
        cancel land mid-flight instead of after the mock answered.
        """
        filler = "context filler " * 150
        timestamp = "2026-01-01T00:00:00+00:00"
        connection = sqlite3.connect(backend.db_path, timeout=60)
        try:
            if connection.execute(
                "SELECT 1 FROM conversations WHERE id=?", (conversation_id,)
            ).fetchone() is None:
                connection.execute(
                    "INSERT INTO conversations(id, channel, subject, created_at, updated_at) "
                    "VALUES(?,?,?,?,?)",
                    (conversation_id, "api", None, timestamp, timestamp),
                )
            connection.executemany(
                "INSERT INTO messages(conversation_id, role, content, metadata, created_at) "
                "VALUES(?,?,?,?,?)",
                [
                    (conversation_id, "user" if index % 2 == 0 else "assistant", f"{filler}{index}", "{}", timestamp)
                    for index in range(messages)
                ],
            )
            connection.commit()
        finally:
            connection.close()

    def interrupt_stream(label: str, interrupt) -> str:
        conversation_id = f"conv-qa-{label}"
        seed_backlog(conversation_id)
        last = "no attempt"
        for attempt in range(3):
            events: list[dict] = []
            reader_error: list[BaseException] = []
            started = threading.Event()

            def reader() -> None:
                try:
                    with SseStream(
                        backend.base, "/chat/stream", token=None,
                        body={"message": f"interrupt {label}", "conversation_id": conversation_id},
                    ) as stream:
                        for event in stream.events():
                            events.append(event)
                            if event.get("type") == "run.started":
                                started.set()
                except BaseException as exc:  # noqa: BLE001 - reported below, never lost
                    reader_error.append(exc)
                    started.set()

            thread = threading.Thread(target=reader, daemon=True)
            thread.start()
            expect(started.wait(180), "stream never produced run.started")
            if reader_error:
                raise AssertionError(f"stream reader failed before run.started: {reader_error[0]!r}")
            first = next((event for event in events if event["type"] == "run.started"), None)
            expect(first is not None, f"no run.started event: {[e.get('type') for e in events]}")
            outcome = interrupt(first)
            thread.join(300)
            if reader_error:
                raise AssertionError(f"stream reader failed: {reader_error[0]!r}")
            terminal = [event for event in events if event.get("type") == "run.finished"]
            expect(terminal, f"stream ended without run.finished: {[e.get('type') for e in events]}")
            final_status = terminal[-1].get("status")
            if outcome["status"] == 200 and outcome["accepted"]:
                expect(final_status == "cancelled", f"interrupt accepted but run finished {final_status}")
                return f"{outcome['details']}; run finished cancelled (attempt {attempt + 1})"
            # Lost race: a 200 without acceptance (stop found the turn already
            # finished, cancel found nothing live) retries like any refusal.
            last = (
                f"HTTP {outcome['status']} accepted={outcome['accepted']} "
                f"{outcome['details']} (run finished {final_status})"
            )
            seed_backlog(conversation_id)
        raise AssertionError(f"could not interrupt an active run after 3 attempts; last {last}")

    def stop_mid_flight():
        def interrupt(first):
            status, _headers, payload = backend.post(
                f"/conversations/{first['conversation_id']}/stop", timeout=30
            )
            body = json_body(payload) if payload else {}
            accepted = status == 200 and body.get("stopping") is True
            return {
                "status": status,
                "accepted": accepted,
                "details": f"/conversations/{{id}}/stop -> {status} {body}",
            }

        return interrupt_stream("stop", interrupt)

    checks.run("stop: /conversations/{id}/stop interrupts an active run", stop_mid_flight)

    def cancel_mid_flight():
        def interrupt(first):
            status, _headers, payload = backend.post(f"/runs/{first['run_id']}/cancel", timeout=30)
            body = json_body(payload) if payload else {}
            accepted = status == 200 and body.get("cancelled") is True
            return {
                "status": status,
                "accepted": accepted,
                "details": f"/runs/{{id}}/cancel -> {status} {body}",
            }

        return interrupt_stream("cancel", interrupt)

    checks.run("stop/cancel: /runs/{id}/cancel interrupts an active run", cancel_mid_flight)

    def memory_write():
        status, _headers, payload = backend.post(
            "/memory",
            {"content": "QA baseline fact zebra-42", "category": "semantic", "kind": "fact"},
        )
        expect(status == 200, f"POST /memory -> {status}: {payload[:300]!r}")
        record = json_body(payload)
        expect(record.get("content") == "QA baseline fact zebra-42", f"record={record}")
        state["memory_id"] = record["id"]
        return f"memory {record['id']}"

    checks.run("memory write: POST /memory", memory_write)

    def memory_search():
        status, _headers, payload = backend.get("/memory/search?q=zebra-42")
        expect(status == 200, f"search -> {status}")
        results = json_body(payload)["results"]
        expect(any("zebra-42" in row["content"] for row in results), f"not found: {results}")
        return f"{len(results)} result(s)"

    checks.run("memory search: GET /memory/search finds the fact", memory_search)

    def approval_flow():
        status, _headers, payload = backend.post(
            "/tools/shell/execute", {"arguments": {"command": "echo approved-run"}}
        )
        expect(status == 409, f"high-risk shell should need approval, got {status}: {payload[:300]!r}")
        match = re.search(r"apr_[0-9a-f]+", payload.decode())
        expect(match is not None, f"no approval id in {payload[:300]!r}")
        approval_id = match.group(0)

        status, _headers, payload = backend.get("/approvals")
        expect(status == 200, f"/approvals -> {status}")
        rows = json_body(payload)["approvals"]
        row = next((item for item in rows if item["id"] == approval_id), None)
        expect(row is not None, f"{approval_id} missing from {[r['id'] for r in rows]}")
        expect(row["status"] == "pending", f"approval status={row['status']}")

        status, _headers, payload = backend.post(
            f"/approvals/{approval_id}/resolve",
            {"approved": True, "confirm_action": row["action"]},
        )
        expect(status == 200, f"resolve -> {status}: {payload[:300]!r}")
        expect(json_body(payload).get("allowed") is True, f"resolve={payload[:300]!r}")

        status, _headers, payload = backend.post(
            "/tools/shell/execute",
            {"arguments": {"command": "echo approved-run"}, "approval_id": approval_id},
        )
        expect(status == 200, f"approved re-run -> {status}: {payload[:300]!r}")
        result = json_body(payload)
        expect(result.get("success") is True, f"run={result}")
        expect("approved-run" in (result.get("output") or {}).get("stdout", ""), f"output={result.get('output')}")
        return f"approval {approval_id}: 409 -> pending -> approved -> executed"

    checks.run("approval flow: request, resolve, execute", approval_flow)

    def settings_persist():
        status, _headers, payload = backend.post("/models/default", {"provider": "mock-2"})
        expect(status == 200, f"models/default -> {status}: {payload[:300]!r}")
        body = json_body(payload)
        expect(body.get("persisted") is True, f"not persisted: {body}")
        expect("default: mock-2" in backend.config.read_text(encoding="utf-8"), "leo.yaml was not rewritten")
        return f"default={body['default_provider']} persisted={body['persisted']}"

    checks.run("settings persistence: POST /models/default writes leo.yaml", settings_persist)

    backend.restart()

    def settings_after_restart():
        payload = json_body(expect_status(backend.get("/health"), 200, "GET /health"))
        expect(payload.get("default_provider") == "mock-2", f"default after restart={payload.get('default_provider')}")
        with SseStream(backend.base, "/chat/stream", token=None, body={"message": "after restart"}) as stream:
            events = read_stream_events(stream)
        finished = next((event for event in events if event.get("type") == "message.finished"), {})
        expect(finished.get("provider") == "mock-2", f"turn used provider {finished.get('provider')!r}, expected mock-2")
        return "default provider mock-2 survived the restart and served the next turn"

    checks.run("settings persistence: default provider survives restart", settings_after_restart)

    def memory_after_restart():
        status, _headers, payload = backend.get("/memory/search?q=zebra-42")
        expect(status == 200, f"search -> {status}")
        expect(json_body(payload)["results"], "memory disappeared after restart")
        return f"memory {state.get('memory_id')} still searchable"

    checks.run("memory persistence: fact survives restart", memory_after_restart)


def run_backup_restore(checks: Checks, backend: Backend, state: dict) -> None:
    backend.stop()

    def backup_restore():
        expect(backend.db_path.is_file(), f"no database at {backend.db_path}")
        before = table_counts(backend.db_path)
        expect(integrity_ok(backend.db_path), "live database failed integrity_check before backup")

        result = backend.cli("backup")
        expect(result.returncode == 0, f"backup failed: {result.stderr or result.stdout}")
        match = re.search(r"backup written: (.+)", result.stdout)
        expect(match is not None, f"no backup path in {result.stdout!r}")
        backup_file = Path(match.group(1).strip())
        expect(backup_file.is_file(), f"backup file missing: {backup_file}")
        expect(integrity_ok(backup_file), "backup failed integrity_check")

        # Diverge the live database, then restore the snapshot over it.
        connection = sqlite3.connect(backend.db_path)
        try:
            connection.execute(
                "INSERT INTO conversations(id, channel, subject, created_at, updated_at) "
                "VALUES('conv-qa-restore', 'api', 'qa', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
            )
            connection.commit()
        finally:
            connection.close()
        expect(table_counts(backend.db_path)["conversations"] == before["conversations"] + 1, "mutation failed")

        result = backend.cli("restore", str(backup_file), "--force")
        expect(result.returncode == 0, f"restore failed: {result.stderr or result.stdout}")
        expect("integrity: ok" in result.stdout, f"restore output={result.stdout!r}")
        expect(integrity_ok(backend.db_path), "restored database failed integrity_check")
        after = table_counts(backend.db_path)
        expect(after == before, f"row counts differ after restore: before={before} after={after}")
        summary = {name: after.get(name, 0) for name in ("conversations", "messages", "memory_items")}
        return f"backup {backup_file.name} restored; row counts match ({summary})"

    checks.run("backup + restore: integrity and row counts", backup_restore)

    backend.start()

    def memory_after_restore():
        status, _headers, payload = backend.get("/memory/search?q=zebra-42")
        expect(status == 200, f"search -> {status}")
        expect(json_body(payload)["results"], "memory missing after restore")
        return "restored database serves the memory again"

    checks.run("backup + restore: backend serves the restored data", memory_after_restore)
    backend.stop()


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--exe", type=Path, required=True, help="installed/frozen leo-backend executable")
    parser.add_argument("--work-dir", type=Path, default=None)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--md-out", type=Path, default=None)
    parser.add_argument("--keep", action="store_true", help="keep the work directory")
    args = parser.parse_args()

    exe = args.exe.resolve()
    if not exe.is_file():
        raise SystemExit(f"backend executable not found: {exe}")
    base_work = args.work_dir or Path(tempfile.gettempdir())
    base_work.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="leo-qa-backend-", dir=base_work))

    checks = Checks()
    state: dict = {}
    backend = Backend(exe, work)
    started = time.monotonic()
    try:
        checks.run("execute: installed backend binary", lambda: f"{exe} ({exe.stat().st_size} bytes)")
        run_offline_first_launch(checks, backend, state)
        run_mock_scenarios(checks, backend, state)
        run_backup_restore(checks, backend, state)
    except Exception as exc:  # noqa: BLE001 - a crashed phase still needs an evidence report
        checks.run("QA aborted", lambda: (_ for _ in ()).throw(exc))
    finally:
        backend.stop()
    platform, arch = platform_tag()
    notes = []
    if not checks.ok:
        notes.append("backend log:\n" + tail(backend.log_path, 120))
    payload = write_reports(
        checks,
        kind="functional",
        platform=platform,
        arch=arch,
        json_out=args.json_out,
        md_out=args.md_out,
        extra={"exe": str(exe), "seconds": round(time.monotonic() - started, 2)},
        notes=notes,
    )
    if args.keep or not checks.ok:
        print(f"[qa] work dir kept: {work}", file=sys.stderr)
    else:
        shutil.rmtree(work, ignore_errors=True)
    print(f"[qa] functional QA {'PASS' if payload['ok'] else 'FAIL'} ({checks.summary()})")
    return 0 if checks.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
