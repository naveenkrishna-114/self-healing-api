"""
Sequential workflow execution engine using existing ``self_healing_api`` components
through a thin transport adapter (zero duplicated resilience logic).
"""

from __future__ import annotations

import threading
import time
import urllib.parse
import uuid
from datetime import UTC, datetime
from typing import Any

from self_healing_api import (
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
)
from self_healing_api.circuit_breaker.breaker import CircuitBreaker
from self_healing_api.errors.exceptions import CircuitOpenError
from self_healing_api.fallback.handler import FallbackContext
from self_healing_api.transport.base import (
    AbstractTransport,
    TransportRequest,
    TransportResponse,
)
from self_healing_api.transport.httpx_transport import HTTPXTransport
from self_healing_api.utils.masking import SecretMasker
from workflow_builder.mock_server import MockFaultRegistry
from workflow_builder.models import MAX_WORKFLOW_DURATION_SECONDS, StepConfig
from workflow_builder.storage import WorkflowStore


def _iso_now() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="milliseconds")


def _origin(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else url


class _StepRecordingTransport(AbstractTransport):
    """Thin adapter capturing real per-attempt timings & status codes."""

    def __init__(self, inner: AbstractTransport, run: _WorkflowRun, step: StepConfig) -> None:
        self._inner = inner
        self._run = run
        self._step = step
        self.attempts: list[dict[str, Any]] = []
        self._masker = SecretMasker()

    def send(self, request: TransportRequest) -> TransportResponse:
        att_num = len(self.attempts) + 1
        masked_url = self._masker.mask_url(request.url)
        t0 = time.perf_counter()
        self._run.record_event(
            event_type="REQUEST_STARTED",
            step_id=self._step.id,
            step_name=self._step.name,
            level="info",
            method=request.method,
            attempt=att_num,
            mode=self._step.mode,
            message=f"{request.method} {masked_url} (attempt {att_num})",
        )
        try:
            resp = self._inner.send(request)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self.attempts.append(
                {
                    "attempt": att_num,
                    "status_code": resp.status_code,
                    "duration_ms": elapsed_ms,
                    "error": None,
                }
            )
            lvl = "success" if resp.is_success else "warning"
            self._run.record_event(
                event_type="HTTP_RESPONSE",
                step_id=self._step.id,
                step_name=self._step.name,
                level=lvl,
                method=request.method,
                attempt=att_num,
                http_status=resp.status_code,
                duration_ms=elapsed_ms,
                mode=self._step.mode,
                message=f"HTTP {resp.status_code} received in {elapsed_ms} ms",
            )
            return resp
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self.attempts.append(
                {
                    "attempt": att_num,
                    "status_code": None,
                    "duration_ms": elapsed_ms,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            self._run.record_event(
                event_type="REQUEST_ERROR",
                step_id=self._step.id,
                step_name=self._step.name,
                level="error",
                method=request.method,
                attempt=att_num,
                duration_ms=elapsed_ms,
                mode=self._step.mode,
                message=f"{type(exc).__name__}: {exc}",
            )
            raise

    def close(self) -> None:
        self._inner.close()


class _WorkflowRun:
    """Mutable state of a single running/completed workflow execution."""

    def __init__(
        self,
        *,
        workflow_id: str | None,
        workflow_name: str,
        steps: list[StepConfig],
    ) -> None:
        self.execution_id = f"exec-{uuid.uuid4().hex[:12]}"
        self.workflow_id = workflow_id
        self.workflow_name = workflow_name
        self.steps = steps
        self.lock = threading.RLock()
        self.masker = SecretMasker()

        self.status = (
            "running"  # running | paused | completed | completed_with_failures | stopped | failed
        )
        self.started_at = _iso_now()
        self.ended_at: str | None = None
        self.start_perf = time.perf_counter()
        self.duration_ms: float | None = None
        self.current_step_index: int | None = None

        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.pause_event.set()  # set = unpaused

        # Shared breakers per origin within this execution
        self.origin_breakers: dict[str, CircuitBreaker] = {}
        self.last_breaker_state = "CLOSED"

        self.step_results: list[dict[str, Any]] = [
            {
                "index": i + 1,
                "step_id": s.id,
                "name": s.name,
                "mode": s.mode,
                "url": self.masker.mask_url(s.url),
                "method": s.method,
                "status": "pending",
                "retry_executed": False,
                "attempts": 0,
                "retries": 0,
                "http_status": None,
                "expected_statuses": list(s.expected_statuses),
                "duration_ms": None,
                "recovered": False,
                "fallback_used": False,
                "breaker_state_before": None,
                "breaker_state_after": None,
                "response_preview": "",
                "error": None,
            }
            for i, s in enumerate(steps)
        ]
        self.events: list[dict[str, Any]] = []

        # Live aggregate counters (strictly real runtime values)
        self.total_requests = 0
        self.successful_requests = 0
        self.failed_requests = 0
        self.retry_attempts = 0
        self.recovered_requests = 0
        self.fallback_events = 0

    def record_event(
        self,
        *,
        event_type: str,
        level: str,
        message: str,
        step_id: str | None = None,
        step_name: str | None = None,
        method: str | None = None,
        attempt: int | None = None,
        http_status: int | None = None,
        duration_ms: float | None = None,
        mode: str | None = None,
    ) -> None:
        with self.lock:
            self.events.append(
                {
                    "timestamp": _iso_now(),
                    "event_type": event_type,
                    "level": level,
                    "step_id": step_id,
                    "step_name": step_name,
                    "method": method,
                    "attempt": attempt,
                    "http_status": http_status,
                    "duration_ms": duration_ms,
                    "mode": mode,
                    "message": message,
                }
            )

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            steps_done = sum(
                1 for s in self.step_results if s["status"] in ("completed", "failed", "skipped")
            )
            elapsed = (
                self.duration_ms
                if self.duration_ms is not None
                else round((time.perf_counter() - self.start_perf) * 1000.0, 2)
            )
            modes_used = sorted({s.mode.upper() for s in self.steps})
            return {
                "execution_id": self.execution_id,
                "workflow_id": self.workflow_id,
                "workflow_name": self.workflow_name,
                "status": self.status,
                "started_at": self.started_at,
                "ended_at": self.ended_at,
                "duration_ms": elapsed,
                "current_step_index": self.current_step_index,
                "summary": {
                    "steps_total": len(self.steps),
                    "steps_executed": steps_done,
                    "progress_pct": round((steps_done / len(self.steps)) * 100.0, 1)
                    if self.steps
                    else 0.0,
                    "total_requests": self.total_requests,
                    "successful_requests": self.successful_requests,
                    "failed_requests": self.failed_requests,
                    "retry_attempts": self.retry_attempts,
                    "recovered_requests": self.recovered_requests,
                    "fallback_events": self.fallback_events,
                    "breaker_state": self.last_breaker_state,
                    "modes_used": modes_used,
                },
                "step_results": [dict(r) for r in self.step_results],
                "events": list(self.events),
            }


class WorkflowEngine:
    """Orchestrates sequential workflow runs in background threads with pause/resume/stop."""

    def __init__(self, store: WorkflowStore, mock_registry: MockFaultRegistry) -> None:
        self._store = store
        self._mock_registry = mock_registry
        self._lock = threading.RLock()
        self._active_run: _WorkflowRun | None = None
        self._active_thread: threading.Thread | None = None

    def start_execution(
        self,
        *,
        workflow_id: str | None,
        workflow_name: str,
        steps: list[StepConfig],
        async_mode: bool = True,
    ) -> dict[str, Any]:
        if not steps:
            raise ValueError("Workflow must contain at least one step to execute.")

        with self._lock:
            if self._active_run is not None and self._active_run.status in ("running", "paused"):
                raise ValueError("A workflow execution is already active. Stop or wait for it.")
            # Reset deterministic mock counters at the start of each fresh workflow run
            self._mock_registry.reset()
            run = _WorkflowRun(
                workflow_id=workflow_id,
                workflow_name=workflow_name,
                steps=steps,
            )
            self._active_run = run

        if async_mode:
            thread = threading.Thread(target=self._execute_run, args=(run,), daemon=True)
            self._active_thread = thread
            thread.start()
            return run.snapshot()

        self._execute_run(run)
        return run.snapshot()

    def pause(self) -> dict[str, Any] | None:
        with self._lock:
            run = self._active_run
            if run is None or run.status != "running":
                return run.snapshot() if run else None
            run.pause_event.clear()
            run.status = "paused"
            run.record_event(
                event_type="WORKFLOW_PAUSED",
                level="warning",
                message="Workflow execution paused by user.",
            )
            return run.snapshot()

    def resume(self) -> dict[str, Any] | None:
        with self._lock:
            run = self._active_run
            if run is None or run.status != "paused":
                return run.snapshot() if run else None
            run.status = "running"
            run.pause_event.set()
            run.record_event(
                event_type="WORKFLOW_RESUMED",
                level="info",
                message="Workflow execution resumed by user.",
            )
            return run.snapshot()

    def stop(self) -> dict[str, Any] | None:
        with self._lock:
            run = self._active_run
            if run is None:
                return None
            if run.status in ("running", "paused"):
                run.stop_event.set()
                run.pause_event.set()
                run.record_event(
                    event_type="WORKFLOW_STOP_REQUESTED",
                    level="warning",
                    message="Stop requested; remaining steps will be skipped.",
                )
            return run.snapshot()

    def reset(self) -> None:
        with self._lock:
            if self._active_run is not None and self._active_run.status in ("running", "paused"):
                self._active_run.stop_event.set()
                self._active_run.pause_event.set()
            self._active_run = None
            self._mock_registry.reset()

    def get_active_snapshot(self) -> dict[str, Any] | None:
        with self._lock:
            return self._active_run.snapshot() if self._active_run is not None else None

    def _wait_if_paused(self, run: _WorkflowRun) -> bool:
        """Wait while paused; return False if stop requested."""
        while not run.pause_event.is_set():
            if run.stop_event.is_set():
                return False
            time.sleep(0.05)
        return not run.stop_event.is_set()

    def _execute_run(self, run: _WorkflowRun) -> None:
        run.record_event(
            event_type="WORKFLOW_STARTED",
            level="info",
            message=f"Starting workflow '{run.workflow_name}' ({len(run.steps)} step(s)).",
        )
        aborted = False
        had_failure = False

        try:
            for idx, step in enumerate(run.steps):
                # Enforce global execution duration safety ceiling
                if (time.perf_counter() - run.start_perf) > MAX_WORKFLOW_DURATION_SECONDS:
                    run.record_event(
                        event_type="WORKFLOW_TIMEOUT",
                        level="error",
                        message=f"Workflow exceeded {MAX_WORKFLOW_DURATION_SECONDS}s safety limit.",
                    )
                    aborted = True
                    had_failure = True

                if aborted or not self._wait_if_paused(run):
                    with run.lock:
                        run.step_results[idx]["status"] = "skipped"
                        run.step_results[idx]["error"] = "Skipped due to stop/abort."
                    run.record_event(
                        event_type="STEP_SKIPPED",
                        level="warning",
                        step_id=step.id,
                        step_name=step.name,
                        mode=step.mode,
                        message="Step skipped.",
                    )
                    continue

                if step.delay_before_ms > 0:
                    waited = 0.0
                    target = step.delay_before_ms / 1000.0
                    while waited < target:
                        if run.stop_event.is_set():
                            break
                        chunk = min(0.05, target - waited)
                        time.sleep(chunk)
                        waited += chunk
                    if run.stop_event.is_set():
                        with run.lock:
                            run.step_results[idx]["status"] = "skipped"
                            run.step_results[idx]["error"] = "Skipped due to stop request."
                        continue

                step_ok = self._execute_single_step(run, idx, step)
                if not step_ok:
                    had_failure = True
                    if step.stop_on_failure:
                        aborted = True

            with run.lock:
                if run.stop_event.is_set():
                    run.status = "stopped"
                elif had_failure:
                    run.status = "completed_with_failures"
                else:
                    run.status = "completed"
        except Exception as exc:
            with run.lock:
                run.status = "failed"
            run.record_event(
                event_type="WORKFLOW_FAILED",
                level="error",
                message=f"Unexpected workflow engine error: {type(exc).__name__}: {exc}",
            )
        finally:
            with run.lock:
                run.current_step_index = None
                run.ended_at = _iso_now()
                run.duration_ms = round((time.perf_counter() - run.start_perf) * 1000.0, 2)
            run.record_event(
                event_type="WORKFLOW_COMPLETED",
                level="success" if run.status == "completed" else "warning",
                duration_ms=run.duration_ms,
                message=f"Workflow finished with status '{run.status}' in {run.duration_ms} ms.",
            )
            self._store.save_execution(run.snapshot())

    def _execute_single_step(self, run: _WorkflowRun, idx: int, step: StepConfig) -> bool:
        step_t0 = time.perf_counter()
        origin = _origin(step.url)
        with run.lock:
            run.current_step_index = idx
            run.step_results[idx]["status"] = "running"

        # Share CircuitBreaker per origin across steps within the same workflow run
        cb_cfg = CircuitBreakerConfig(
            enabled=step.cb_enabled,
            failure_threshold=step.cb_failure_threshold,
            recovery_timeout=step.cb_recovery_timeout,
            success_threshold=step.cb_success_threshold,
            window_size=max(10, step.cb_failure_threshold * 2),
        )
        breaker = run.origin_breakers.get(origin)
        if breaker is None:
            breaker = CircuitBreaker(cb_cfg, endpoint=origin)
            run.origin_breakers[origin] = breaker
        breaker_before = breaker.state.name

        with run.lock:
            run.step_results[idx]["breaker_state_before"] = breaker_before

        run.record_event(
            event_type="STEP_STARTED",
            level="info",
            step_id=step.id,
            step_name=step.name,
            method=step.method,
            mode=step.mode,
            message=f"Executing [{step.mode.upper()}] {step.method} {run.masker.mask_url(step.url)}",
        )

        fallback_state = {"used": False}

        def fallback_cb(ctx: FallbackContext) -> Any:
            fallback_state["used"] = True
            with run.lock:
                run.fallback_events += 1
            run.record_event(
                event_type="FALLBACK_EXECUTED",
                level="warning",
                step_id=step.id,
                step_name=step.name,
                method=step.method,
                attempt=ctx.attempt_count,
                mode=step.mode,
                message=f"Fallback served after {type(ctx.error).__name__}: {ctx.error}",
            )
            if step.fallback_payload is not None:
                return step.fallback_payload
            return {
                "degraded": True,
                "fallback": True,
                "step": step.name,
                "original_error": type(ctx.error).__name__,
            }

        inner = HTTPXTransport(verify_ssl=True)
        adapter = _StepRecordingTransport(inner, run, step)
        client = SelfHealingClient(
            base_url=origin,
            timeout=TimeoutConfig(
                connect=step.timeout_connect,
                read=step.timeout_read,
                total=step.timeout_total,
            ),
            retry=RetryConfig(
                max_attempts=step.max_attempts,
                backoff=step.backoff_strategy,  # type: ignore[arg-type]
                base_delay=step.base_delay,
                max_delay=step.max_delay,
                jitter=step.jitter,
                jitter_strategy=step.jitter_strategy,  # type: ignore[arg-type]
            ),
            circuit_breaker=cb_cfg,
            health=HealthConfig(enabled=True, unhealthy_threshold=3, recovery_threshold=1),
            routing=RoutingConfig(strategy="priority", failover_enabled=False),
            rate_limit=RateLimitConfig(
                respect_retry_after=step.respect_retry_after,
                max_retry_after_wait=step.max_retry_after_wait,
            ),
            fallback=FallbackConfig(handler=fallback_cb)
            if step.fallback_enabled
            else FallbackConfig(),
            observability=ObservabilityConfig(metrics_enabled=False, tracing_enabled=False),
            idempotency=IdempotencyConfig(
                enabled=True,
                auto_generate=step.allow_auto_idempotency,
            ),
            transport=adapter,
        )
        # Attach the execution-scoped shared breaker for genuine cross-step FSM state
        client._circuit_breakers[origin] = breaker

        def on_retry(req: TransportRequest, attempt: int, delay: float, reason: Any) -> None:
            delay_ms = round(float(delay) * 1000.0, 2)
            run.record_event(
                event_type="RETRY_SCHEDULED",
                level="warning",
                step_id=step.id,
                step_name=step.name,
                method=req.method,
                attempt=attempt,
                duration_ms=delay_ms,
                mode=step.mode,
                message=f"Retry #{attempt} after {delay_ms:.0f} ms backoff ({reason})",
            )

        def on_circuit_open(endpoint: str) -> None:
            run.record_event(
                event_type="CIRCUIT_OPEN",
                level="error",
                step_id=step.id,
                step_name=step.name,
                method=step.method,
                mode=step.mode,
                message=f"Circuit breaker OPEN for {endpoint}",
            )

        client._observability.add_listener("on_retry", on_retry)
        client._observability.add_listener("on_circuit_open", on_circuit_open)

        headers = dict(step.headers)
        if step.idempotency_key:
            headers["Idempotency-Key"] = step.idempotency_key

        http_status: int | None = None
        response_preview = ""
        error_msg: str | None = None
        step_status = "failed"
        recovered = False

        try:
            resp = client.request(
                method=step.method,
                path_or_url=step.url,
                headers=headers or None,
                json=step.json_body if step.method in ("POST", "PUT", "PATCH") else None,
            )
            http_status = resp.status_code
            response_preview = resp.text()[:320]
            if fallback_state["used"] or resp.degraded:
                step_status = "completed"
            elif resp.status_code in step.expected_statuses:
                step_status = "completed"
                if len(adapter.attempts) > 1:
                    recovered = True
            else:
                step_status = "failed"
                error_msg = (
                    f"Unexpected HTTP status {resp.status_code} "
                    f"(expected {step.expected_statuses})."
                )
        except CircuitOpenError as exc:
            error_msg = f"CircuitOpenError: {exc}"
            step_status = "failed"
            run.record_event(
                event_type="CIRCUIT_FAST_FAIL",
                level="error",
                step_id=step.id,
                step_name=step.name,
                method=step.method,
                mode=step.mode,
                message=str(exc),
            )
        except Exception as exc:
            error_msg = f"{type(exc).__name__}: {exc}"
            step_status = "failed"
        finally:
            client.close()

        breaker_after = breaker.state.name
        if breaker_after != breaker_before:
            run.record_event(
                event_type="CIRCUIT_TRANSITION",
                level="warning" if breaker_after != "OPEN" else "error",
                step_id=step.id,
                step_name=step.name,
                method=step.method,
                mode=step.mode,
                message=f"Circuit state changed: {breaker_before} → {breaker_after}",
            )

        elapsed_ms = round((time.perf_counter() - step_t0) * 1000.0, 2)
        attempt_count = len(adapter.attempts)
        retry_count = max(0, attempt_count - 1)

        with run.lock:
            run.last_breaker_state = breaker_after
            run.total_requests += attempt_count
            run.retry_attempts += retry_count
            if step_status == "completed":
                run.successful_requests += 1
                if recovered:
                    run.recovered_requests += 1
            else:
                run.failed_requests += 1

            res = run.step_results[idx]
            res.update(
                {
                    "status": step_status,
                    "retry_executed": retry_count > 0,
                    "attempts": attempt_count,
                    "retries": retry_count,
                    "http_status": http_status,
                    "duration_ms": elapsed_ms,
                    "recovered": recovered,
                    "fallback_used": fallback_state["used"],
                    "breaker_state_after": breaker_after,
                    "response_preview": response_preview,
                    "error": error_msg,
                }
            )

        run.record_event(
            event_type="STEP_COMPLETED" if step_status == "completed" else "STEP_FAILED",
            level="success" if step_status == "completed" else "error",
            step_id=step.id,
            step_name=step.name,
            method=step.method,
            attempt=attempt_count or None,
            http_status=http_status,
            duration_ms=elapsed_ms,
            mode=step.mode,
            message=(
                f"{'Recovered' if recovered else ('Fallback' if fallback_state['used'] else 'Completed')} "
                f"in {elapsed_ms} ms (HTTP {http_status})"
                if step_status == "completed"
                else f"Failed: {error_msg}"
            ),
        )
        return step_status == "completed"
