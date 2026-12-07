"""A Windows install must be able to start: no unconditional POSIX-only import.

Regression (issue 195): `leo/tools/conversation_tools.py` did `import fcntl` at
module scope. `fcntl` does not exist on Windows, and that module is imported
during app startup (commands -> builtins -> tools), so `leo` died with
`ModuleNotFoundError: No module named 'fcntl'` before doing anything.

These tests assert the property the bug violated: importing the module must not
require a POSIX-only stdlib module, and the exports lock must still work with
whichever lock primitive the platform provides.
"""

from __future__ import annotations

import ast
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1] / "leo/tools/conversation_tools.py"


def _toplevel_imports() -> set[str]:
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    return names


def test_fcntl_is_not_a_module_level_import() -> None:
    """An unconditional `import fcntl` is what broke Windows startup."""
    assert "fcntl" not in _toplevel_imports()


def test_msvcrt_is_not_a_module_level_import() -> None:
    """msvcrt is Windows-only; importing it at top level would break POSIX."""
    assert "msvcrt" not in _toplevel_imports()


def test_the_guarded_imports_exist() -> None:
    source = MODULE.read_text(encoding="utf-8")
    assert "import fcntl as _fcntl" in source
    assert "import msvcrt as _msvcrt" in source
    # Each guarded by an ImportError except-branch.
    tree = ast.parse(source)
    guarded = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Try)
        and any(
            isinstance(handler.type, ast.Name) and handler.type.id == "ImportError"
            for handler in node.handlers
        )
    ]
    assert len(guarded) >= 2, "both platform imports must be guarded"


def test_the_export_lock_uses_the_helpers_not_fcntl_directly() -> None:
    source = MODULE.read_text(encoding="utf-8")
    assert "_lock_exclusive(fd)" in source
    assert "_unlock(fd)" in source
    # The lock primitive may only appear inside the two helpers, never in the
    # context manager that used to call it.
    lock_body = source[source.index("def _lock_exclusive"):source.index("def _export_lock")]
    assert "_fcntl.flock(fd" in lock_body
    context_body = source[source.index("def _export_lock"):]
    assert "flock" not in context_body.split("def ", 2)[0]


def test_the_lock_helpers_degrade_instead_of_raising(monkeypatch) -> None:
    """With neither primitive available, the helpers must not raise.

    The caller still holds an in-process RLock, so the documented behaviour is
    single-process serialization rather than a hard failure on an unknown
    platform.
    """
    from leo.tools import conversation_tools

    monkeypatch.setattr(conversation_tools, "_fcntl", None)
    monkeypatch.setattr(conversation_tools, "_msvcrt", None)

    conversation_tools._lock_exclusive(0)
    conversation_tools._unlock(0)


def test_the_posix_path_calls_flock(monkeypatch) -> None:
    from leo.tools import conversation_tools

    calls: list[tuple[int, int]] = []

    class _FakeFcntl:
        LOCK_EX = 1
        LOCK_UN = 2

        @staticmethod
        def flock(fd: int, op: int) -> None:
            calls.append((fd, op))

    monkeypatch.setattr(conversation_tools, "_fcntl", _FakeFcntl)
    monkeypatch.setattr(conversation_tools, "_msvcrt", None)

    conversation_tools._lock_exclusive(7)
    conversation_tools._unlock(7)

    assert calls == [(7, _FakeFcntl.LOCK_EX), (7, _FakeFcntl.LOCK_UN)]


def test_the_windows_path_locks_one_byte_from_the_start(monkeypatch) -> None:
    from leo.tools import conversation_tools

    calls: list[tuple[int, int, int]] = []

    class _FakeMsvcrt:
        LK_LOCK = 1
        LK_UNLCK = 2

        @staticmethod
        def locking(fd: int, mode: int, nbytes: int) -> None:
            calls.append((fd, mode, nbytes))

    monkeypatch.setattr(conversation_tools, "_fcntl", None)
    monkeypatch.setattr(conversation_tools, "_msvcrt", _FakeMsvcrt)

    seeked: list[tuple[int, int, int]] = []
    real_lseek = conversation_tools.os.lseek

    def _lseek(fd: int, pos: int, whence: int) -> int:
        seeked.append((fd, pos, whence))
        return 0

    monkeypatch.setattr(conversation_tools.os, "lseek", _lseek)
    try:
        conversation_tools._lock_exclusive(9)
        conversation_tools._unlock(9)
    finally:
        monkeypatch.setattr(conversation_tools.os, "lseek", real_lseek)

    assert calls == [(9, _FakeMsvcrt.LK_LOCK, 1), (9, _FakeMsvcrt.LK_UNLCK, 1)]
    # msvcrt locks from the current position, so the descriptor is rewound first.
    assert seeked == [(9, 0, 0), (9, 0, 0)]
