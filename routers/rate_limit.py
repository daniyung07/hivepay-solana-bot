"""
routers/rate_limit.py
Thread-safe in-memory sliding-window rate limiter for auth and OTP endpoints.
"""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from typing import Deque, Dict, Tuple

from fastapi import HTTPException, Request


class SlidingWindowRateLimiter:
    """Thread-safe sliding-window counter keyed by arbitrary string buckets."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: Dict[str, Deque[float]] = {}

    def check(self, key: str, limit: int, window_seconds: int) -> Tuple[bool, int]:
        """
        Record a hit for `key` if under `limit` within `window_seconds`.
        Returns (allowed, retry_after_seconds).
        """
        now = time.monotonic()
        cutoff = now - float(window_seconds)
        with self._lock:
            q = self._buckets.get(key)
            if q is None:
                q = deque()
                self._buckets[key] = q
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= limit:
                oldest = q[0]
                retry_after = max(1, int(round((oldest + float(window_seconds)) - now)))
                return False, retry_after
            q.append(now)
            if len(self._buckets) > 4096:
                stale_keys = [k for k, dq in self._buckets.items() if not dq or dq[-1] <= cutoff]
                for sk in stale_keys[:1024]:
                    self._buckets.pop(sk, None)
            return True, 0

    def reset(self) -> None:
        """Clear all rate-limit buckets (for isolated test suites)."""
        with self._lock:
            self._buckets.clear()


rate_limiter = SlidingWindowRateLimiter()


def get_client_ip(request: Request) -> str:
    peer = (request.client.host if request.client else "unknown").strip() or "unknown"
    trusted_raw = os.getenv("TRUSTED_PROXY_IPS", "")
    trusted = {ip.strip() for ip in trusted_raw.split(",") if ip.strip()}
    if peer in trusted:
        forwarded = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        if forwarded:
            return forwarded
    return peer


def enforce_rate_limit(
    request: Request,
    action: str,
    subject: str = "",
    per_subject_limit: int = 10,
    per_ip_limit: int = 40,
    window_seconds: int = 60,
) -> None:
    """Enforce both per-(IP, subject) and per-IP sliding-window limits."""
    ip = get_client_ip(request)
    clean_subj = (subject or "").strip().lower()

    if clean_subj and per_subject_limit > 0:
        ok, retry = rate_limiter.check(
            f"{action}:subj:{ip}:{clean_subj}",
            limit=per_subject_limit,
            window_seconds=window_seconds,
        )
        if not ok:
            raise HTTPException(
                status_code=429,
                detail=f"Too many {action.replace('_', ' ')} attempts. Please wait {retry}s and try again.",
                headers={"Retry-After": str(retry)},
            )

    if per_ip_limit > 0:
        ok_ip, retry_ip = rate_limiter.check(
            f"{action}:ip:{ip}",
            limit=per_ip_limit,
            window_seconds=window_seconds,
        )
        if not ok_ip:
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit exceeded. Please wait {retry_ip}s before retrying.",
                headers={"Retry-After": str(retry_ip)},
            )
