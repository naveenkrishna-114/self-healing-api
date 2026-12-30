#!/usr/bin/env python3
"""
Self-Healing API Resilience Mesh — Control Center Server.

Lightweight local server (Python stdlib + existing ``self_healing_api`` package,
no additional third-party dependencies) that:

1. Serves the static dashboard in ``frontend/``.
2. Exposes real JSON APIs backed by ``SelfHealingClient``, ``CircuitBreaker``,
   ``HealthTracker``, ``ObservabilityManager``, and ``SecretMasker``.
3. Provides deterministic local ``/demo/*`` fault-injection endpoints so reviewers
   can observe genuine retries, backoff, ``Retry-After`` handling, failover,
   fallbacks, and circuit-breaker state transitions against real HTTP traffic.

Usage:
    python control_center_server.py --port 8000
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import sys
import threading
import time
import urllib.parse
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# Allow running directly from the repo root without editable install
REPO_ROOT = Path(__file__).resolve().parent
SRC_DIR = REPO_ROOT / "src"
FRONTEND_DIR = REPO_ROOT / "frontend"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from method_detector import detect_http_methods  # noqa: E402
from workflow_builder.server import WorkflowBuilderApp  # noqa: E402
from workflow_builder.server import make_handler as make_wb_handler  # noqa: E402

from self_healing_api import (  # noqa: E402
    CircuitBreakerConfig,
    FallbackConfig,
    HealthConfig,
    IdempotencyConfig,
    ObservabilityConfig,
    RateLimitConfig,
    RetryConfig,
    RoutingConfig,
    SelfHealingClient,
    TimeoutConfig,
    __version__,
)
from self_healing_api.circuit_breaker.state import CircuitState  # noqa: E402
from self_healing_api.errors.categories import ErrorCategory  # noqa: E402
from self_healing_api.errors.classifier import ErrorClassifier  # noqa: E402
from self_healing_api.errors.exceptions import CircuitOpenError  # noqa: E402
from self_healing_api.fallback.handler import FallbackContext  # noqa: E402
from self_healing_api.transport.base import (  # noqa: E402
    AbstractTransport,
    TransportRequest,
    TransportResponse,
)
from self_healing_api.transport.httpx_transport import HTTPXTransport  # noqa: E402
from self_healing_api.utils.masking import SecretMasker  # noqa: E402

PACKAGE_VERSION = __version__
ALLOWED_METHODS = frozenset({"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"})
BREAKER_FAILURE_THRESHOLD = 5
BREAKER_RECOVERY_TIMEOUT = 10.0


def _iso_now() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="milliseconds")


@dataclass
class RecordedAttempt:
    """Actual transport attempt captured during a single client request."""

    attempt: int
    method: str
    url: str
    endpoint: str
    started_at: str
    duration_ms: float
    status_code: int | None = None
    error: str | None = None
    error_category: str | None = None
    backoff_ms: float | None = None
    rate_limit_delay_ms: float | None = None
    reason: str | None = None


@dataclass
class RequestTrace:
    """Per-request capture used to build an accurate pipeline snapshot."""

    request_id: str
    method: str
    target_url: str
    simulated: bool
    scenario: str | None
    started_at: float
    attempts: list[RecordedAttempt] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    selected_endpoints: list[str] = field(default_factory=list)
    circuit_opened: bool = False
    fallback_used: bool = False
    fallback_reason: str | None = None
    rate_limited: bool = False
    error_category: str | None = None


class RecordingTransport(AbstractTransport):
    """Thin decorator around HTTPXTransport that records real per-hop timings."""

    def __init__(
        self,
        inner: AbstractTransport,
        state: ControlCenterState,
        masker: SecretMasker,
    ) -> None:
        self._inner = inner
        self._state = state
        self._masker = masker
        self._classifier = ErrorClassifier()

    def send(self, request: TransportRequest) -> TransportResponse:
        trace = self._state.active_trace
        t0 = time.perf_counter()
        endpoint = _endpoint_origin(request.url)
        masked_url = self._masker.mask_url(request.url)
        attempt_num = (len(trace.attempts) + 1) if trace is not None else 1

        if trace is not None and endpoint not in trace.selected_endpoints:
            trace.selected_endpoints.append(endpoint)

        self._state.add_event(
            event_name="Transport started",
            level="info",
            status="running",
            attempt=attempt_num,
            message=f"{request.method} {masked_url}",
            simulated=trace.simulated if trace else False,
            details={"endpoint": endpoint, "request_id": request.request_id},
        )

        try:
            response = self._inner.send(request)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            cat: str | None = None
            if response.status_code >= 400:
                cat = self._classifier.classify_status_code(response.status_code).name

            if trace is not None:
                trace.attempts.append(
                    RecordedAttempt(
                        attempt=attempt_num,
                        method=request.method,
                        url=masked_url,
                        endpoint=endpoint,
                        started_at=_iso_now(),
                        duration_ms=round(elapsed_ms, 2),
                        status_code=response.status_code,
                        error_category=cat,
                    )
                )
                if response.status_code == 429:
                    trace.rate_limited = True
                    trace.error_category = ErrorCategory.RATE_LIMITED.name
                elif response.status_code >= 400 and cat is not None:
                    trace.error_category = cat

            level = (
                "success"
                if response.is_success
                else ("warning" if response.status_code in (429, 500, 502, 503, 504) else "error")
            )
            self._state.add_event(
                event_name="HTTP response received",
                level=level,
                status=f"HTTP {response.status_code}",
                attempt=attempt_num,
                duration_ms=round(elapsed_ms, 2),
                message=f"{request.method} {masked_url} returned {response.status_code}",
                simulated=trace.simulated if trace else False,
                details={
                    "status_code": response.status_code,
                    "content_type": response.headers.get("content-type", ""),
                    "retry_after": response.headers.get("retry-after"),
                    "error_category": cat,
                },
            )
            return response
        except Exception as exc:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            cat = self._classifier.classify_exception(exc).name
            if trace is not None:
                trace.error_category = cat
                trace.attempts.append(
                    RecordedAttempt(
                        attempt=attempt_num,
                        method=request.method,
                        url=masked_url,
                        endpoint=endpoint,
                        started_at=_iso_now(),
                        duration_ms=round(elapsed_ms, 2),
                        error=f"{type(exc).__name__}: {exc}",
                        error_category=cat,
                    )
                )
            self._state.add_event(
                event_name="Transport error",
                level="error",
                status=type(exc).__name__,
                attempt=attempt_num,
                duration_ms=round(elapsed_ms, 2),
                message=f"{type(exc).__name__} on {masked_url} ({cat})",
                simulated=trace.simulated if trace else False,
                details={"error_category": cat, "endpoint": endpoint},
            )
            raise

    def close(self) -> None:
        self._inner.close()


def _endpoint_origin(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return url


class ControlCenterState:
    """Thread-safe runtime state for the Control Center server."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.base_url = f"http://127.0.0.1:{port}"
        self.primary_demo_endpoint = f"{self.base_url}/demo/primary"
        self.secondary_demo_endpoint = f"{self.base_url}/demo/secondary"
        self.lock = threading.RLock()
        self.masker = SecretMasker()
        self._trace_local = threading.local()

        # Deterministic demo endpoint counters (for fail-once-then-succeed)
        self.demo_counters: dict[str, int] = {}

        # Real runtime counters — zero until requests actually run
        self.total_requests = 0
        self.successes = 0
        self.auto_healed = 0
        self.retries_executed = 0
        self.fallbacks_used = 0
        self.failures = 0
        self.pipeline_times_ms: list[float] = []

        # Event stream, history, transitions
        self.events: deque[dict[str, Any]] = deque(maxlen=250)
        self.history: deque[dict[str, Any]] = deque(maxlen=60)
        self.transitions: deque[dict[str, Any]] = deque(maxlen=40)
        self.endpoint_stats: dict[str, dict[str, Any]] = {}

        # Circuit breaker tracking
        self.last_breaker_state: str = CircuitState.CLOSED.name
        self.last_success_at: str | None = None
        self.last_pipeline: dict[str, Any] | None = None
        self.last_response_summary: dict[str, Any] | None = None
        self.last_request_config: dict[str, Any] | None = None
        self.last_detection: dict[str, Any] | None = None

        # Shared primary circuit breaker / health client for live state
        self._inner_transport = HTTPXTransport(
            verify_ssl=True,
            default_headers={
                "User-Agent": (
                    f"SelfHealingAPIMesh/{PACKAGE_VERSION} "
                    "(+https://github.com/naveenkrishna-114/self-healing-api)"
                ),
                "Accept": "*/*",
            },
        )
        self._recording_transport = RecordingTransport(self._inner_transport, self, self.masker)
        self.client = self._build_client(
            endpoints=(self.base_url,),
            max_attempts=3,
            timeout_s=3.0,
        )

    @property
    def active_trace(self) -> RequestTrace | None:
        return getattr(self._trace_local, "trace", None)

    @active_trace.setter
    def active_trace(self, value: RequestTrace | None) -> None:
        self._trace_local.trace = value

    def _build_client(
        self,
        *,
        endpoints: tuple[str, ...],
        max_attempts: int,
        timeout_s: float,
    ) -> SelfHealingClient:
        def fallback_cb(ctx: FallbackContext) -> dict[str, Any]:
            if self.active_trace is not None:
                self.active_trace.fallback_used = True
                self.active_trace.fallback_reason = str(ctx.error)
            self.add_event(
                event_name="Fallback executed",
                level="warning",
                status="FALLBACK",
                attempt=ctx.attempt_count,
                message=f"Served degraded fallback response for {ctx.method} {self.masker.mask_url(ctx.url)}",
                simulated=self.active_trace.simulated if self.active_trace else False,
                details={"reason": str(ctx.error), "endpoint": ctx.endpoint},
            )
            return {
                "degraded": True,
                "fallback": True,
                "source": "SelfHealingClient.FallbackHandler",
                "message": "Graceful fallback payload served after primary recovery options were exhausted.",
                "original_error": type(ctx.error).__name__,
                "attempts": ctx.attempt_count,
                "timestamp": _iso_now(),
            }

        client = SelfHealingClient(
            base_url=endpoints[0],
            endpoints=endpoints[1:],
            timeout=TimeoutConfig(
                connect=timeout_s,
                read=timeout_s,
                total=max(timeout_s * max_attempts + 5.0, timeout_s + 2.0),
            ),
            retry=RetryConfig(
                max_attempts=max_attempts,
                backoff="exponential",
                base_delay=0.15,
                max_delay=1.5,
                jitter=True,
                jitter_strategy="full",
            ),
            circuit_breaker=CircuitBreakerConfig(
                enabled=True,
                failure_threshold=BREAKER_FAILURE_THRESHOLD,
                recovery_timeout=BREAKER_RECOVERY_TIMEOUT,
                success_threshold=1,
                window_size=10,
            ),
            health=HealthConfig(
                enabled=True,
                unhealthy_threshold=3,
                recovery_threshold=1,
            ),
            routing=RoutingConfig(
                strategy="priority",
                failover_enabled=True,
            ),
            rate_limit=RateLimitConfig(
                respect_retry_after=True,
                max_retry_after_wait=3.0,
            ),
            fallback=FallbackConfig(
                handler=fallback_cb,
                cache_last_success=False,
            ),
            observability=ObservabilityConfig(
                metrics_enabled=False,
                tracing_enabled=False,
            ),
            idempotency=IdempotencyConfig(
                auto_generate=True,
            ),
            transport=self._recording_transport,
        )

        # Register real ObservabilityManager event listeners
        def on_retry(req: TransportRequest, attempt: int, delay: float, reason: Any) -> None:
            delay_ms = round(float(delay) * 1000.0, 2)
            trace = self.active_trace
            if trace is not None and trace.attempts:
                last_att = trace.attempts[-1]
                last_att.backoff_ms = delay_ms
                last_att.reason = str(reason)
                if "429" in str(reason):
                    last_att.rate_limit_delay_ms = delay_ms
            self.add_event(
                event_name="Retry scheduled",
                level="warning",
                status="RETRY",
                attempt=attempt,
                duration_ms=delay_ms,
                message=f"Retry #{attempt} after {delay_ms:.0f}ms backoff ({reason})",
                simulated=trace.simulated if trace else False,
                details={
                    "backoff_ms": delay_ms,
                    "reason": str(reason),
                    "url": self.masker.mask_url(req.url),
                },
            )

        def on_circuit_open(endpoint: str) -> None:
            if self.active_trace is not None:
                self.active_trace.circuit_opened = True
            self.add_event(
                event_name="Circuit opened",
                level="error",
                status="OPEN",
                message=f"Circuit breaker OPEN for {endpoint}",
                simulated=self.active_trace.simulated if self.active_trace else False,
                details={"endpoint": endpoint},
            )

        client._observability.add_listener("on_retry", on_retry)
        client._observability.add_listener("on_circuit_open", on_circuit_open)
        return client

    def add_event(
        self,
        *,
        event_name: str,
        level: str,
        status: str,
        message: str,
        method: str | None = None,
        attempt: int | None = None,
        duration_ms: float | None = None,
        simulated: bool = False,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        safe_details = dict(details or {})
        if "headers" in safe_details and isinstance(safe_details["headers"], dict):
            safe_details["headers"] = self.masker.mask_headers(safe_details["headers"])
        if "url" in safe_details and isinstance(safe_details["url"], str):
            safe_details["url"] = self.masker.mask_url(safe_details["url"])

        trace_now = self.active_trace
        entry = {
            "id": f"evt-{int(time.time() * 1000)}-{len(self.events)}",
            "timestamp": _iso_now(),
            "event_name": event_name,
            "method": method or (trace_now.method if trace_now is not None else None),
            "level": level,  # info | success | warning | error
            "status": status,
            "attempt": attempt,
            "duration_ms": duration_ms,
            "message": message,
            "simulated": simulated,
            "details": safe_details,
        }
        with self.lock:
            self.events.appendleft(entry)
        trace = self.active_trace
        if trace is not None:
            trace.events.append(entry)
        return entry

    def _record_transition_if_changed(
        self, current_state: str, reason: str, simulated: bool = False
    ) -> None:
        if current_state != self.last_breaker_state:
            self.transitions.appendleft(
                {
                    "timestamp": _iso_now(),
                    "from_state": self.last_breaker_state,
                    "to_state": current_state,
                    "reason": reason,
                    "simulated": simulated,
                }
            )
            self.last_breaker_state = current_state

    def _primary_breaker(self) -> Any:
        return self.client._get_breaker(self.base_url)

    def _breaker_snapshot(self) -> dict[str, Any]:
        breaker = self._primary_breaker()
        state = breaker.state  # triggers automatic OPEN -> HALF_OPEN transition if elapsed
        self._record_transition_if_changed(state.name, "Recovery cooldown elapsed")
        window_failures = sum(1 for item in breaker._window if item is False)
        remaining = breaker._recovery_remaining() if state == CircuitState.OPEN else 0.0
        return {
            "state": state.name,
            "window_failures": window_failures,
            "window_size": breaker._config.window_size,
            "consecutive_failures": breaker.consecutive_failures,
            "failure_threshold": breaker._config.failure_threshold,
            "recovery_timeout_s": breaker._config.recovery_timeout,
            "cooldown_remaining_s": round(remaining, 1),
            "last_success_at": self.last_success_at,
            "transitions": list(self.transitions),
        }

    def _system_health(self, breaker_state: str) -> str:
        if breaker_state == "OPEN":
            return "Open"
        if breaker_state == "HALF_OPEN":
            return "Degraded"
        if self.total_requests == 0:
            return "Idle"
        if self.failures > 0 or self.fallbacks_used > 0:
            recent = list(self.history)[-5:]
            recent_issues = sum(1 for r in recent if r["outcome"] in ("fallback", "error"))
            if recent_issues > 0:
                return "Degraded"
        return "Healthy"

    def _topology_snapshot(self) -> dict[str, Any]:
        endpoints = []
        primary_ep = self.base_url
        tracked = list(self.endpoint_stats.keys())
        if primary_ep not in tracked:
            tracked.insert(0, primary_ep)

        for idx, ep in enumerate(tracked):
            h = self.client._health_tracker.get_health(ep)
            ep_stat = self.endpoint_stats.get(
                ep, {"requests": 0, "successes": 0, "failures": 0, "last_status": None}
            )
            b = self.client._get_breaker(ep)
            avail: float | None = None
            if ep_stat["requests"] > 0:
                avail = round((ep_stat["successes"] / ep_stat["requests"]) * 100.0, 1)
            endpoints.append(
                {
                    "endpoint": ep,
                    "role": "Primary" if idx == 0 else "Secondary",
                    "health_state": h.state.value if ep_stat["requests"] > 0 else "IDLE",
                    "breaker_state": b.state.name,
                    "requests": ep_stat["requests"],
                    "successes": ep_stat["successes"],
                    "failures": ep_stat["failures"],
                    "availability_pct": avail,
                    "last_status": ep_stat["last_status"],
                    "last_error": h.last_error,
                    "selected": (
                        self.last_response_summary is not None
                        and self.last_response_summary.get("selected_endpoint") == ep
                    ),
                }
            )

        failover_occurred = bool(
            self.last_response_summary and self.last_response_summary.get("failover_occurred")
        )
        return {
            "client_name": "SelfHealingClient",
            "routing_strategy": self.client._config.routing.strategy,
            "failover_enabled": self.client._config.routing.failover_enabled,
            "failover_occurred": failover_occurred,
            "endpoints": endpoints,
        }

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            breaker_snap = self._breaker_snapshot()
            avg_pipeline_ms: float | None = None
            if self.pipeline_times_ms:
                avg_pipeline_ms = round(
                    sum(self.pipeline_times_ms) / len(self.pipeline_times_ms), 2
                )
            success_rate: float | None = None
            if self.total_requests > 0:
                success_rate = round((self.successes / self.total_requests) * 100.0, 1)

            history_list = list(self.history)
            trend_success: str | None = None
            trend_latency: str | None = None
            if len(history_list) >= 4:
                prev = history_list[-4:-2]
                curr = history_list[-2:]
                prev_ok = (
                    sum(1 for r in prev if r["outcome"] in ("success", "auto_healed"))
                    / len(prev)
                    * 100
                )
                curr_ok = (
                    sum(1 for r in curr if r["outcome"] in ("success", "auto_healed"))
                    / len(curr)
                    * 100
                )
                if curr_ok != prev_ok:
                    trend_success = f"{curr_ok - prev_ok:+.0f}% vs prev"
                prev_lat = sum(r["pipeline_ms"] for r in prev) / len(prev)
                curr_lat = sum(r["pipeline_ms"] for r in curr) / len(curr)
                diff = curr_lat - prev_lat
                if abs(diff) >= 0.5:
                    trend_latency = f"{diff:+.1f} ms"

            return {
                "meta": {
                    "name": "Self-Healing API Resilience Mesh",
                    "version": PACKAGE_VERSION,
                    "backend_connected": True,
                    "mode": "live_python_sdk",
                    "system_health": self._system_health(breaker_snap["state"]),
                    "server_time": _iso_now(),
                    "demo_base_url": self.base_url,
                },
                "kpis": {
                    "total_requests": self.total_requests,
                    "success_rate_pct": success_rate,
                    "auto_healed": self.auto_healed,
                    "retries_executed": self.retries_executed,
                    "fallbacks_used": self.fallbacks_used,
                    "failures": self.failures,
                    "avg_pipeline_ms": avg_pipeline_ms,
                    "trend_success": trend_success,
                    "trend_latency": trend_latency,
                },
                "circuit_breaker": breaker_snap,
                "topology": self._topology_snapshot(),
                "last_pipeline": self.last_pipeline,
                "last_response": self.last_response_summary,
                "last_request_config": self.last_request_config,
                "last_detection": self.last_detection,
                "events": list(self.events),
                "history": history_list,
            }

    def detect_methods(
        self,
        *,
        url: str,
        spec_url: str | None = None,
        timeout_s: float = 3.0,
    ) -> dict[str, Any]:
        """Run safe, read-only HTTP method discovery without affecting KPIs or breakers."""
        result = detect_http_methods(url, spec_url=spec_url, timeout_s=timeout_s)
        with self.lock:
            self.last_detection = result
        return {"detection": result, "state": self.snapshot()}

    def execute_request(
        self,
        *,
        url: str,
        method: str = "GET",
        max_attempts: int = 3,
        timeout_s: float = 3.0,
        simulated: bool = False,
        scenario: str | None = None,
    ) -> dict[str, Any]:
        """Run a real HTTP request through SelfHealingClient and capture pipeline telemetry."""
        method = method.upper().strip()
        if method not in ALLOWED_METHODS:
            raise ValueError(f"Unsupported HTTP method: {method}")

        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("URL must be a valid http:// or https:// endpoint.")

        max_attempts = max(1, min(int(max_attempts), 5))
        timeout_s = max(0.2, min(float(timeout_s), 15.0))
        origin = _endpoint_origin(url)
        masked_url = self.masker.mask_url(url)

        with self.lock:
            t_total_start = time.perf_counter()
            req_id = f"req-{int(time.time() * 1000)}"
            trace = RequestTrace(
                request_id=req_id,
                method=method,
                target_url=masked_url,
                simulated=simulated,
                scenario=scenario,
                started_at=t_total_start,
            )
            self.active_trace = trace
            self.last_request_config = {
                "url": masked_url,
                "method": method,
                "max_attempts": max_attempts,
                "timeout_s": timeout_s,
                "simulated": simulated,
                "scenario": scenario,
            }

            # Validation timing
            t_val = time.perf_counter()
            self.add_event(
                event_name="Request started",
                level="info",
                status="START",
                message=f"{method} {masked_url} (max_attempts={max_attempts}, timeout={timeout_s:.1f}s)",
                simulated=simulated,
                details={"request_id": req_id, "scenario": scenario},
            )
            val_ms = round((time.perf_counter() - t_val) * 1000.0, 3)
            self.add_event(
                event_name="Request validated",
                level="success",
                status="VALID",
                duration_ms=val_ms,
                message=f"Validated {method} target & policy config",
                simulated=simulated,
                details={"url": masked_url},
            )

            # Use a per-origin circuit breaker so demo faults never block unrelated external APIs
            selected_ep = self.base_url if origin == self.base_url else origin
            breaker = self.client._get_breaker(selected_ep)
            before_state = breaker.state.name

            # Routing timing
            t_route = time.perf_counter()
            self.add_event(
                event_name="Endpoint selected",
                level="info",
                status="ROUTED",
                duration_ms=round((time.perf_counter() - t_route) * 1000.0, 3),
                message=f"Selected endpoint {selected_ep} (breaker={before_state})",
                simulated=simulated,
                details={"endpoint": selected_ep, "breaker_state": before_state},
            )
            route_ms = round((time.perf_counter() - t_route) * 1000.0, 3)

            # Build per-request client bound to the target origin's own breaker
            use_secondary = scenario == "failover"
            req_endpoints = (
                (selected_ep, f"http://127.0.0.1:{self.port}") if use_secondary else (selected_ep,)
            )
            req_client = self._build_client(
                endpoints=req_endpoints,
                max_attempts=max_attempts,
                timeout_s=timeout_s,
            )
            req_client._circuit_breakers[selected_ep] = breaker
            req_client._health_tracker = self.client._health_tracker

            # If scenario is simulated fail-once or similar, reset deterministic counter first
            if scenario == "fail_once":
                self.demo_counters["fail_once"] = 0
            elif scenario == "rate_limit_once":
                self.demo_counters["rate_limit_once"] = 0

        # Execute network I/O OUTSIDE self.lock so /api/state stays responsive mid-flight
        response_obj: TransportResponse | None = None
        raised_error: Exception | None = None
        status_code: int | None = None
        payload_preview = ""
        degraded = False

        try:
            response_obj = req_client.request(method=method, path_or_url=url)
            status_code = response_obj.status_code
            degraded = bool(response_obj.degraded)
            payload_preview = response_obj.text()[:400]
        except CircuitOpenError as exc:
            trace.circuit_opened = True
            raised_error = exc
        except Exception as exc:
            raised_error = exc
        finally:
            self.active_trace = None

        with self.lock:
            total_ms = round((time.perf_counter() - t_total_start) * 1000.0, 2)
            attempts = trace.attempts
            retry_count = max(0, len(attempts) - 1)
            had_error = any(
                a.error is not None or (a.status_code is not None and a.status_code >= 400)
                for a in attempts
            ) or (raised_error is not None)

            # Classify outcome accurately
            if trace.fallback_used or degraded:
                outcome = "fallback"
                self.fallbacks_used += 1
                self.successes += 1
            elif response_obj is not None and response_obj.is_success:
                self.successes += 1
                if retry_count > 0:
                    outcome = "auto_healed"
                    self.auto_healed += 1
                else:
                    outcome = "success"
            else:
                outcome = "error"
                self.failures += 1

            self.total_requests += 1
            self.retries_executed += retry_count
            self.pipeline_times_ms.append(total_ms)

            if outcome in ("success", "auto_healed"):
                self.last_success_at = _iso_now()

            # Track endpoint availability
            ep_key = origin
            ep_rec = self.endpoint_stats.setdefault(
                ep_key,
                {"requests": 0, "successes": 0, "failures": 0, "last_status": None},
            )
            ep_rec["requests"] += 1
            ep_rec["last_status"] = (
                status_code
                if status_code is not None
                else (type(raised_error).__name__ if raised_error else None)
            )
            if outcome in ("success", "auto_healed"):
                ep_rec["successes"] += 1
            else:
                ep_rec["failures"] += 1

            after_state = breaker.state.name
            if selected_ep == self.base_url:
                self._record_transition_if_changed(
                    after_state,
                    f"After {method} {masked_url} ({outcome})",
                    simulated=simulated,
                )

            # Emit final event
            if outcome == "auto_healed":
                self.add_event(
                    event_name="Request recovered",
                    level="success",
                    status=f"HTTP {status_code}",
                    method=method,
                    attempt=len(attempts),
                    duration_ms=total_ms,
                    message=f"Recovered after {retry_count} retry attempt(s) on {masked_url}",
                    simulated=simulated,
                    details={"attempts": len(attempts), "scenario": scenario},
                )
            final_level = (
                "success"
                if outcome in ("success", "auto_healed")
                else ("warning" if outcome == "fallback" else "error")
            )
            self.add_event(
                event_name="Final result recorded",
                level=final_level,
                status=outcome.upper(),
                method=method,
                attempt=len(attempts) or None,
                duration_ms=total_ms,
                message=f"Outcome={outcome.upper()} | HTTP={status_code or '—'} | Breaker={after_state}",
                simulated=simulated,
                details={"outcome": outcome, "breaker_state": after_state, "retries": retry_count},
            )

            # Build accurate pipeline node statuses (only mark executed stages active!)
            transport_ms = round(sum(a.duration_ms for a in attempts), 2) if attempts else None
            total_backoff_ms = round(sum(a.backoff_ms or 0.0 for a in attempts), 2)
            rate_limit_ms = round(sum(a.rate_limit_delay_ms or 0.0 for a in attempts), 2)
            failover_occurred = len(trace.selected_endpoints) > 1

            primary_nodes = [
                {
                    "id": "application",
                    "label": "Application",
                    "module": "Request origin",
                    "status": "ok",
                    "duration_ms": 0.0,
                    "description": "Dispatches an API request into SelfHealingClient with configured retry, timeout, and circuit policies.",
                    "details": {"method": method, "url": masked_url, "simulated": simulated},
                },
                {
                    "id": "validation",
                    "label": "Request Validation",
                    "module": "config/validator.py · idempotency/guard.py",
                    "status": "ok",
                    "duration_ms": val_ms,
                    "description": "Validates URL/policy configuration and injects/checks Idempotency-Key before retries on non-idempotent requests.",
                    "details": {
                        "max_attempts": max_attempts,
                        "timeout_s": timeout_s,
                        "method": method,
                    },
                },
                {
                    "id": "routing",
                    "label": "Health-Aware Routing",
                    "module": "routing/router.py · health/health.py",
                    "status": "error" if trace.circuit_opened and not attempts else "ok",
                    "duration_ms": route_ms,
                    "description": "Selects a healthy endpoint and consults the per-endpoint CircuitBreaker before sending network traffic.",
                    "details": {
                        "selected_endpoint": selected_ep,
                        "breaker_before": before_state,
                        "failover_enabled": True,
                    },
                },
                {
                    "id": "transport",
                    "label": "HTTP Transport",
                    "module": "transport/httpx_transport.py",
                    "status": "skipped"
                    if not attempts
                    else ("ok" if outcome in ("success", "auto_healed") else "error"),
                    "duration_ms": transport_ms,
                    "description": "Executes the actual HTTP call over httpx with connect, read, and total deadline enforcement.",
                    "details": {
                        "attempts": len(attempts),
                        "last_status": status_code,
                        "hops": [
                            {
                                "attempt": a.attempt,
                                "status_code": a.status_code,
                                "duration_ms": a.duration_ms,
                                "error": a.error,
                                "backoff_ms": a.backoff_ms,
                            }
                            for a in attempts
                        ],
                    },
                },
                {
                    "id": "circuit_breaker",
                    "label": "Circuit Breaker / Health",
                    "module": "circuit_breaker/breaker.py",
                    "status": "error"
                    if after_state == "OPEN"
                    else ("warning" if after_state == "HALF_OPEN" else "ok"),
                    "duration_ms": None,
                    "description": "Records success or failure outcomes into the thread-safe CLOSED → OPEN → HALF_OPEN state machine and HealthTracker.",
                    "details": {
                        "before": before_state,
                        "after": after_state,
                        "threshold": BREAKER_FAILURE_THRESHOLD,
                    },
                },
                {
                    "id": "observability",
                    "label": "Observability",
                    "module": "observability/manager.py · utils/masking.py",
                    "status": "ok",
                    "duration_ms": None,
                    "description": "Emits structured events, optional Prometheus/OpenTelemetry telemetry, and masks credentials via SecretMasker.",
                    "details": {"events_recorded": len(trace.events), "credentials_masked": True},
                },
            ]

            recovery_active = (
                had_error or retry_count > 0 or trace.fallback_used or trace.circuit_opened
            )
            recovery_nodes = [
                {
                    "id": "error_detection",
                    "label": "Error Detection",
                    "module": "client/sync_client.py",
                    "status": "error" if had_error else "skipped",
                    "duration_ms": None,
                    "description": "Traps transport exceptions, timeouts, 429 rate limits, or retryable HTTP 5xx responses.",
                    "details": {"triggered": had_error, "status_code": status_code},
                },
                {
                    "id": "error_classification",
                    "label": "Error Classification",
                    "module": "errors/classifier.py",
                    "status": "warning" if trace.error_category else "skipped",
                    "duration_ms": None,
                    "description": "Categorizes errors into transient/retryable vs. permanent/non-retryable categories.",
                    "details": {"category": trace.error_category or "none"},
                },
                {
                    "id": "retry_engine",
                    "label": "Retry Engine",
                    "module": "retry/engine.py",
                    "status": "recovered"
                    if outcome == "auto_healed"
                    else ("warning" if retry_count > 0 else "skipped"),
                    "duration_ms": None,
                    "description": "Evaluates RetryConfig (max_attempts, retryable status codes, idempotency) to decide whether to retry.",
                    "details": {"retries_executed": retry_count, "max_attempts": max_attempts},
                },
                {
                    "id": "backoff_jitter",
                    "label": "Backoff + Jitter",
                    "module": "retry/backoff.py · retry/jitter.py",
                    "status": "warning" if total_backoff_ms > 0 else "skipped",
                    "duration_ms": total_backoff_ms if total_backoff_ms > 0 else None,
                    "description": "Computes exponential backoff with AWS full jitter to prevent thundering herds across retrying clients.",
                    "details": {
                        "strategy": "exponential + full jitter",
                        "total_delay_ms": total_backoff_ms,
                    },
                },
                {
                    "id": "rate_limit",
                    "label": "Rate-Limit Handling",
                    "module": "rate_limit/handler.py",
                    "status": "warning" if trace.rate_limited else "skipped",
                    "duration_ms": rate_limit_ms if rate_limit_ms > 0 else None,
                    "description": "Detects HTTP 429 responses and honors standard Retry-After header delays within configured caps.",
                    "details": {
                        "rate_limited": trace.rate_limited,
                        "retry_after_ms": rate_limit_ms,
                    },
                },
                {
                    "id": "failover_fallback",
                    "label": "Failover / Fallback",
                    "module": "routing/router.py · fallback/handler.py",
                    "status": "warning"
                    if (trace.fallback_used or failover_occurred)
                    else "skipped",
                    "duration_ms": None,
                    "description": "Switches to a healthy secondary endpoint if available, or invokes FallbackHandler for graceful degradation.",
                    "details": {
                        "failover_occurred": failover_occurred,
                        "fallback_used": trace.fallback_used,
                        "reason": trace.fallback_reason,
                    },
                },
                {
                    "id": "final_result",
                    "label": "Final Result",
                    "module": "client/sync_client.py",
                    "status": "ok"
                    if outcome == "success"
                    else (
                        "recovered"
                        if outcome == "auto_healed"
                        else ("warning" if outcome == "fallback" else "error")
                    ),
                    "duration_ms": total_ms,
                    "description": "Returns the final response, degraded fallback payload, or structured exception back to the caller.",
                    "details": {
                        "outcome": outcome,
                        "status_code": status_code,
                        "total_pipeline_ms": total_ms,
                    },
                },
            ]

            self.last_pipeline = {
                "request_id": req_id,
                "method": method,
                "url": masked_url,
                "simulated": simulated,
                "scenario": scenario,
                "outcome": outcome,
                "recovery_active": recovery_active,
                "total_ms": total_ms,
                "primary_nodes": primary_nodes,
                "recovery_nodes": recovery_nodes,
            }

            self.last_response_summary = {
                "request_id": req_id,
                "url": masked_url,
                "method": method,
                "status_code": status_code,
                "outcome": outcome,
                "degraded": degraded or trace.fallback_used,
                "simulated": simulated,
                "scenario": scenario,
                "attempts": len(attempts),
                "retries": retry_count,
                "pipeline_ms": total_ms,
                "selected_endpoint": selected_ep,
                "failover_occurred": failover_occurred,
                "payload_preview": payload_preview,
                "error": str(raised_error) if raised_error else None,
                "timestamp": _iso_now(),
            }

            self.history.append(
                {
                    "seq": self.total_requests,
                    "timestamp": _iso_now(),
                    "method": method,
                    "url": masked_url,
                    "outcome": outcome,
                    "status_code": status_code,
                    "pipeline_ms": total_ms,
                    "retries": retry_count,
                    "simulated": simulated,
                    "endpoint": ep_key,
                }
            )

            return self.snapshot()

    def trip_breaker(self) -> dict[str, Any]:
        with self.lock:
            breaker = self._primary_breaker()
            before = breaker.state.name
            for _ in range(BREAKER_FAILURE_THRESHOLD):
                breaker.record_failure()
            after = breaker.state.name
            self._record_transition_if_changed(
                after, "Manual force trip (SIMULATED)", simulated=True
            )
            self.add_event(
                event_name="Circuit opened",
                level="error",
                status="OPEN",
                message=f"Force-tripped circuit breaker ({before} → {after}) with {BREAKER_FAILURE_THRESHOLD} simulated failures",
                simulated=True,
                details={"before": before, "after": after, "threshold": BREAKER_FAILURE_THRESHOLD},
            )
            return self.snapshot()

    def reset_breaker(self) -> dict[str, Any]:
        with self.lock:
            breaker = self._primary_breaker()
            before = breaker.state.name
            breaker.reset()
            self.client._health_tracker.reset()
            self._record_transition_if_changed(CircuitState.CLOSED.name, "Manual reset")
            self.add_event(
                event_name="Circuit reset",
                level="success",
                status="CLOSED",
                message=f"Circuit breaker reset ({before} → CLOSED) and health tracker cleared",
                simulated=False,
                details={"before": before, "after": "CLOSED"},
            )
            return self.snapshot()

    def clear_history(self) -> dict[str, Any]:
        with self.lock:
            self.total_requests = 0
            self.successes = 0
            self.auto_healed = 0
            self.retries_executed = 0
            self.fallbacks_used = 0
            self.failures = 0
            self.pipeline_times_ms.clear()
            self.events.clear()
            self.history.clear()
            self.transitions.clear()
            self.endpoint_stats.clear()
            self.last_pipeline = None
            self.last_response_summary = None
            self.last_detection = None
            self.last_success_at = None
            self.demo_counters.clear()
            for brk in self.client._circuit_breakers.values():
                brk.reset()
            self.client._health_tracker.reset()
            self.last_breaker_state = CircuitState.CLOSED.name
            return self.snapshot()


def make_handler(
    state: ControlCenterState, wb_app: WorkflowBuilderApp | None = None
) -> type[BaseHTTPRequestHandler]:
    """Create HTTP request handler bound to the shared ControlCenterState."""
    active_wb = wb_app or WorkflowBuilderApp(host="127.0.0.1", port=state.port)
    wb_handler_cls = make_wb_handler(active_wb)

    class ControlCenterHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _is_wb_path(self, path: str) -> bool:
            return (
                path in ("/workflow-builder", "/workflow-builder/")
                or path == "/api/templates"
                or path.startswith(("/api/workflows", "/api/executions", "/mock/"))
            )

        def _delegate_wb(self, method_name: str) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path in ("/workflow-builder", "/workflow-builder/"):
                wb_index = REPO_ROOT / "workflow_builder" / "frontend" / "index.html"
                data = wb_index.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if method_name != "do_HEAD":
                    try:
                        self.wfile.write(data)
                    except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                        pass
                return
            # Construct a thin delegate view sharing the exact live handler state
            delegate = object.__new__(wb_handler_cls)
            delegate.__dict__.update(self.__dict__)
            getattr(delegate, method_name)()
            self.close_connection = delegate.close_connection

        def log_message(self, format: str, *args: Any) -> None:
            # Keep server output concise; suppress noisy static asset logs
            pass

        def _send_json(
            self, code: int, payload: dict[str, Any], headers: dict[str, str] | None = None
        ) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if headers:
                for k, v in headers.items():
                    self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                pass

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}

        def _serve_static(self, rel_path: str) -> None:
            clean = rel_path.lstrip("/") or "index.html"
            target = (FRONTEND_DIR / clean).resolve()
            if not str(target).startswith(str(FRONTEND_DIR.resolve())) or not target.is_file():
                target = (FRONTEND_DIR / "index.html").resolve()
                if not target.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Frontend assets not found"})
                    return
            mime, _ = mimetypes.guess_type(str(target))
            content = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{mime or 'text/html'}; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)

        def _demo_allow_header(self, path: str) -> str:
            allow_map = {
                "/demo/normal": "GET, HEAD, OPTIONS",
                "/demo/fail-once": "GET, HEAD, OPTIONS",
                "/demo/503": "GET, HEAD, OPTIONS",
                "/demo/429": "GET, HEAD, OPTIONS",
                "/demo/timeout": "GET, HEAD, OPTIONS",
                "/demo/persistent-error": "GET, HEAD, OPTIONS",
                "/demo/openapi.json": "GET, HEAD, OPTIONS",
            }
            return allow_map.get(path, "GET, HEAD, OPTIONS")

        def _handle_demo(self, path: str) -> None:
            """Deterministic simulated backend endpoints for real HTTP fault testing."""
            if path == "/demo/openapi.json":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "openapi": "3.0.3",
                        "info": {
                            "title": "Self-Healing API Demo Endpoints",
                            "version": PACKAGE_VERSION,
                        },
                        "paths": {
                            "/demo/normal": {
                                "get": {"summary": "Healthy baseline"},
                                "head": {"summary": "Headers only"},
                            },
                            "/demo/fail-once": {"get": {"summary": "Deterministic 503 then 200"}},
                            "/demo/503": {"get": {"summary": "Simulated HTTP 503 outage"}},
                            "/demo/429": {
                                "get": {"summary": "Simulated HTTP 429 with Retry-After"}
                            },
                            "/demo/timeout": {"get": {"summary": "Simulated slow endpoint"}},
                            "/demo/persistent-error": {
                                "get": {"summary": "Simulated HTTP 500 error"}
                            },
                        },
                    },
                    headers={"Allow": "GET, HEAD, OPTIONS"},
                )
            elif path == "/demo/normal":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "simulated": True,
                        "endpoint": "/demo/normal",
                        "status": "ok",
                        "message": "Simulated healthy backend response.",
                        "timestamp": _iso_now(),
                    },
                )
            elif path == "/demo/fail-once":
                count = state.demo_counters.get("fail_once", 0)
                state.demo_counters["fail_once"] = count + 1
                if count == 0:
                    self._send_json(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        {
                            "simulated": True,
                            "endpoint": "/demo/fail-once",
                            "error": "Transient 503 injected on attempt 1",
                        },
                    )
                else:
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "simulated": True,
                            "endpoint": "/demo/fail-once",
                            "status": "recovered",
                            "attempt_seen": count + 1,
                            "message": "Deterministic fail-once endpoint recovered on retry.",
                        },
                    )
            elif path == "/demo/503":
                self._send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {
                        "simulated": True,
                        "endpoint": "/demo/503",
                        "error": "Simulated HTTP 503 Service Unavailable",
                    },
                )
            elif path == "/demo/429":
                count = state.demo_counters.get("rate_limit_once", 0)
                state.demo_counters["rate_limit_once"] = count + 1
                if count == 0:
                    self._send_json(
                        HTTPStatus.TOO_MANY_REQUESTS,
                        {
                            "simulated": True,
                            "endpoint": "/demo/429",
                            "error": "Simulated HTTP 429 Too Many Requests",
                        },
                        headers={"Retry-After": "1"},
                    )
                else:
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "simulated": True,
                            "endpoint": "/demo/429",
                            "status": "recovered_after_rate_limit",
                            "message": "Accepted after honoring Retry-After header.",
                        },
                    )
            elif path == "/demo/timeout":
                time.sleep(1.8)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "simulated": True,
                        "endpoint": "/demo/timeout",
                        "status": "delayed_response",
                    },
                )
            elif path == "/demo/persistent-error":
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {
                        "simulated": True,
                        "endpoint": "/demo/persistent-error",
                        "error": "Simulated persistent HTTP 500 failure",
                    },
                )
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown demo endpoint: {path}"})

        def do_OPTIONS(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if self._is_wb_path(path):
                self._delegate_wb("do_OPTIONS")
                return
            if path.startswith("/demo/"):
                allow = self._demo_allow_header(path)
                self.send_response(HTTPStatus.NO_CONTENT)
                self.send_header("Allow", allow)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Allow", "GET, POST, OPTIONS")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_HEAD(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if self._is_wb_path(path):
                self._delegate_wb("do_HEAD")
                return
            if path.startswith("/demo/"):
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Allow", self._demo_allow_header(path))
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            if self._is_wb_path(path):
                self._delegate_wb("do_GET")
                return
            if path == "/api/state":
                self._send_json(HTTPStatus.OK, state.snapshot())
                return
            if path == "/api/health":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "version": PACKAGE_VERSION,
                        "mock_base_url": active_wb.base_url,
                        "timestamp": _iso_now(),
                    },
                )
                return
            if path.startswith("/demo/"):
                self._handle_demo(path)
                return
            if path == "/favicon.ico":
                self.send_response(HTTPStatus.NO_CONTENT)
                self.end_headers()
                return
            self._serve_static(path)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if self._is_wb_path(path):
                self._delegate_wb("do_POST")
                return
            if path.startswith("/demo/"):
                self._handle_demo(path)
                return

            try:
                body = self._read_json_body()
            except Exception:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON body"})
                return

            try:
                if path == "/api/detect-methods":
                    url = str(body.get("url", "")).strip()
                    spec_raw = body.get("spec_url")
                    spec_url = str(spec_raw).strip() if spec_raw else None
                    timeout_s = float(body.get("timeout_s", 3.0))
                    payload = state.detect_methods(url=url, spec_url=spec_url, timeout_s=timeout_s)
                    self._send_json(HTTPStatus.OK, payload)
                    return

                if path == "/api/request":
                    url = str(body.get("url", "")).strip()
                    method = str(body.get("method", "GET")).upper()
                    max_attempts = int(body.get("max_attempts", 3))
                    timeout_s = float(body.get("timeout_s", 3.0))
                    snap = state.execute_request(
                        url=url,
                        method=method,
                        max_attempts=max_attempts,
                        timeout_s=timeout_s,
                        simulated=url.startswith(f"{state.base_url}/demo/"),
                        scenario=None,
                    )
                    self._send_json(HTTPStatus.OK, snap)
                    return

                if path == "/api/simulate":
                    scenario = str(body.get("scenario", "normal")).strip()
                    scenario_map: dict[str, tuple[str, int, float]] = {
                        "normal": ("/demo/normal", 3, 2.0),
                        "fail_once": ("/demo/fail-once", 3, 2.0),
                        "503": ("/demo/503", 3, 2.0),
                        "429": ("/demo/429", 3, 3.0),
                        "timeout": ("/demo/timeout", 2, 0.5),
                        "persistent_error": ("/demo/persistent-error", 3, 2.0),
                        "recovery": ("/demo/normal", 2, 2.0),
                    }
                    if scenario not in scenario_map:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST, {"error": f"Unknown scenario: {scenario}"}
                        )
                        return
                    demo_path, retries, timeout_s = scenario_map[scenario]
                    snap = state.execute_request(
                        url=f"{state.base_url}{demo_path}",
                        method="GET",
                        max_attempts=retries,
                        timeout_s=timeout_s,
                        simulated=True,
                        scenario=scenario,
                    )
                    self._send_json(HTTPStatus.OK, snap)
                    return

                if path == "/api/breaker/trip":
                    self._send_json(HTTPStatus.OK, state.trip_breaker())
                    return

                if path == "/api/breaker/reset":
                    self._send_json(HTTPStatus.OK, state.reset_breaker())
                    return

                if path == "/api/history/clear":
                    self._send_json(HTTPStatus.OK, state.clear_history())
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown API endpoint: {path}"})
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(exc).__name__}: {exc}"}
                )

        def do_PUT(self) -> None:
            if self._is_wb_path(urllib.parse.urlparse(self.path).path):
                self._delegate_wb("do_PUT")
                return
            self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed."})

        def do_PATCH(self) -> None:
            if self._is_wb_path(urllib.parse.urlparse(self.path).path):
                self._delegate_wb("do_PATCH")
                return
            self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed."})

        def do_DELETE(self) -> None:
            if self._is_wb_path(urllib.parse.urlparse(self.path).path):
                self._delegate_wb("do_DELETE")
                return
            self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed."})

    return ControlCenterHandler


