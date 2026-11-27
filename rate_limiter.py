"""
rate_limiter.py
Thread-safe sliding-window rate limiter for authentication and OTP endpoints.
Default thresholds are read dynamically from AUTH_RATE_LIMIT_MAX (default 30)
and AUTH_RATE_LIMIT_WINDOW (default 60 seconds).
"""

from __future__ import annotations

from collections import deque
import os
import threading
import time
from typing import Deque, Dict, Optional, Tuple

from fastapi import HTTPException, Request


def get_auth_rate_limit_max(default: int = 30) -> int:
    raw = os.getenv("AUTH_RATE_LIMIT_MAX", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return default


def get_auth_rate_limit_window(default: int = 60) -> int:
    raw = os.getenv("AUTH_RATE_LIMIT_WINDOW", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return default


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter."""

    def __init__(
        self,
        max_requests: Optional[int] = None,
        window_seconds: Optional[int] = None,
    ) -> None:
        self._lock = threading.Lock()
        self._buckets: Dict[str, Deque[float]] = {}
        self._default_max = max_requests
        self._default_window = window_seconds

    def _effective_limits(
        self,
        limit: Optional[int],
        window_seconds: Optional[int],
    ) -> Tuple[int, int]:
        eff_limit = (
            max(1, int(limit))
            if limit is not None
            else (self._default_max if self._default_max is not None else get_auth_rate_limit_max())
        )
        eff_window = (
            max(1, int(window_seconds))
            if window_seconds is not None
            else (self._default_window if self._default_window is not None else get_auth_rate_limit_window())
        )
        return eff_limit, eff_window

    def check(
        self,
        key: str,
        limit: Optional[int] = None,
        window_seconds: Optional[int] = None,
    ) -> Tuple[bool, int]:
        """
        Attempt to record one request against `key`.
        Returns (allowed, retry_after_seconds).
        """
        eff_limit, eff_window = self._effective_limits(limit, window_seconds)
        now = time.monotonic()
        cutoff = now - float(eff_window)

        with self._lock:
            q = self._buckets.get(key)
            if q is None:
                q = deque()
                self._buckets[key] = q

            while q and q[0] <= cutoff:
                q.popleft()

            if len(q) >= eff_limit:
                oldest = q[0]
                retry_after = max(1, int(round((oldest + float(eff_window)) - now)))
                return False, retry_after

            q.append(now)

            if len(self._buckets) > 4096:
                stale = [k for k, dq in self._buckets.items() if not dq or dq[-1] <= cutoff]
                for sk in stale[:1024]:
                    self._buckets.pop(sk, None)

            return True, 0

    allow = check

    def remaining(
        self,
        key: str,
        limit: Optional[int] = None,
        window_seconds: Optional[int] = None,
    ) -> int:
        eff_limit, eff_window = self._effective_limits(limit, window_seconds)
        cutoff = time.monotonic() - float(eff_window)
        with self._lock:
            q = self._buckets.get(key)
            if not q:
                return eff_limit
            while q and q[0] <= cutoff:
                q.popleft()
            return max(0, eff_limit - len(q))

    def reset(self, key: Optional[str] = None) -> None:
        """Clear one bucket or all buckets (useful in isolated test suites)."""
        with self._lock:
            if key is None:
                self._buckets.clear()
            else:
                self._buckets.pop(key, None)


auth_rate_limiter = SlidingWindowRateLimiter()
rate_limiter = auth_rate_limiter


def get_client_ip(request: Request) -> str:
    peer = (request.client.host if request.client else "unknown").strip() or "unknown"
    trusted_raw = os.getenv("TRUSTED_PROXY_IPS", "")
    trusted = {ip.strip() for ip in trusted_raw.split(",") if ip.strip()}
    if peer in trusted:
        forwarded = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        if forwarded:
            return forwarded
    return peer


def enforce_auth_rate_limit(
    request: Request,
    action: str,
    subject: str = "",
    limit: Optional[int] = None,
    window_seconds: Optional[int] = None,
) -> None:
    """Enforce sliding-window rate limit for an auth/OTP action, raising HTTP 429 with Retry-After."""
    ip = get_client_ip(request)
    key = f"{action}:{ip}"
    allowed, retry_after = auth_rate_limiter.check(key, limit=limit, window_seconds=window_seconds)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"Too many {action.replace('_', ' ')} attempts. Retry in {retry_after}s.",
            headers={"Retry-After": str(retry_after)},
        )
