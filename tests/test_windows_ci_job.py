"""The Windows CI job must be runnable on Windows.

Regression from PR review: the job's test step died with pytest `INTERNALERROR`
before a single test ran —

    AttributeError: module 'signal' has no attribute 'SIGALRM'

`pytest-timeout`'s default signal method needs `SIGALRM`, which Windows does not
have, and `pyproject.toml` sets `timeout = 180`, so the timer was armed for every
test. The job that exists to prove the Windows fix was therefore red while
proving nothing.

These tests pin the two properties so the workflow cannot regress silently.
"""

from __future__ import annotations

from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/tests.yml"


def _workflow() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def _windows_job() -> str:
    """The windows-import job block, from its name to the next job/EOF."""
    text = _workflow()
    start = text.index("  windows-import:")
    rest = text[start:]
    # A job block ends at the next top-level (two-space) job key.
    for marker in ("\n  test:", "\n  windows-import:"):
        if marker in rest[1:]:
            rest = rest[: rest.index(marker, 1)]
    return rest


def test_a_windows_job_exists() -> None:
    assert "windows-import:" in _workflow()
    assert "runs-on: windows-latest" in _windows_job()


def test_the_windows_job_disables_the_signal_timeout_plugin() -> None:
    """pytest-timeout needs SIGALRM there; the plugin must be off."""
    job = _windows_job()
    assert "pytest" in job
    assert "-p no:timeout" in job


def test_the_windows_job_imports_the_chain_that_failed() -> None:
    """`commands -> builtins -> tools` is where `import fcntl` was reached."""
    job = _windows_job()
    assert "leo.tools.conversation_tools" in job
    assert "leo.commands" in job
    assert "leo.core.app" in job


def test_the_windows_job_uses_the_venv_interpreter_explicitly() -> None:
    """A bare `pytest` would resolve to whatever is on PATH on the runner."""
    job = _windows_job()
    assert ".venv\\Scripts\\python.exe" in job
