"""Routes for the desktop renderer (LEO Agent).

The router is mounted by the API composition root at ``/desktop``; it carries
no prefix of its own so the mount path stays the only place the URL lives.
Only the known static directory is served: there is no path parameter and no
user-supplied filesystem path anywhere in this module.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

# Absolute, derived from this file so the router works from any cwd.
_DESKTOP_DIR = Path(__file__).resolve().parent
_ASSETS = _DESKTOP_DIR / "assets"
_INDEX = _DESKTOP_DIR / "index.html"

router = APIRouter()


@router.api_route("", methods=["GET", "HEAD"], include_in_schema=False)
async def desktop_index() -> FileResponse:
    """Serve the renderer shell.

    HEAD is accepted as well as GET: the desktop shell probes this route with
    a HEAD request before deciding to load it (falling back to the dashboard
    otherwise), and a GET-only route answers that probe with a 405.

    The HTML references unversioned asset URLs, so it must always be
    revalidated: a stale document must never run against newer modules.
    """
    return FileResponse(_INDEX, headers={"Cache-Control": "no-cache"})


from .operator_routes import router as operator_router

router.include_router(operator_router, prefix="/operator")


if _ASSETS.is_dir():
    # Same guard as api.py's ``_static`` mount: only serve the known directory,
    # and only when it exists (a stripped install may omit assets).
    router.mount("/assets", StaticFiles(directory=_ASSETS), name="desktop-assets")
