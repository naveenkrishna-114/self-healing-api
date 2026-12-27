"""
Controlled local mock API routes for safe, deterministic failure simulation.

All responses explicitly include ``"simulated": true`` so callers and reviewers
can clearly distinguish CONTROLLED SIMULATION from REAL API EXECUTION.
"""

from __future__ import annotations

import threading
import time
import urllib.parse
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any


def _iso_now() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="milliseconds")


class MockFaultRegistry:
    """Thread-safe deterministic counter state for ``/mock/*`` endpoints."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[str, int] = {}

    def reset(self, prefix: str | None = None) -> None:
        with self._lock:
            if prefix is None:
                self._counters.clear()
            else:
                for k in [key for key in self._counters if key.startswith(prefix)]:
                    del self._counters[k]

    def next_count(self, key: str) -> int:
        with self._lock:
            val = self._counters.get(key, 0)
            self._counters[key] = val + 1
            return val


def handle_mock_request(
    registry: MockFaultRegistry,
    method: str,
    raw_path: str,
    headers: dict[str, str],
) -> tuple[int, dict[str, Any], dict[str, str]]:
    """
    Evaluate a ``/mock/*`` request and return ``(status_code, json_body, extra_headers)``.
    """
    parsed = urllib.parse.urlparse(raw_path)
    path = parsed.path
    query = urllib.parse.parse_qs(parsed.query)
    key_suffix = query.get("key", ["default"])[0]

    if path in ("/mock/ok", "/mock/health"):
        return (
            HTTPStatus.OK,
            {
                "simulated": True,
                "endpoint": path,
                "method": method,
                "status": "ok",
                "message": "Controlled healthy mock response.",
                "timestamp": _iso_now(),
            },
            {},
        )

    if path == "/mock/fail-once":
        seen = registry.next_count(f"fail-once:{key_suffix}")
        if seen == 0:
            return (
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "simulated": True,
                    "endpoint": path,
                    "error": "Controlled transient HTTP 503 on first attempt.",
                    "attempt_seen": seen + 1,
                },
                {},
            )
        return (
            HTTPStatus.OK,
            {
                "simulated": True,
                "endpoint": path,
                "status": "recovered",
                "attempt_seen": seen + 1,
                "message": "Recovered on retry after transient 503.",
            },
            {},
        )

    if path == "/mock/503":
        return (
            HTTPStatus.SERVICE_UNAVAILABLE,
            {
                "simulated": True,
                "endpoint": path,
                "error": "Controlled persistent HTTP 503 Service Unavailable.",
            },
            {},
        )

    if path == "/mock/429":
        seen = registry.next_count(f"429:{key_suffix}")
        if seen == 0:
            return (
                HTTPStatus.TOO_MANY_REQUESTS,
                {
                    "simulated": True,
                    "endpoint": path,
                    "error": "Controlled HTTP 429 Too Many Requests.",
                    "attempt_seen": seen + 1,
                },
                {"Retry-After": "1"},
            )
        return (
            HTTPStatus.OK,
            {
                "simulated": True,
                "endpoint": path,
                "status": "recovered_after_rate_limit",
                "attempt_seen": seen + 1,
                "message": "Accepted after honoring Retry-After header.",
            },
            {},
        )

    if path == "/mock/timeout":
        delay_s = 1.4
        try:
            delay_s = max(0.2, min(float(query.get("delay", ["1.4"])[0]), 5.0))
        except ValueError:
            delay_s = 1.4
        time.sleep(delay_s)
        return (
            HTTPStatus.OK,
            {
                "simulated": True,
                "endpoint": path,
                "status": "delayed_response",
                "delay_s": delay_s,
            },
            {},
        )

    if path == "/mock/flaky":
        fail_n = 2
        try:
            fail_n = max(1, min(int(query.get("fail_count", ["2"])[0]), 10))
        except ValueError:
            fail_n = 2
        seen = registry.next_count(f"flaky:{key_suffix}")
        if seen < fail_n:
            return (
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "simulated": True,
                    "endpoint": path,
                    "error": f"Controlled transient outage {seen + 1}/{fail_n}.",
                    "attempt_seen": seen + 1,
                },
                {},
            )
        return (
            HTTPStatus.OK,
            {
                "simulated": True,
                "endpoint": path,
                "status": "restored",
                "attempt_seen": seen + 1,
                "message": "Service restored after simulated failures.",
            },
            {},
        )

    if path == "/mock/post-idempotent":
        idem_key = next(
            (v for k, v in headers.items() if k.lower() == "idempotency-key"),
            None,
        )
        seen = registry.next_count(f"post-idemp:{key_suffix}")
        if seen == 0:
            return (
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "simulated": True,
                    "endpoint": path,
                    "error": "Controlled 503 on POST attempt 1.",
                    "idempotency_key_received": idem_key,
                },
                {},
            )
        return (
            HTTPStatus.OK,
            {
                "simulated": True,
                "endpoint": path,
                "status": "post_recovered",
                "attempt_seen": seen + 1,
                "idempotency_key_received": idem_key,
            },
            {},
        )

    return (
        HTTPStatus.NOT_FOUND,
        {"simulated": True, "error": f"Unknown mock endpoint: {path}"},
        {},
    )
