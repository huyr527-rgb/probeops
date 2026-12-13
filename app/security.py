import ipaddress
import secrets
import socket
from urllib.parse import urlparse

from fastapi import Header, HTTPException

from .config import settings


class UnsafeTargetUrlError(ValueError):
    """Raised when a target URL points to a restricted non-global destination."""


def require_api_key(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> None:
    expected = (settings.api_key or "").strip()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="management API is disabled until API_KEY is configured",
        )

    provided = x_api_key
    if not provided and authorization:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() == "bearer" and token.strip():
            provided = token.strip()

    if not provided:
        raise HTTPException(status_code=401, detail="missing API key")

    if not secrets.compare_digest(provided, expected):
        raise HTTPException(status_code=403, detail="invalid API key")


def is_restricted_ip(raw_ip: str) -> bool:
    ip = ipaddress.ip_address(raw_ip.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    return (
        (not ip.is_global)
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_target_url(
    url: str,
    allow_private: bool = False,
    resolve_dns: bool = True,
) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise UnsafeTargetUrlError("Only http and https URLs are allowed")

    if parsed.username or parsed.password:
        raise UnsafeTargetUrlError("Credentials in target URLs are not allowed")

    hostname = parsed.hostname
    if not hostname:
        raise UnsafeTargetUrlError("URL must include a valid hostname")

    if allow_private:
        return

    lowered = hostname.lower().rstrip(".")
    if lowered in ("localhost", "metadata.google.internal") or lowered.endswith(
        (".localhost", ".local", ".internal", ".svc", ".cluster.local")
    ):
        raise UnsafeTargetUrlError(f"Target host '{hostname}' is restricted")

    # Direct IPv4 / IPv6 literal check
    try:
        if is_restricted_ip(hostname):
            raise UnsafeTargetUrlError(
                f"Target IP '{hostname}' is in a restricted address range"
            )
        return
    except ValueError as exc:
        if isinstance(exc, UnsafeTargetUrlError):
            raise

    if not resolve_dns:
        return

    default_port = 443 if parsed.scheme == "https" else 80
    try:
        infos = socket.getaddrinfo(
            hostname,
            parsed.port or default_port,
            proto=socket.IPPROTO_TCP,
        )
    except socket.gaierror:
        return

    for info in infos:
        addr = info[4][0]
        if is_restricted_ip(addr):
            raise UnsafeTargetUrlError(
                f"Target host '{hostname}' resolves to restricted IP '{addr}'"
            )
