import logging
import time

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from .config import settings
from .db import get_db
from .metrics import (
    HTTP_REQUEST_DURATION_SECONDS,
    HTTP_REQUESTS_IN_PROGRESS,
    HTTP_REQUESTS_TOTAL,
    UPTIME_CACHE_HITS_TOTAL,
    UPTIME_CACHE_MISSES_TOTAL,
    UPTIME_STATUS_FALLBACK_DB_TOTAL,
    UPTIME_TARGETS_ENABLED,
    UPTIME_TARGETS_TOTAL,
)
from .models import Check, Target
from .redis_cache import cache_evict_target, cache_get_last, get_redis_master
from .schemas import LastStatus, TargetCreate, TargetOut, TargetUpdate
from .security import UnsafeTargetUrlError, require_api_key, validate_target_url

app = FastAPI(title="Uptime Monitor")
logger = logging.getLogger(__name__)


def normalize_path(path: str) -> str:
    if path.startswith("/targets/"):
        return "/targets/{target_id}"
    if path.startswith("/status/"):
        return "/status/{target_id}"
    if path.startswith("/history/"):
        return "/history/{target_id}"
    return path


def refresh_target_metrics(db: Session) -> None:
    total = db.execute(select(func.count()).select_from(Target)).scalar_one()
    enabled = db.execute(
        select(func.count()).select_from(Target).where(Target.enabled.is_(True))
    ).scalar_one()

    UPTIME_TARGETS_TOTAL.set(total)
    UPTIME_TARGETS_ENABLED.set(enabled)


def safe_get_redis_master():
    try:
        return get_redis_master()
    except Exception:
        logger.warning(
            "failed to connect to Redis Sentinel; falling back to database",
            exc_info=True,
        )
        return None


def load_cached_last_status(r, target_id: int, expected_version: int):
    if r is None:
        return None
    try:
        cached = cache_get_last(r, target_id)
    except Exception:
        logger.warning(
            "cache lookup failed for target_id=%s; falling back to database",
            target_id,
            exc_info=True,
        )
        return None

    if not cached:
        return None
    if cached.get("config_version", 1) != expected_version:
        return None
    return cached


def _cached_to_last_status(cached: dict) -> LastStatus:
    return LastStatus(
        target_id=cached["target_id"],
        ts=cached["ts"],
        ok=cached["ok"],
        status_code=cached.get("status_code"),
        latency_ms=cached.get("latency_ms"),
        error=cached.get("error"),
    )


def safe_evict_target_cache(target_id: int) -> None:
    r = safe_get_redis_master()
    if r is None:
        return
    try:
        cache_evict_target(r, target_id)
    except Exception:
        logger.warning(
            "failed to evict cache for target_id=%s",
            target_id,
            exc_info=True,
        )


@app.middleware("http")
async def prometheus_middleware(request: Request, call_next):
    path = normalize_path(request.url.path)
    method = request.method

    if path == "/metrics":
        return await call_next(request)

    HTTP_REQUESTS_IN_PROGRESS.labels(method=method, path=path).inc()
    started = time.perf_counter()
    status_code = 500

    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        duration = time.perf_counter() - started
        HTTP_REQUEST_DURATION_SECONDS.labels(method=method, path=path).observe(duration)
        HTTP_REQUESTS_TOTAL.labels(
            method=method,
            path=path,
            status_code=str(status_code),
        ).inc()
        HTTP_REQUESTS_IN_PROGRESS.labels(method=method, path=path).dec()


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/health")
def health():
    return {"ok": True}


def _validate_url_or_400(url: str) -> None:
    try:
        validate_target_url(
            url,
            allow_private=settings.allow_private_targets,
            resolve_dns=True,
        )
    except UnsafeTargetUrlError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/targets", response_model=TargetOut, dependencies=[Depends(require_api_key)])
def create_target(data: TargetCreate, db: Session = Depends(get_db)):
    url_str = str(data.url)
    _validate_url_or_400(url_str)
    t = Target(
        name=data.name,
        url=url_str,
        interval_sec=data.interval_sec,
        timeout_ms=data.timeout_ms,
        enabled=data.enabled,
        config_version=1,
    )
    db.add(t)
    db.commit()
    db.refresh(t)
    refresh_target_metrics(db)
    return t


@app.get("/targets", response_model=list[TargetOut], dependencies=[Depends(require_api_key)])
def list_targets(db: Session = Depends(get_db)):
    refresh_target_metrics(db)
    return db.execute(select(Target).order_by(Target.id)).scalars().all()


