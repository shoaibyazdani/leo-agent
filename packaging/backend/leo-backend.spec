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
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

# ``SPECPATH`` is injected by PyInstaller: the directory holding this spec.
spec_dir = Path(SPECPATH)
entry = spec_dir / "leo_backend_entry.py"

# The notices generator lives beside this spec, not in the leo package.
sys.path.insert(0, str(spec_dir))
from leo_backend_notices import write_notices  # noqa: E402

# Every non-Python file shipped inside the ``leo`` package: the dashboard
# static files, the desktop renderer (index.html + built assets/app/main.js and
# styles.css), prompt/markdown data, the WhatsApp bridge JS, etc. Node_modules,
# renderer TS sources, source maps and caches are build noise, not payload.
datas = collect_data_files(
    "leo",
    excludes=[
        "**/node_modules",
        "**/desktop/src",
        "**/*.map",
        "**/__pycache__",
    ],
)

# Licence material travels with the binary: LEO's own notices plus the
# generated inventory of every bundled third-party distribution.
repo_root = spec_dir.parents[1]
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
