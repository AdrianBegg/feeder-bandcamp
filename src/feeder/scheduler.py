"""Staggered background sync jobs with jitter and observable state."""

from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable

from .models import utcnow
from .service import FeederService

logger = logging.getLogger(__name__)


@dataclass
class JobState:
    name: str
    interval: int
    runner: Callable[[], Awaitable[Any]]
    jitter: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    task: asyncio.Task[None] | None = None
    last_run_at: str | None = None
    last_error: str | None = None
    last_result: Any = None
    runs: int = 0

    @property
    def running(self) -> bool:
        return self.lock.locked()


class Scheduler:
    def __init__(
        self,
        service: FeederService,
        *,
        rng: random.Random | None = None,
    ) -> None:
        self.service = service
        self.rng = rng or random.Random()
        config = service.config.sync
        self.jobs: dict[str, JobState] = {
            "fan_feed": JobState(
                "fan_feed",
                config.fan_feed_interval,
                self._fan_feed,
            ),
            "library": JobState(
                "library",
                config.library_interval,
                service.sync_library,
            ),
            "preorders": JobState(
                "preorders",
                config.preorder_interval,
                service.sync_preorders,
            ),
            "songkick": JobState(
                "songkick",
                config.songkick_interval,
                service.sync_performances,
                jitter=config.songkick_jitter,
            ),
        }
        self._stopping = asyncio.Event()

    async def _fan_feed(self) -> dict[str, Any]:
        feed = await self.service.sync_fan_feed()
        mixtape = await self.service.generate_mixtape()
        return {"fan_feed": feed, "mixtape": mixtape}

    async def run_job(self, name: str) -> Any:
        job = self.jobs.get(name)
        if job is None:
            raise KeyError(f"unknown job: {name}")
        async with job.lock:
            job.last_run_at = utcnow().isoformat()
            job.runs += 1
            try:
                result = await job.runner()
                job.last_result = result
                job.last_error = None
                return result
            except Exception as error:
                job.last_error = repr(error)
                self.service.mark_sync_error(name, error)
                logger.exception("sync job %s failed", name)
                raise

    def _loop(self, job: JobState) -> asyncio.Task[None]:
        async def runner() -> None:
            while not self._stopping.is_set():
                delay = job.interval
                if job.jitter:
                    delay *= 1.0 + self.rng.uniform(0, job.jitter)
                try:
                    await asyncio.wait_for(self._stopping.wait(), timeout=delay)
                    return
                except asyncio.TimeoutError:
                    pass
                try:
                    await self.run_job(job.name)
                except Exception:
                    # Already logged; keep the schedule alive.
                    pass

        job.task = asyncio.create_task(runner(), name=f"feeder-{job.name}")
        return job.task

    def start(self) -> None:
        if any(job.task for job in self.jobs.values()):
            return
        self._stopping.clear()
        for job in self.jobs.values():
            self._loop(job)
        if self.service.config.sync.run_on_startup:
            for name in ("library", "fan_feed", "preorders", "songkick"):
                asyncio.create_task(self._startup_job(name), name=f"feeder-start-{name}")

    async def _startup_job(self, name: str) -> None:
        try:
            await self.run_job(name)
        except Exception:
            pass

    async def stop(self) -> None:
        self._stopping.set()
        tasks = [job.task for job in self.jobs.values() if job.task]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for job in self.jobs.values():
            job.task = None

    def status(self) -> dict[str, Any]:
        return {
            name: {
                "interval": job.interval,
                "jitter": job.jitter,
                "running": job.running,
                "runs": job.runs,
                "last_run_at": job.last_run_at,
                "last_error": job.last_error,
                "last_result": job.last_result,
            }
            for name, job in self.jobs.items()
        }