@app.patch("/targets/{target_id}", response_model=TargetOut, dependencies=[Depends(require_api_key)])
def update_target(target_id: int, data: TargetUpdate, db: Session = Depends(get_db)):
    t = db.get(Target, target_id)
    if not t:
        raise HTTPException(status_code=404, detail="target not found")

    updates = data.model_dump(exclude_unset=True)
    if "url" in updates and updates["url"] is not None:
        _validate_url_or_400(str(updates["url"]))

    should_evict = False
    url_changed = False
    for k, v in updates.items():
        new_val = str(v) if k == "url" and v is not None else v
        if k == "url" and t.url != new_val:
            url_changed = True
            should_evict = True
        elif k == "enabled" and t.enabled != new_val:
            should_evict = True
        setattr(t, k, new_val)

    if url_changed:
        t.config_version = (t.config_version or 1) + 1

    db.commit()
    db.refresh(t)
    if should_evict:
        safe_evict_target_cache(target_id)
    refresh_target_metrics(db)
    return t


@app.delete("/targets/{target_id}", dependencies=[Depends(require_api_key)])
def delete_target(target_id: int, db: Session = Depends(get_db)):
    t = db.get(Target, target_id)
    if not t:
        raise HTTPException(status_code=404, detail="target not found")

    db.delete(t)
    db.commit()
    safe_evict_target_cache(target_id)
    refresh_target_metrics(db)
    return {"deleted": True}


@app.get("/status", response_model=list[LastStatus])
def status_all(db: Session = Depends(get_db)):
    r = safe_get_redis_master()
    targets = db.execute(
        select(Target.id, Target.config_version)
        .where(Target.enabled.is_(True))
        .order_by(Target.id)
    ).all()

    out: list[LastStatus] = []
    for tid, cfg_ver in targets:
        cached = load_cached_last_status(r, tid, cfg_ver)
        if cached:
            UPTIME_CACHE_HITS_TOTAL.inc()
            out.append(_cached_to_last_status(cached))
            continue

        UPTIME_CACHE_MISSES_TOTAL.inc()
        UPTIME_STATUS_FALLBACK_DB_TOTAL.inc()

        row = (
            db.execute(
                select(Check)
                .where(
                    Check.target_id == tid,
                    Check.config_version == cfg_ver,
                )
                .order_by(desc(Check.ts))
                .limit(1)
            )
            .scalars()
            .first()
        )

        if row:
            out.append(
                LastStatus(
                    target_id=tid,
                    ts=row.ts,
                    ok=row.ok,
                    status_code=row.status_code,
                    latency_ms=row.latency_ms,
                    error=row.error,
                )
            )

    return out


@app.get("/status/{target_id}", response_model=LastStatus)
def status_one(target_id: int, db: Session = Depends(get_db)):
    target = db.get(Target, target_id)
    if not target:
        raise HTTPException(status_code=404, detail="target not found")

    r = safe_get_redis_master()
    cached = load_cached_last_status(r, target_id, target.config_version)

    if cached:
        UPTIME_CACHE_HITS_TOTAL.inc()
        return _cached_to_last_status(cached)

    UPTIME_CACHE_MISSES_TOTAL.inc()
    UPTIME_STATUS_FALLBACK_DB_TOTAL.inc()

    row = (
        db.execute(
            select(Check)
            .where(
                Check.target_id == target_id,
                Check.config_version == target.config_version,
            )
            .order_by(desc(Check.ts))
            .limit(1)
        )
        .scalars()
        .first()
    )

    if not row:
        raise HTTPException(status_code=404, detail="no checks yet")

    return LastStatus(
        target_id=target_id,
        ts=row.ts,
        ok=row.ok,
        status_code=row.status_code,
        latency_ms=row.latency_ms,
        error=row.error,
    )


@app.get("/history/{target_id}")
def history(target_id: int, limit: int = 100, db: Session = Depends(get_db)):
    limit = max(1, min(limit, 1000))
    rows = db.execute(
        select(Check).where(Check.target_id == target_id).order_by(desc(Check.ts)).limit(limit)
    ).scalars().all()

    return [
        {
            "id": c.id,
            "ts": c.ts,
            "ok": c.ok,
            "status_code": c.status_code,
            "latency_ms": c.latency_ms,
            "error": c.error,
        }
        for c in rows
    ]
