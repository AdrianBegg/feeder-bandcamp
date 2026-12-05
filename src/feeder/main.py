"""FastAPI application factory and process lifecycle."""

from __future__ import annotations

import logging
import os
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from .api import native, ops, subsonic
from .bandcamp import BandcampHTTPGateway, SongkickHTTPGateway
from .config import Config, load_config
from .db import Database
from .fakes import build_demo_gateways
from .logging_setup import default_log_path
from .rate_limit import RateLimiter
from .scheduler import Scheduler
from .service import FeederService

logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"


def _exec_restart() -> None:
    """Re-exec this process after the HTTP response has been sent.

    The container's ``unless-stopped`` policy and the local launcher both use
    ``python -m feeder``, so replacing the process is equivalent to a service
    restart and does not depend on a supervisor being reachable from inside
    the container.
    """

    def restart() -> None:
        logger.warning("Restart requested from the management console")
        logging.shutdown()
        os.execv(sys.executable, [sys.executable, "-m", "feeder"])

    threading.Timer(1.0, restart).start()


def create_app(
    *,
    config_path: str | Path | None = None,
    config: Config | None = None,
    db: Database | None = None,
    bandcamp: Any | None = None,
    songkick: Any | None = None,
    scheduler_enabled: bool | None = None,
    restart_callback: Callable[[], None] | None = None,
) -> FastAPI:
    loaded = config or load_config(config_path)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.config = loaded
        app.state.config_path = config_path
        database = db or Database(loaded.database.path)
        if bandcamp is not None:
            gateway = bandcamp
            sk_gateway = songkick
        elif loaded.fake_upstream:
            gateway, sk_gateway = build_demo_gateways()
        else:
            limiter = RateLimiter.from_config(loaded.rate_limit)
            gateway = BandcampHTTPGateway(
                identity_token=loaded.bandcamp.identity_token,
                user_agent=loaded.bandcamp.user_agent,
                limiter=limiter,
            )
            sk_gateway = SongkickHTTPGateway(
                user_agent=loaded.bandcamp.user_agent, limiter=limiter
            )
        if sk_gateway is None:
            raise RuntimeError("a Songkick gateway is required")
        service = FeederService(database, loaded, gateway, sk_gateway)
        enabled = (
            loaded.sync.scheduler_enabled
            if scheduler_enabled is None
            else scheduler_enabled
        )
        scheduler = Scheduler(service) if enabled else None
        app.state.db = database
        app.state.service = service
        app.state.bandcamp = gateway
        app.state.songkick = sk_gateway
        app.state.scheduler = scheduler
        if scheduler is not None:
            scheduler.start()
        try:
            yield
        finally:
            if scheduler is not None:
                await scheduler.stop()
            try:
                await gateway.close()
            except Exception:
                logger.exception("failed to close Bandcamp gateway")
            try:
                await sk_gateway.close()
            except Exception:
                logger.exception("failed to close Songkick gateway")
            database.close()

    app = FastAPI(
        title="Bandcamp Feeder",
        version="0.1.0",
        description=(
            "Self-hosted Bandcamp discovery feeds, mixtape recommendations, "
            "and an OpenSubsonic facade."
        ),
        lifespan=lifespan,
    )
    app.state.log_path = os.environ.get("FEEDER_LOG_PATH") or str(
        default_log_path(loaded.database.path)
    )
    if restart_callback is None and os.environ.get("FEEDER_RESTART_MODE") == "exec":
        restart_callback = _exec_restart
    app.state.restart_callback = restart_callback
    app.include_router(native.router)
    app.include_router(ops.router)
    app.include_router(subsonic.router)
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/", include_in_schema=False)
    async def console() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/console", include_in_schema=False)
    async def console_alias() -> RedirectResponse:
        return RedirectResponse("/")

    @app.get("/healthz", tags=["ops"])
    async def healthz(request: Request) -> dict[str, Any]:
        return {
            "status": "ok",
            "fake_upstream": request.app.state.config.fake_upstream,
        }

    return app


app = create_app()
