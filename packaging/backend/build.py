#!/usr/bin/env python3
"""Build the frozen LEO desktop backend with PyInstaller.

Contract (shared with the Electron launch lane): the one-folder bundle lands at

    desktop/resources/backend/leo-backend/

with ``leo-backend.exe`` on Windows and ``leo-backend`` on macOS, plus the
``_internal`` support tree. That path is build output, never committed.

The renderer must be built first (``npm ci && npm run build`` inside
``leo/interfaces/desktop``) so ``index.html`` and ``assets/app/*`` exist when
PyInstaller collects them; ``--build-renderer`` does that here too.

Usage::

    python packaging/backend/build.py                  # build the backend
    python packaging/backend/build.py --build-renderer # renderer build first
    python packaging/backend/build.py --clean          # fresh PyInstaller cache
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
RENDERER_DIR = ROOT / "leo" / "interfaces" / "desktop"
OUTPUT_ROOT = ROOT / "desktop" / "resources" / "backend"
SPEC = HERE / "leo-backend.spec"
WORKPATH = HERE / ".build"
EXE_NAME = "leo-backend.exe" if sys.platform == "win32" else "leo-backend"
REQUIRED_RENDERER_FILES = (
    RENDERER_DIR / "index.html",
    RENDERER_DIR / "assets" / "app" / "main.js",
    RENDERER_DIR / "assets" / "app" / "styles.css",
)


def _run(cmd: list[str], cwd: Path | None = None) -> None:
    print("+", " ".join(str(part) for part in cmd), flush=True)
    subprocess.run(cmd, cwd=cwd, check=True)


def _npm_command() -> list[str]:
    """Resolve npm to something subprocess can actually execute.

    On Windows ``shutil.which("npm")`` returns ``npm.cmd``, a batch shim that
    CreateProcess cannot run without a shell (same class of bug as #326). Run
    npm's JS entry point with Node instead.
    """
    npm = shutil.which("npm")
    if npm is None:
        raise SystemExit("npm not found on PATH; install Node.js to build the renderer")
    if sys.platform == "win32":
        node = shutil.which("node")
        npm_cli = Path(npm).parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
        if node and npm_cli.is_file():
            return [node, str(npm_cli)]
    return [npm]


def build_renderer() -> None:
    npm = _npm_command()
    _run(npm + ["ci"], cwd=RENDERER_DIR)
    _run(npm + ["run", "build"], cwd=RENDERER_DIR)


def check_renderer() -> None:
    missing = [
        str(path.relative_to(ROOT))
        for path in REQUIRED_RENDERER_FILES
        if not path.is_file() or path.stat().st_size == 0
    ]
    if missing:
        raise SystemExit(
            "renderer build missing: " + ", ".join(missing) + "\n"
            "run: cd leo/interfaces/desktop && npm ci && npm run build\n"
            "(or pass --build-renderer)"
        )


def check_toolchain() -> None:
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        raise SystemExit(
            "PyInstaller is not installed in this interpreter.\n"
            "run: pip install -r packaging/backend/requirements-build.txt"
        ) from None


def summarize(bundle_dir: Path) -> None:
    files = [path for path in bundle_dir.rglob("*") if path.is_file()]
    total = sum(path.stat().st_size for path in files)
    print(f"bundle: {bundle_dir.relative_to(ROOT)}")
    print(f"files:  {len(files)}")
    print(f"size:   {total / (1024 * 1024):.1f} MiB")
    internal = bundle_dir / "_internal"
    for required in (
        internal / "leo" / "interfaces" / "desktop" / "index.html",
        internal / "leo" / "interfaces" / "desktop" / "assets" / "app" / "main.js",
        internal / "leo" / "interfaces" / "desktop" / "assets" / "app" / "styles.css",
        internal / "THIRD_PARTY_NOTICES.generated.txt",
        internal / "THIRD_PARTY_NOTICES.md",
        internal / "LICENSE",
    ):
        if not required.is_file():
            raise SystemExit(f"payload missing from bundle: {required.relative_to(bundle_dir)}")
    print("payload: renderer index.html + assets/app/main.js + styles.css present")
    print("payload: LICENSE, NOTICE, THIRD_PARTY_NOTICES(.md + generated) present")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--build-renderer", action="store_true", help="run npm ci && npm run build first")
    parser.add_argument("--clean", action="store_true", help="clear PyInstaller caches before building")
    args = parser.parse_args()

    check_toolchain()
    if args.build_renderer:
        build_renderer()
    check_renderer()

    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
    # Keep the build output out of `git status` without touching desktop/'s
    # committed files: the directory itself is the contract's output path.
    (OUTPUT_ROOT / ".gitignore").write_text("*\n", encoding="utf-8")

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        str(SPEC),
        "--noconfirm",
        "--distpath",
        str(OUTPUT_ROOT),
        "--workpath",
        str(WORKPATH),
    ]
    if args.clean:
        cmd.append("--clean")
    _run(cmd, cwd=ROOT)

    bundle_dir = OUTPUT_ROOT / "leo-backend"
    executable = bundle_dir / EXE_NAME
    if not executable.is_file():
        raise SystemExit(f"build finished without {executable}")
    summarize(bundle_dir)
    print(f"executable: {executable.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
