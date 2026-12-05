"""Operational endpoints: log tailing and service controls."""

from __future__ import annotations

from collections import deque
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

router = APIRouter(prefix="/api/v1", tags=["ops"])


@router.get("/logs")
async def tail_logs(
    request: Request,
    tail: int = Query(default=200, ge=1, le=2000),
    after: int | None = Query(default=None, ge=0),
) -> dict[str, Any]:
    """Return the tail of the service log, or lines after a byte cursor."""
    path = Path(request.app.state.log_path)
    if not path.is_file():
        return {
            "path": str(path),
            "exists": False,
            "lines": [],
            "cursor": 0,
            "size": 0,
            "reset": True,
        }

    try:
        size = path.stat().st_size
    except OSError as error:
        raise HTTPException(status_code=503, detail=f"log file unavailable: {error}") from error

    reset = False
    try:
        if after is None or after > size:
            # Initial load, or the file was rotated/truncated.
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                lines = list(deque(handle, maxlen=tail))
            cursor = size
            reset = True
        else:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                handle.seek(after)
                data = handle.read()
                cursor = handle.tell()
            lines = data.splitlines()
            if len(lines) > tail:
                lines = lines[-tail:]
    except OSError as error:
        raise HTTPException(status_code=503, detail=f"log file unavailable: {error}") from error

    return {
        "path": str(path),
        "exists": True,
        "lines": [line.rstrip("\r\n") for line in lines],
        "cursor": cursor,
        "size": size,
        "reset": reset,
    }


@router.post("/control/restart")
async def restart_app(request: Request) -> dict[str, Any]:
    callback = getattr(request.app.state, "restart_callback", None)
    if callback is None:
        raise HTTPException(
            status_code=501,
            detail=(
                "Restart is only available when Bandcamp Feeder is started with "
                "`python -m feeder` (the container and installer do this)."
            ),
        )
    callback()
    return {"ok": True, "message": "Restart requested"}


@router.post("/control/scheduler/restart")
async def restart_scheduler(request: Request) -> dict[str, Any]:
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is None:
        raise HTTPException(status_code=409, detail="Scheduler is disabled")
    await scheduler.stop()
    scheduler.start()
    return {
        "ok": True,
        "message": "Scheduler restarted",
        "scheduler": scheduler.status(),
    }