def main() -> None:
    env_port = os.environ.get("PORT")
    default_host = "0.0.0.0" if env_port else "127.0.0.1"
    default_port = int(env_port) if env_port and env_port.isdigit() else 8000

    parser = argparse.ArgumentParser(description="Self-Healing API Resilience Mesh Control Center")
    parser.add_argument("--host", default=default_host, help=f"Bind host (default: {default_host})")
    parser.add_argument(
        "--port", type=int, default=default_port, help=f"Bind port (default: {default_port})"
    )
    args = parser.parse_args()
    if not (1 <= args.port <= 65535):
        parser.error(f"Port must be between 1 and 65535, got {args.port}.")

    wb_db_env = os.environ.get("WORKFLOW_DB_PATH")
    state = ControlCenterState(port=args.port)
    wb_app = WorkflowBuilderApp(
        host="127.0.0.1",
        port=args.port,
        db_path=wb_db_env if wb_db_env else None,
    )
    server = ThreadingHTTPServer((args.host, args.port), make_handler(state, wb_app))
    print(f"Self-Healing API Resilience Mesh Control Center v{PACKAGE_VERSION}", flush=True)
    print(f"Control Center   : http://{args.host}:{args.port}/", flush=True)
    print(f"Workflow Builder : http://{args.host}:{args.port}/workflow-builder", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Control Center server.", flush=True)
    finally:
        server.server_close()
        state._inner_transport.close()


if __name__ == "__main__":
    main()
