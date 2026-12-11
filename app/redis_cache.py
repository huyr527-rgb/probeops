from datetime import datetime, timezone
import json
import threading

from redis import Redis
from redis.sentinel import Sentinel

from .config import settings

_lock = threading.Lock()
_sentinel_instance: Sentinel | None = None
_master_client: Redis | None = None
_cfg_key: tuple | None = None


def _sentinel_hosts() -> list[tuple[str, int]]:
    parts = [p.strip() for p in settings.redis_sentinel_hosts.split(",") if p.strip()]
    out: list[tuple[str, int]] = []
    for p in parts:
        host, port = p.rsplit(":", 1)
        out.append((host.strip(), int(port)))
    return out


def get_redis_master() -> Redis:
    global _sentinel_instance, _master_client, _cfg_key

    hosts = tuple(_sentinel_hosts())
    password = settings.redis_password or None
    key = (hosts, settings.redis_master_name, settings.redis_db, password)

    with _lock:
        if _sentinel_instance is None or _master_client is None or _cfg_key != key:
            _sentinel_instance = Sentinel(
                list(hosts),
                socket_timeout=0.5,
                socket_connect_timeout=0.3,
                password=password,
                db=settings.redis_db,
            )
            _master_client = _sentinel_instance.master_for(
                settings.redis_master_name,
                socket_timeout=0.5,
                socket_connect_timeout=0.3,
                password=password,
                db=settings.redis_db,
                decode_responses=True,
            )
            _cfg_key = key
        return _master_client


def key_last(target_id: int) -> str:
    return f"target:last:{target_id}"


def key_failcount(target_id: int) -> str:
    return f"target:failcount:{target_id}"


def cache_set_last(r: Redis, target_id: int, payload: dict) -> None:
    r.set(
        key_last(target_id),
        json.dumps(payload, ensure_ascii=False),
        ex=settings.ttl_last_status_sec,
    )


def cache_get_last(r: Redis, target_id: int) -> dict | None:
    raw = r.get(key_last(target_id))
    if not raw:
        return None
    return json.loads(raw)


def cache_evict_target(r: Redis, target_id: int) -> None:
    r.delete(key_last(target_id), key_failcount(target_id))


def failcount_inc(r: Redis, target_id: int) -> int:
    k = key_failcount(target_id)
    n = r.incr(k)
    r.expire(k, settings.ttl_failcount_sec)
    return int(n)


def failcount_reset(r: Redis, target_id: int) -> None:
    r.delete(key_failcount(target_id))


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
