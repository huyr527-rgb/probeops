import time

import httpx


async def probe(
    url: str,
    timeout_ms: int,
    client: httpx.AsyncClient | None = None,
) -> dict:
    timeout = timeout_ms / 1000.0
    owns_client = client is None
    active_client = client or httpx.AsyncClient(follow_redirects=True)
    start = time.perf_counter()

    try:
        resp = await active_client.get(
            url,
            follow_redirects=True,
            timeout=timeout,
        )

        latency_ms = int((time.perf_counter() - start) * 1000)
        ok = 200 <= resp.status_code < 500

        return {
            "ok": ok,
            "status_code": resp.status_code,
            "latency_ms": latency_ms,
            "error": None,
        }

    except Exception as e:
        latency_ms = int((time.perf_counter() - start) * 1000)

        return {
            "ok": False,
            "status_code": None,
            "latency_ms": latency_ms,
            "error": f"{type(e).__name__}: {e!s}",
        }
    finally:
        if owns_client:
            await active_client.aclose()
