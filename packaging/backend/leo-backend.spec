# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the frozen LEO desktop backend.

Build through ``packaging/backend/build.py`` rather than calling PyInstaller
directly: it checks the renderer build, pins the output path and writes the
build outputs under the shared contract location.

Output (one-folder), per platform:

    desktop/resources/backend/leo-backend/
        leo-backend(.exe)
        _internal/leo/interfaces/desktop/index.html
        _internal/leo/interfaces/desktop/assets/app/{main.js,styles.css}
        _internal/...
"""

from importlib.util import find_spec
import subprocess
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

# ``SPECPATH`` is injected by PyInstaller: the directory holding this spec.
spec_dir = Path(SPECPATH)
entry = spec_dir / "leo_backend_entry.py"
repo_root = spec_dir.parents[1]

# The notices generator lives beside this spec, not in the leo package.
sys.path.insert(0, str(spec_dir))
from leo_backend_notices import write_notices  # noqa: E402

# Renderer payload: only the shell document and the built app assets. The
# renderer checkout also holds build.mjs, test/*.mjs, TS sources and
# package.json; shipping those inside the backend makes the Electron shell's
# test discovery pick them up, so the renderer directory is excluded from the
# generic walk and re-added file by file.
renderer_dir = repo_root / "leo" / "interfaces" / "desktop"

# Every other non-Python file shipped inside the ``leo`` package: the dashboard
# static files, prompt/markdown data, the WhatsApp bridge JS, etc.
# Node_modules, source maps and caches are build noise, not payload.
datas = collect_data_files(
    "leo",
    excludes=[
        "**/node_modules",
        "**/desktop",
        "**/*.map",
        "**/__pycache__",
    ],
)
datas.append((str(renderer_dir / "index.html"), "leo/interfaces/desktop"))
for asset in sorted((renderer_dir / "assets" / "app").glob("*")):
    if asset.suffix == ".map":
        continue
    datas.append((str(asset), "leo/interfaces/desktop/assets/app"))

# Licence material travels with the binary: LEO's own notices plus the
# generated inventory of every bundled third-party distribution.
for notice_name in ("LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.md"):
    notice = repo_root / notice_name
    if notice.is_file():
        datas.append((str(notice), "."))
generated_notices = write_notices(
    spec_dir / ".notices" / "THIRD_PARTY_NOTICES.generated.txt"
)
datas.append((str(generated_notices), "."))

hiddenimports = [
    # uvicorn resolves these dynamically; the import string in `serve` is
    # already covered by importing leo.interfaces.api in the entry module.
    "leo.interfaces.api",
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
]

# LEO discovers these by walking package directories at runtime
# (pkgutil.iter_modules), which PyInstaller cannot follow statically.
for package in ("leo.tools", "leo.agents.specs", "leo.integrations.channels"):
    hiddenimports += collect_submodules(package)

binaries = []
# The Codex CLI ships as a platform wheel with a binary inside; it is optional
# (codex_device imports it lazily) and absent on platforms the marker excludes.
if find_spec("codex_cli_bin") is not None:
    codex_datas, codex_binaries, codex_hidden = collect_all("codex_cli_bin")
    datas += codex_datas
    binaries += codex_binaries
    hiddenimports += codex_hidden

def _linked_libraries(binary: Path) -> list[Path]:
    """Absolute libraries a Mach-O binary loads (otool -L)."""
    output = subprocess.run(
        ["otool", "-L", str(binary)], capture_output=True, text=True, check=True
    ).stdout
    libraries = []
    for line in output.splitlines()[1:]:
        name = line.strip().split(" (compatibility")[0].strip()
        if name:
            libraries.append(Path(name))
    return libraries


def _symbols(binary: Path, *flags: str) -> set[str]:
    output = subprocess.run(
        ["nm", *flags, str(binary)], capture_output=True, text=True
    ).stdout
    return {line.split()[-1] for line in output.splitlines() if line.split()}


def _pin_cryptography_openssl(binaries):
    """Bundle the OpenSSL the cryptography extension was linked against.

    cryptography 51 has no macOS x86_64 wheel, so Intel Macs build it from an
    sdist against the host OpenSSL. The frozen app then holds several
    ``libssl.3.dylib`` candidates with the same basename (the one cryptography
    was linked to and the CPython runtime's own); PyInstaller keeps one, and on
    macos-15-intel the loser broke ``_rust.abi3.so`` with
    ``Symbol not found: _SSL_get0_group_name``. Prefer the exact dylibs named
    by the extension's load commands and fail loudly if they cannot satisfy it.
    """
    if sys.platform != "darwin":
        return binaries
    rust = next(
        (
            Path(src)
            for dest, src, _kind in binaries
            if "cryptography/hazmat/bindings/_rust" in str(dest).replace("\\", "/")
            and Path(dest).suffix in {".so", ".dylib"}
        ),
        None,
    )
    if rust is None or not rust.is_file():
        return binaries

    wanted = {
        library.name: library
        for library in _linked_libraries(rust)
        if library.name.startswith(("libssl.", "libcrypto.")) and library.is_file()
    }
    if not wanted:
        return binaries

    pinned, replaced = [], []
    for dest, src, kind in binaries:
        library = wanted.get(Path(dest).name)
        if library is not None:
            pinned.append((dest, str(library), kind))
            replaced.append(f"{Path(dest).name} <- {library}")
        else:
            pinned.append((dest, src, kind))
    for name, library in sorted(wanted.items()):
        if not any(Path(dest).name == name for dest, _src, _kind in pinned):
            pinned.append((name, str(library), "BINARY"))
            replaced.append(f"{name} <- {library}")

    available = set()
    for library in wanted.values():
        available |= _symbols(library, "-gU")
    required = {
        symbol
        for symbol in _symbols(rust, "-u")
        if symbol.startswith(("_SSL_", "_OPENSSL_"))
    }
    missing = sorted(required - available)
    if missing:
        raise SystemExit(
            "cryptography's OpenSSL libraries are missing symbols: "
            + ", ".join(missing)
            + "\nlinked libraries: "
            + ", ".join(str(library) for library in wanted.values())
        )
    print(f"[spec] pinned OpenSSL for cryptography: {'; '.join(replaced)}")
    return pinned


a = Analysis(
    [str(entry)],
    pathex=[str(spec_dir)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # GUI toolkits and test runners are never used by the headless backend.
    excludes=["tkinter", "pytest", "pydoc"],
    noarchive=False,
    optimize=0,
)

a.binaries = _pin_cryptography_openssl(a.binaries)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="leo-backend",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="leo-backend",
)
