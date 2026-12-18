"""Desktop-operator routes for the Electron shell.

Two routes under ``/desktop/operator``:

* ``POST /run``  - run one computer task to completion (or the turn cap) and
  return its events and status.
* ``POST /run/stream`` - the same run as server-sent events, one event per
  line the operator dispatches, so the shell can show the pointer working.

The whole desktop surface stays loopback-only, behind the API's bearer-token
middleware, and a run is a dry run unless the request asks for live *and*
``settings.computer.live_actions`` allows it. A live run also needs a live
gate: its confirmations become ordinary LEO approval cards.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ...computer.cli import DECIDERS, resolve_live
from ...computer.operator_service import OperatorService, OperatorServiceError

router = APIRouter()


class OperatorRunRequest(BaseModel):
    task: str = Field(min_length=1, max_length=4000)
    live: bool = False
    decider: str = "model"
    read_screen: bool = True
    max_turns: int = Field(default=24, ge=1, le=200)


def _app(request: Request) -> Any:
    from ..api import get_app

    return get_app()


def _service(app: Any, req: OperatorRunRequest, request: Request) -> OperatorService:
    decider = req.decider.strip().lower()
    if decider not in DECIDERS:
        raise HTTPException(400, "decider must be model or local")
    principal = str(getattr(request.state, "principal", "local") or "local")
    return OperatorService(
        app,
        actor=principal,
        live=resolve_live(app.settings, req.live),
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
    ``operator.finished`` with the result."""
    service = _service(_app(request), req, request)

    async def generate():
        try:
            async for kind, payload in service.stream(req.task):
                data = json.dumps(
                    {"type": kind, **payload}, default=str, ensure_ascii=False
                )
                yield f"data: {data}\n\n"
        except OperatorServiceError as exc:
            error = json.dumps(
                {"type": "operator.error", "status": exc.status, "detail": str(exc)},
                ensure_ascii=False,
            )
            yield f"data: {error}\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )
