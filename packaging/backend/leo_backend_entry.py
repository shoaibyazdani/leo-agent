"""Frozen entry point for the LEO desktop backend.

The desktop shell launches the bundled executable exactly like the source CLI::

    leo-backend serve --host 127.0.0.1 --port <port>

so this module deliberately does nothing but hand over to the real Typer app.
``LEO_API_TOKEN`` and ``LEO_HOME`` are read by the same code paths as
``python -m leo.interfaces.cli``; the bundle adds no environment handling of
its own.

Importing :mod:`leo.interfaces.api` up front matters in a frozen build:
``leo serve`` starts uvicorn with the import string ``leo.interfaces.api:api``,
which PyInstaller's static analysis cannot see. Importing it here keeps the
module in the bundle and already in ``sys.modules`` when uvicorn resolves it.
"""

from __future__ import annotations

import multiprocessing

from leo.interfaces import api as _api  # noqa: F401 - collected for uvicorn's import string
from leo.interfaces.cli import cli


def main() -> None:
    # Harmless on POSIX; required if a bundled dependency ever spawns a
    # multiprocessing child on Windows.
    multiprocessing.freeze_support()
    cli()


if __name__ == "__main__":
    main()
