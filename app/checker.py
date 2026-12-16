import asyncio
import time
from urllib.parse import urljoin

import httpx

from .config import settings
from .security import UnsafeTargetUrlError, is_restricted_ip, validate_target_url

MAX_REDIRECTS = 5


def _verify_connected_peer(resp: httpx.Response, allow_private: bool) -> None:
    if allow_private:
        return
    stream = resp.extensions.get("network_stream")
    if stream is None or not hasattr(stream, "get_extra_info"):
        return
    server_addr = stream.get_extra_info("server_addr")
    if isinstance(server_addr, tuple) and server_addr:
        peer_ip = str(server_addr[0])
        try:
            if is_restricted_ip(peer_ip):
                raise UnsafeTargetUrlError(
                    f"Connected peer IP '{peer_ip}' is in a restricted address range"
                )
        except ValueError as exc:
            if isinstance(exc, UnsafeTargetUrlError):
                raise


async def probe(
    url: str,
    timeout_ms: int,
    client: httpx.AsyncClient | None = None,
    allow_private: bool | None = None,
) -> dict:
    timeout = timeout_ms / 1000.0
    effective_allow_private = (
        settings.allow_private_targets if allow_private is None else allow_private
    )
    owns_client = client is None
    active_client = client or httpx.AsyncClient()
    start = time.perf_counter()

    try:
        current_url = url
        resp: httpx.Response | None = None

        for _ in range(MAX_REDIRECTS + 1):
            await asyncio.to_thread(
                validate_target_url,
                current_url,
                effective_allow_private,
                True,
            )
            resp = await active_client.get(
                current_url,
                follow_redirects=False,
                timeout=timeout,
            )
            _verify_connected_peer(resp, effective_allow_private)

            if resp.is_redirect and "location" in resp.headers:
                current_url = urljoin(str(resp.url), resp.headers["location"])
                continue
            break
        else:
            raise httpx.TooManyRedirects(f"Exceeded {MAX_REDIRECTS} redirects")

        assert resp is not None
        latency_ms = int((time.perf_counter() - start) * 1000)
        ok = 200 <= resp.status_code < 300
        error = None if ok else f"HTTP {resp.status_code}"

        return {
            "ok": ok,
            "status_code": resp.status_code,
            "latency_ms": latency_ms,
            "error": error,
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
