"""Shared-cache fixed-window rate limiting and trusted-proxy client IP extraction."""
import hashlib
import ipaddress
import time
from dataclasses import dataclass
from datetime import datetime, timezone as dt_timezone

from django.conf import settings
from django.core.cache import cache


@dataclass(frozen=True)
class RateLimitStatus:
    allowed: bool
    count: int
    limit: int
    remaining: int
    reset_at: datetime


def _parse_ip(raw):
    if not raw:
        return None
    try:
        return str(ipaddress.ip_address(raw.strip()))
    except ValueError:
        return None


def client_ip(request) -> str:
    """Return the caller's IP address, trusting only the rightmost configured proxy hops."""
    trusted_proxies = max(0, int(getattr(settings, "TRUSTED_PROXY_COUNT", 0)))
    if trusted_proxies > 0:
        forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR", "")
        if forwarded_for:
            parts = [part.strip() for part in forwarded_for.split(",") if part.strip()]
            if len(parts) >= trusted_proxies:
                parsed = _parse_ip(parts[-trusted_proxies])
                if parsed is not None:
                    return parsed
    return _parse_ip(request.META.get("REMOTE_ADDR", "")) or "0.0.0.0"


def _bucket_key(scope: str, identifier: str, window_seconds: int, now: float | None = None):
    ts = time.time() if now is None else now
    window_id = int(ts // window_seconds)
    digest = hashlib.sha256(str(identifier).encode("utf-8")).hexdigest()[:32]
    reset_at = datetime.fromtimestamp((window_id + 1) * window_seconds, tz=dt_timezone.utc)
    return f"rl:{scope}:{digest}:{window_id}", reset_at


def check_limit(scope: str, identifier: str, limit: int, window_seconds: int) -> RateLimitStatus:
    key, reset_at = _bucket_key(scope, identifier, window_seconds)
    count = int(cache.get(key) or 0)
    remaining = max(0, limit - count)
    return RateLimitStatus(allowed=count < limit, count=count, limit=limit, remaining=remaining, reset_at=reset_at)


def record_hit(scope: str, identifier: str, limit: int, window_seconds: int) -> RateLimitStatus:
    key, reset_at = _bucket_key(scope, identifier, window_seconds)
    timeout = window_seconds + 5
    cache.add(key, 0, timeout=timeout)
    try:
        count = int(cache.incr(key))
    except ValueError:
        cache.set(key, 1, timeout=timeout)
        count = 1
    remaining = max(0, limit - count)
    return RateLimitStatus(allowed=count <= limit, count=count, limit=limit, remaining=remaining, reset_at=reset_at)


def clear_limit(scope: str, identifier: str, window_seconds: int) -> None:
    key, _ = _bucket_key(scope, identifier, window_seconds)
    cache.delete(key)
