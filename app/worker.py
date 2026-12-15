import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import time

import httpx
from prometheus_client import start_http_server
from sqlalchemy import func, select

from .checker import probe
from .config import settings
from .db import SessionLocal
from .metrics import (
    UPTIME_CACHE_UPDATES_TOTAL,
    UPTIME_CHECK_DURATION_SECONDS,
    UPTIME_CHECKS_TOTAL,
    UPTIME_FAILCOUNT_INCREMENTS_TOTAL,
    UPTIME_FAILCOUNT_RESETS_TOTAL,
    UPTIME_TARGETS_ENABLED,
    UPTIME_WORKER_CYCLE_DURATION_SECONDS,
    UPTIME_WORKER_DB_ERRORS_TOTAL,
    UPTIME_WORKER_REDIS_ERRORS_TOTAL,
    UPTIME_WORKER_TARGETS_PER_CYCLE,
)
from .models import Check, Target
from .redis_cache import (
    cache_set_last,
    failcount_inc,
    failcount_reset,
    get_redis_master,
)


@dataclass(frozen=True)
class DueTarget:
    id: int
    url: str
    config_version: int
    interval_sec: int
    timeout_ms: int


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def load_due_targets(now: datetime | None = None) -> list[DueTarget]:
    """Return enabled targets whose interval_sec has elapsed under their current config_version."""
    current = now or utcnow()
    db = SessionLocal()
    try:
        rows = db.execute(
            select(Target, func.max(Check.ts))
            .outerjoin(
                Check,
                (Check.target_id == Target.id)
                & (Check.config_version == Target.config_version),
            )
            .where(Target.enabled.is_(True))
            .group_by(Target.id)
            .order_by(Target.id)
        ).all()

        UPTIME_TARGETS_ENABLED.set(len(rows))

        due: list[DueTarget] = []
        for target, last_ts in rows:
            if last_ts is not None:
                if last_ts.tzinfo is None:
                    last_ts = last_ts.replace(tzinfo=timezone.utc)
                elapsed = (current - last_ts).total_seconds()
                if elapsed < target.interval_sec:
                    continue

            due.append(
                DueTarget(
                    id=target.id,
                    url=target.url,
                    config_version=target.config_version,
                    interval_sec=target.interval_sec,
                    timeout_ms=target.timeout_ms,
                )
            )

        UPTIME_WORKER_TARGETS_PER_CYCLE.set(len(due))
        return due
    except Exception:
        UPTIME_WORKER_DB_ERRORS_TOTAL.inc()
        return []
    finally:
        db.close()


def persist_check_result(due_target: DueTarget, result: dict) -> None:
    """
    Save a probe result tagged with due_target.config_version, and update Redis
    only if the target is still enabled and its configuration version has not changed.
    """
    db = SessionLocal()
    try:
        t = db.get(Target, due_target.id)
        if t is None:
            return
        is_current_active_config = (
            t.enabled and t.config_version == due_target.config_version
        )

        c = Check(
            target_id=due_target.id,
            config_version=due_target.config_version,
            ok=result["ok"],
            status_code=result["status_code"],
            latency_ms=result["latency_ms"],
            error=result["error"],
        )
        db.add(c)
        db.commit()
        db.refresh(c)
        check_ts = c.ts
    except Exception:
        db.rollback()
        UPTIME_WORKER_DB_ERRORS_TOTAL.inc()
        return
    finally:
        db.close()

    if not is_current_active_config:
        return

    payload = {
        "target_id": due_target.id,
        "config_version": due_target.config_version,
        "ts": check_ts.isoformat(),
        "ok": result["ok"],
        "status_code": result["status_code"],
        "latency_ms": result["latency_ms"],
        "error": result["error"],
    }

    try:
        r = get_redis_master()
        cache_set_last(r, due_target.id, payload)
        UPTIME_CACHE_UPDATES_TOTAL.inc()

        if result["ok"]:
            failcount_reset(r, due_target.id)
            UPTIME_FAILCOUNT_RESETS_TOTAL.inc()
        else:
            failcount_inc(r, due_target.id)
            UPTIME_FAILCOUNT_INCREMENTS_TOTAL.inc()
    except Exception:
        UPTIME_WORKER_REDIS_ERRORS_TOTAL.inc()


async def _execute_target_check(
    t: DueTarget,
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
) -> None:
    async with sem:
        try:
            result = await probe(t.url, t.timeout_ms, client=client)
        except Exception:
            UPTIME_CHECKS_TOTAL.labels(result="failure").inc()
            return

    UPTIME_CHECK_DURATION_SECONDS.observe((result["latency_ms"] or 0) / 1000.0)
    if result["ok"]:
        UPTIME_CHECKS_TOTAL.labels(result="success").inc()
    else:
        UPTIME_CHECKS_TOTAL.labels(result="failure").inc()

    await asyncio.to_thread(persist_check_result, t, result)


class ProbeScheduler:
    """
    Non-blocking scheduler that dispatches due targets independently as background tasks
    with bounded concurrency and per-target in-flight deduplication.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        max_concurrency: int | None = None,
    ) -> None:
        self._client = client
        concurrency = max_concurrency or settings.worker_max_concurrency
        self._sem = asyncio.Semaphore(max(1, concurrency))
        self._in_flight: set[int] = set()
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def in_flight_count(self) -> int:
        return len(self._in_flight)

    async def tick(self, now: datetime | None = None) -> int:
        due_targets = await asyncio.to_thread(load_due_targets, now)
        scheduled = 0
        for target in due_targets:
            if target.id in self._in_flight:
                continue
            self._in_flight.add(target.id)
            task = asyncio.create_task(self._run_target(target))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            scheduled += 1
        return scheduled

    async def _run_target(self, target: DueTarget) -> None:
        try:
            await _execute_target_check(target, self._client, self._sem)
        finally:
            self._in_flight.discard(target.id)

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)


async def run_once(
    client: httpx.AsyncClient | None = None,
    now: datetime | None = None,
) -> int:
    owns_client = client is None
    active_client = client or httpx.AsyncClient()
    scheduler = ProbeScheduler(client=active_client)
    try:
        scheduled = await scheduler.tick(now=now)
        await scheduler.drain()
        return scheduled
    finally:
        if owns_client:
            await active_client.aclose()


async def loop() -> None:
    async with httpx.AsyncClient() as client:
        scheduler = ProbeScheduler(client=client)
        try:
            while True:
                started = time.perf_counter()
                await scheduler.tick()
                elapsed = time.perf_counter() - started
                UPTIME_WORKER_CYCLE_DURATION_SECONDS.observe(elapsed)
                await asyncio.sleep(max(0.0, settings.worker_tick_sec - elapsed))
        finally:
            await scheduler.drain()


def main() -> None:
    start_http_server(9101)
    asyncio.run(loop())


if __name__ == "__main__":
    main()
