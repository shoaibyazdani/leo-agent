"""Focused tests for the desktop release QA scripts (stdlib-only helpers)."""

from __future__ import annotations

import http.server
import json
import os
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts" / "desktop-release"
sys.path.insert(0, str(SCRIPTS))

import qa_backend  # noqa: E402
import qa_common  # noqa: E402
import qa_installed  # noqa: E402
import qa_upgrade  # noqa: E402


# --------------------------------------------------------------------------- #
# qa_common
# --------------------------------------------------------------------------- #
def test_checks_continue_after_failure() -> None:
    checks = qa_common.Checks()
    checks.run("fails", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    checks.run("passes", lambda: "fine")
    assert [item.status for item in checks.items] == ["fail", "pass"]
    assert checks.summary() == {"pass": 1, "fail": 1, "skip": 0}
    assert not checks.ok


def test_write_reports_outputs_json_and_markdown(tmp_path: Path) -> None:
    checks = qa_common.Checks()
    checks.run("one", lambda: "detail | with pipe")
    json_out, md_out = tmp_path / "r.json", tmp_path / "r.md"
    payload = qa_common.write_reports(
        checks, kind="functional", platform="mac", arch="x64",
        json_out=json_out, md_out=md_out, extra={"startup_seconds": 1.5},
    )
    assert payload["ok"] is True and payload["summary"]["pass"] == 1
    assert json.loads(json_out.read_text())["checks"][0]["name"] == "one"
    markdown = md_out.read_text()
    assert "| one | pass |" in markdown
    assert "startup_seconds: 1.5" in markdown


def test_sanitized_env_strips_leo_and_python_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LEO_HOME", "/secret")
    monkeypatch.setenv("LEO_API_TOKEN", "token")
    monkeypatch.setenv("PYTHONPATH", "/injected")
    monkeypatch.setenv("KEEP_ME", "yes")
    env = qa_common.sanitized_env({"LEO_HOME": "/qa"})
    assert env["LEO_HOME"] == "/qa"
    assert env["KEEP_ME"] == "yes"
    assert "LEO_API_TOKEN" not in env
    assert "PYTHONPATH" not in env


def test_human_bytes() -> None:
    assert qa_common.human_bytes(512) == "512.0 B"
    assert qa_common.human_bytes(2048) == "2.0 KiB"
    assert qa_common.human_bytes(3 * 1024 * 1024) == "3.0 MiB"


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:  # silence the test server
        pass

    def _answer(self) -> None:
        if self.path == "/ok":
            body, code = b'{"status": "ok"}', 200
        elif self.path == "/stream":
            body, code = b'data: {"type": "run.started"}\n\ndata: {"type": "run.finished", "status": "completed"}\n\n', 200
        else:
            body, code = b'{"detail": "unauthorized"}', 401
        self.send_response(code)
        self.send_header("Content-Type", "text/event-stream" if self.path == "/stream" else "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _answer
    do_POST = _answer


@pytest.fixture()
def local_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_http_returns_error_status_instead_of_raising(local_server: str) -> None:
    status, _headers, payload = qa_common.http(local_server, "/ok")
    assert status == 200 and json.loads(payload) == {"status": "ok"}
    status, _headers, payload = qa_common.http(local_server, "/missing")
    assert status == 401
    assert json.loads(payload)["detail"] == "unauthorized"


def test_sse_stream_parses_events(local_server: str) -> None:
    with qa_common.SseStream(local_server, "/stream", token=None, body={"message": "hi"}) as stream:
        events = list(stream.events())
    assert [event["type"] for event in events] == ["run.started", "run.finished"]
    assert events[-1]["status"] == "completed"


def test_process_commands_includes_descendants() -> None:
    if os.name == "nt":
        pytest.skip("POSIX process-listing test")
    import subprocess
    import time

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        commands = {}
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            commands = qa_installed.process_commands(os.getpid())
            if child.pid in commands:
                break
            time.sleep(0.2)
        assert child.pid in commands, f"child {child.pid} not in process tree"
        assert "time.sleep(30)" in commands[child.pid]
    finally:
        child.terminate()
        child.wait(timeout=30)


# --------------------------------------------------------------------------- #
# qa_installed
# --------------------------------------------------------------------------- #
def test_user_data_dir_uses_electron_app_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert qa_installed.user_data_dir("mac") == tmp_path / "Library" / "Application Support" / "leo-desktop"
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    assert qa_installed.user_data_dir("win") == tmp_path / "roaming" / "leo-desktop"


def test_pid_file_lives_in_managed_backend_home(tmp_path: Path) -> None:
    assert qa_installed.pid_file(tmp_path) == tmp_path / "leo-home" / "desktop-backend.json"


def test_parse_user_data_dir_handles_spaces_and_windows_quotes() -> None:
    assert qa_installed.parse_user_data_dir(
        "--user-data-dir=/Users/me/Library/Application Support/leo-desktop --lang=en"
    ) == Path("/Users/me/Library/Application Support/leo-desktop")
    assert qa_installed.parse_user_data_dir(
        '"C:\\Program Files\\LEO Agent.exe" --user-data-dir="C:\\Users\\me\\AppData\\Roaming\\leo-desktop" --lang=en'
    ) == Path("C:\\Users\\me\\AppData\\Roaming\\leo-desktop")
    assert qa_installed.parse_user_data_dir("--lang=en --disable-gpu") is None


def test_installed_backend_executable_paths(tmp_path: Path) -> None:
    mac = qa_installed.InstalledApp(tmp_path / "x.dmg", "mac", tmp_path)
    mac.app_dir = tmp_path / "LEO Agent.app"
    assert mac.backend_executable() == (
        tmp_path / "LEO Agent.app" / "Contents" / "Resources" / "backend" / "leo-backend" / "leo-backend"
    )
    win = qa_installed.InstalledApp(tmp_path / "x.exe", "win", tmp_path)
    win.app_dir = tmp_path / "LEO Agent"
    assert win.backend_executable() == (
        tmp_path / "LEO Agent" / "resources" / "backend" / "leo-backend" / "leo-backend.exe"
    )


def test_windows_quit_waits_until_the_main_window_accepts_close(monkeypatch, tmp_path: Path) -> None:
    app = qa_installed.InstalledApp(tmp_path / "x.exe", "win", tmp_path)
    app.proc = Mock(pid=501)
    app.proc.poll.return_value = None
    responses = iter(("False", "True"))
    commands = []

    def close_window(command, **kwargs):
        commands.append(command[-1])
        return subprocess.CompletedProcess(command, 0, stdout=next(responses))

    monkeypatch.setattr(qa_installed, "run_checked", close_window)
    app.quit(timeout=2)

    assert len(commands) == 2
    assert all("Get-Process -Id 501" in cmd and ".CloseMainWindow()" in cmd for cmd in commands)
    assert 0 < app.proc.wait.call_args.kwargs["timeout"] < 2


# --------------------------------------------------------------------------- #
# qa_upgrade
# --------------------------------------------------------------------------- #
def test_upgrade_marker_assertion_fails_when_the_conversation_is_missing(tmp_path: Path) -> None:
    db = tmp_path / "leo.db"
    connection = sqlite3.connect(db)
    try:
        connection.execute("CREATE TABLE conversations (id TEXT PRIMARY KEY)")
        connection.commit()
    finally:
        connection.close()

    # Checks.run only fails on an exception, so the marker check must raise.
    with pytest.raises(AssertionError, match=qa_upgrade.MARKER_ID):
        qa_upgrade.assert_marker(db, "upgrade")

    connection = sqlite3.connect(db)
    try:
        connection.execute("INSERT INTO conversations(id) VALUES(?)", (qa_upgrade.MARKER_ID,))
        connection.commit()
    finally:
        connection.close()
    assert qa_upgrade.MARKER_ID in qa_upgrade.assert_marker(db, "upgrade")


def test_upgrade_require_records_a_missing_launch_value_instead_of_keyerror() -> None:
    with pytest.raises(AssertionError, match="unavailable because the launch failed"):
        qa_upgrade.require({}, "db", "upgraded")
    assert qa_upgrade.require({"db": "/tmp/leo.db"}, "db", "upgraded") == "/tmp/leo.db"


# --------------------------------------------------------------------------- #
# qa_backend
# --------------------------------------------------------------------------- #
def test_table_counts_and_integrity(tmp_path: Path) -> None:
    db = tmp_path / "qa.db"
    connection = sqlite3.connect(db)
    try:
        connection.execute("CREATE TABLE items(id INTEGER PRIMARY KEY)")
        connection.executemany("INSERT INTO items(id) VALUES(?)", [(1,), (2,)])
        connection.commit()
    finally:
        connection.close()
    assert qa_backend.table_counts(db) == {"items": 2}
    assert qa_backend.integrity_ok(db) is True


def test_expect_status_rejects_wrong_code() -> None:
    response = (409, {}, b'{"detail": "approval required"}')
    assert qa_backend.expect_status(response, 409, "execute") == b'{"detail": "approval required"}'
    with pytest.raises(AssertionError, match="expected HTTP 200, got 409"):
        qa_backend.expect_status(response, 200, "execute")
