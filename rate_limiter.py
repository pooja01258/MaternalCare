"""Thread-safe sliding-window rate limiter for Flask routes and APIs."""

from __future__ import annotations

import functools
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Callable

from flask import g, jsonify, make_response, request


@dataclass(frozen=True)
class RateLimitRule:
    """Rate limit threshold for a route tier."""

    name: str
    max_requests: int
    window_seconds: int


DEFAULT_RULES: dict[str, RateLimitRule] = {
    "read": RateLimitRule(name="read", max_requests=120, window_seconds=60),
    "write": RateLimitRule(name="write", max_requests=30, window_seconds=60),
    "abha": RateLimitRule(name="abha", max_requests=20, window_seconds=60),
    "system": RateLimitRule(name="system", max_requests=10, window_seconds=60),
}


class SlidingWindowRateLimiter:
    """In-memory per-client, per-tier sliding-window rate limiter."""

    def __init__(self, rules: dict[str, RateLimitRule] | None = None) -> None:
        self.rules: dict[str, RateLimitRule] = dict(rules or DEFAULT_RULES)
        self._buckets: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()
        self.total_allowed = 0
        self.total_blocked = 0

    def reset(self) -> None:
        """Clear all recorded request timestamps and counters."""
        with self._lock:
            self._buckets.clear()
            self.total_allowed = 0
            self.total_blocked = 0

    def configure_tier(self, tier: str, max_requests: int, window_seconds: int) -> None:
        """Override a tier rule dynamically (useful for tuning or testing)."""
        with self._lock:
            self.rules[tier] = RateLimitRule(
                name=tier,
                max_requests=max_requests,
                window_seconds=window_seconds,
            )

    def check(self, client_key: str, tier: str, now: float | None = None) -> tuple[bool, dict[str, int]]:
        """
        Check whether a request is allowed under the tier rule.

        Returns (allowed, metadata) where metadata has limit, remaining, reset_seconds, retry_after.
        """
        rule = self.rules.get(tier, self.rules["read"])
        current = time.monotonic() if now is None else now
        cutoff = current - rule.window_seconds
        bucket_key = (client_key, rule.name)

        with self._lock:
            bucket = self._buckets[bucket_key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= rule.max_requests:
                self.total_blocked += 1
                oldest = bucket[0]
                retry_after = max(1, int(rule.window_seconds - (current - oldest)) + 1)
                return False, {
                    "limit": rule.max_requests,
                    "remaining": 0,
                    "reset_seconds": retry_after,
                    "retry_after": retry_after,
                }

            bucket.append(current)
            self.total_allowed += 1
            remaining = max(0, rule.max_requests - len(bucket))
            oldest = bucket[0]
            reset_seconds = max(1, int(rule.window_seconds - (current - oldest)))
            return True, {
                "limit": rule.max_requests,
                "remaining": remaining,
                "reset_seconds": reset_seconds,
                "retry_after": 0,
            }

    def stats(self) -> dict[str, object]:
        """Return current rate-limiter configuration and traffic statistics."""
        with self._lock:
            return {
                "total_allowed": self.total_allowed,
                "total_blocked": self.total_blocked,
                "active_buckets": len(self._buckets),
                "rules": {
                    name: {
                        "max_requests": r.max_requests,
                        "window_seconds": r.window_seconds,
                    }
                    for name, r in self.rules.items()
                },
            }


def get_client_identifier() -> str:
    """Derive a stable per-client key using remote IP (respecting single proxy header if present)."""
    forwarded = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
    return forwarded or request.remote_addr or "127.0.0.1"


def rate_limit(limiter: SlidingWindowRateLimiter, tier: str = "read") -> Callable:
    """Flask route decorator enforcing the specified rate-limit tier."""

    def decorator(view_func: Callable) -> Callable:
        @functools.wraps(view_func)
        def wrapped(*args, **kwargs):
            client_key = get_client_identifier()
            allowed, meta = limiter.check(client_key, tier)
            g.rate_limit_meta = meta

            if not allowed:
                wants_json = (
                    request.path.startswith("/api/")
                    or request.accept_mimetypes.best == "application/json"
                )
                payload = {
                    "error": "rate_limit_exceeded",
                    "message": (
                        f"Rate limit exceeded for '{tier}' tier. "
                        f"Try again in {meta['retry_after']} seconds."
                    ),
                    "tier": tier,
                    **meta,
                }
                if wants_json:
                    resp = make_response(jsonify(payload), 429)
                else:
                    html = (
                        "<!doctype html><html><body style='font-family:sans-serif;padding:2rem;'>"
                        "<h2>429 — Too Many Requests</h2>"
                        f"<p>{payload['message']}</p>"
                        "<p><a href='/'>Return to MaternalCare Home</a></p>"
                        "</body></html>"
                    )
                    resp = make_response(html, 429)

                resp.headers["Retry-After"] = str(meta["retry_after"])
                resp.headers["X-RateLimit-Limit"] = str(meta["limit"])
                resp.headers["X-RateLimit-Remaining"] = "0"
                resp.headers["X-RateLimit-Reset"] = str(meta["reset_seconds"])
                return resp

            resp = make_response(view_func(*args, **kwargs))
            resp.headers["X-RateLimit-Limit"] = str(meta["limit"])
            resp.headers["X-RateLimit-Remaining"] = str(meta["remaining"])
            resp.headers["X-RateLimit-Reset"] = str(meta["reset_seconds"])
            return resp

        return wrapped

    return decorator
