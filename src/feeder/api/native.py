"""Native REST API."""

from __future__ import annotations

import logging
from typing import Any

import httpx
import requests
from fastapi import APIRouter, Body, HTTPException, Query, Request
from pydantic import ValidationError

from ..bandcamp import BandcampError
from ..config import Config, masked_dict, update_config
from ..models import entity_id

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["native"])

FEED_NAMES = {
    "artist.updated",
    "music.released",
    "music.preorder_updated",
    "performance.announced",
    "mixtape.track_suggested",
}


def _service(request: Request):
    return request.app.state.service


def _normalise_artist_id(value: str) -> str:
    if value.startswith("bc_artist_"):
        return value
    return entity_id("artist", value)


@router.get("/feeds/{feed_name}")
async def get_feed(
    feed_name: str,
    request: Request,
    after_seq: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=500),
) -> dict[str, Any]:
    if feed_name not in FEED_NAMES:
        raise HTTPException(status_code=404, detail=f"unknown feed: {feed_name}")
    events = _service(request).db.list_events(feed_name, after_seq=after_seq, limit=limit)
    next_seq = events[-1]["seq_id"] if events else after_seq
    return {
        "feed_name": feed_name,
        "events": events,
        "next_after_seq": next_seq,
        "has_more": len(events) == limit,
    }


@router.get("/events")
async def get_all_events(
    request: Request,
    after_seq: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=500),
) -> dict[str, Any]:
    events = _service(request).db.list_all_events(after_seq=after_seq, limit=limit)
    next_seq = events[-1]["seq_id"] if events else after_seq
    return {
        "events": events,
        "next_after_seq": next_seq,
        "has_more": len(events) == limit,
    }


@router.get("/config")
async def get_config(request: Request) -> dict[str, Any]:
    return masked_dict(request.app.state.config)


@router.put("/config")
async def put_config(
    request: Request,
    update: dict[str, Any] = Body(...),
) -> dict[str, Any]:
    current: Config = request.app.state.config
    try:
        new_config = update_config(
            current,
            update,
            path=request.app.state.config_path,
            persist=True,
        )
    except ValidationError as error:
        raise HTTPException(status_code=422, detail=error.errors()) from error
    except (ValueError, TypeError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    request.app.state.config = new_config
    request.app.state.service.config = new_config
    if current.bandcamp.identity_token != new_config.bandcamp.identity_token:
        gateway = getattr(request.app.state, "bandcamp", None)
        setter = getattr(gateway, "set_identity_token", None)
        if callable(setter):
            setter(new_config.bandcamp.identity_token)
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is not None:
        scheduler.service.config = new_config
        for name, job in scheduler.jobs.items():
            if name == "fan_feed":
                job.interval = new_config.sync.fan_feed_interval
            elif name == "library":
                job.interval = new_config.sync.library_interval
            elif name == "preorders":
                job.interval = new_config.sync.preorder_interval
            elif name == "songkick":
                job.interval = new_config.sync.songkick_interval
                job.jitter = new_config.sync.songkick_jitter
    return masked_dict(new_config)


@router.get("/status")
async def status(request: Request) -> dict[str, Any]:
    service = _service(request)
    result = service.status()
    scheduler = getattr(request.app.state, "scheduler", None)
    result["scheduler"] = scheduler.status() if scheduler else None
    result["fake_upstream"] = request.app.state.config.fake_upstream
    result["identity_token_configured"] = bool(
        request.app.state.config.bandcamp.identity_token
    )
    return result


@router.post("/sync/{job_name}")
async def run_sync(job_name: str, request: Request) -> dict[str, Any]:
    service = _service(request)
    scheduler = getattr(request.app.state, "scheduler", None)
    logger.info("manual sync requested: %s", job_name)
    try:
        if job_name == "all":
            return {"job": job_name, "result": await service.sync_all()}
        if job_name == "mixtape":
            return {"job": job_name, "result": await service.generate_mixtape()}
        if job_name not in {"library", "fan_feed", "preorders", "songkick"}:
            raise HTTPException(status_code=404, detail=f"unknown sync job: {job_name}")
        if scheduler is not None:
            return {"job": job_name, "result": await scheduler.run_job(job_name)}
        runners = {
            "library": service.sync_library,
            "fan_feed": service.sync_fan_feed,
            "preorders": service.sync_preorders,
            "songkick": service.sync_performances,
        }
        return {"job": job_name, "result": await runners[job_name]()}
    except BandcampError as error:
        message = str(error)
        logger.warning("sync job %s failed: %s", job_name, message)
        # Missing credentials are a configuration problem, not a gateway fault.
        normalised = message.lower().replace("_", " ")
        if "identity token is required" in normalised:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Bandcamp identity token is required. Set "
                    "bandcamp.identity_token in the Config tab, or enable "
                    "fake_upstream for the offline demo."
                ),
            ) from error
        raise HTTPException(status_code=502, detail=message) from error
    except (httpx.HTTPError, requests.RequestException) as error:
        logger.warning("sync job %s hit an upstream HTTP error: %s", job_name, error)
        raise HTTPException(
            status_code=502,
            detail=f"Upstream request failed: {error}",
        ) from error


@router.get("/blocklist")
async def list_blocklist(request: Request) -> dict[str, Any]:
    service = _service(request)
    artists = []
    for row in service.db.list_library({"blocked"}):
        entity = service.db.get_entity(row["entity_id"])
        metadata = (entity or {}).get("metadata") or {}
        artists.append(
            {
                "entity_id": row["entity_id"],
                "name": metadata.get("name"),
                "synced_at": row["synced_at"],
            }
        )
    return {"artists": artists, "fans": service.db.list_blocked_fans()}


@router.post("/blocklist/artists/{artist_id}")
async def block_artist(
    artist_id: str, request: Request, payload: dict[str, Any] | None = Body(default=None)
) -> dict[str, Any]:
    normalised = _normalise_artist_id(artist_id)
    _service(request).block_artist(normalised, (payload or {}).get("reason"))
    return {"ok": True, "artist_id": normalised}


@router.delete("/blocklist/artists/{artist_id}")
async def unblock_artist(artist_id: str, request: Request) -> dict[str, Any]:
    normalised = _normalise_artist_id(artist_id)
    _service(request).unblock_artist(normalised)
    return {"ok": True, "artist_id": normalised}


@router.post("/blocklist/fans/{fan_id}")
async def block_fan(
    fan_id: str, request: Request, payload: dict[str, Any] | None = Body(default=None)
) -> dict[str, Any]:
    _service(request).db.block_fan(fan_id, (payload or {}).get("reason"))
    return {"ok": True, "fan_id": fan_id}


@router.delete("/blocklist/fans/{fan_id}")
async def unblock_fan(fan_id: str, request: Request) -> dict[str, Any]:
    _service(request).db.unblock_fan(fan_id)
    return {"ok": True, "fan_id": fan_id}
