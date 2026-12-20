"""Desktop-operator routes for the Electron shell.

Two routes under ``/desktop/operator``:

* ``POST /run``  - run one computer task to completion (or the turn cap) and
  return its events and status.
* ``POST /run/stream`` - the same run as server-sent events, one event per
  line the operator dispatches, so the shell can show the pointer working.

Both are operator surfaces and guarded like the neighbouring mutating routes:
a cross-site browser request is rejected (origin / ``Sec-Fetch-Site``, shared
with the approval routes), and the principal must be ``local`` or
``api-token``. A run is a dry run unless the request asks for live *and*
``settings.computer.live_actions`` allows it -- the service enforces that --
and a live run's confirmations become ordinary LEO approval cards. Only one
run at a time is allowed (409 for a second one).
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ...computer.operator_service import (
    DECIDERS,
    OperatorService,
    OperatorServiceError,
)

router = APIRouter()


class OperatorRunRequest(BaseModel):
    task: str = Field(min_length=1, max_length=4000)
    # Omitted: act (unless the deployment disabled it). false: a dry run.
    live: bool | None = None
    decider: str = "model"
    read_screen: bool = True
    max_turns: int = Field(default=24, ge=1, le=200)


def _app(request: Request) -> Any:
    from ..api import get_app

    return get_app()


def _require_operator_origin(request: Request) -> str:
    """Reject drive-by browsers, then require an operator principal.

    The origin check is the API's own (shared, not copied): any page open in a
    local browser can POST to the loopback bind, and CORS only blocks reading
    the response, not the side effect.
    """
    from ..api import _require_decision_origin

    _require_decision_origin(request)
    principal = str(getattr(request.state, "principal", "") or "")
    if principal not in ("local", "api-token"):
        raise HTTPException(403, "computer operator requires an operator surface")
    return principal


def _service(app: Any, req: OperatorRunRequest, request: Request) -> OperatorService:
    principal = _require_operator_origin(request)
    decider = req.decider.strip().lower()
    if decider not in DECIDERS:
        raise HTTPException(400, "decider must be model or local")
    return OperatorService(
        app,
        # The audit/grant rows name the surface the action came from.
        actor=f"operator:{principal}",
        live=req.live,
        decider_spec=decider,
        read_screen=req.read_screen,
        max_turns=req.max_turns,
    )


@router.post("/run")
async def operator_run(request: Request, req: OperatorRunRequest) -> dict[str, Any]:
    """Run one desktop task and return its result."""
    service = _service(_app(request), req, request)
    try:
        result = await service.run(req.task)
    except OperatorServiceError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    if result.status == "failed":
        raise HTTPException(500, result.summary or "computer run failed")
    return {
        "status": result.status,
        "summary": result.summary,
        "commands": result.commands,
        "turns": result.turns,
        "live": service.live,
        "events": [event.__dict__ for event in result.events],
    }


@router.post("/run/stream")
async def operator_run_stream(
    request: Request, req: OperatorRunRequest
) -> StreamingResponse:
    """The same run as SSE: ``operator.event`` per dispatched line, then
    ``operator.finished`` (or ``operator.error``)."""
    service = _service(_app(request), req, request)

    async def generate():
        async for kind, payload in service.stream(req.task):
            data = json.dumps(
                {"type": kind, **payload}, default=str, ensure_ascii=False
            )
            yield f"data: {data}\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )
