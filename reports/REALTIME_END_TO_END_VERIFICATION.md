# Real-Time End-to-End Verification Report

**Project:** Self-Healing API Resilience Package (`self-healing-api` v0.1.0)  
**Date:** 2026-12-25  
**Scope:** End-to-end diagnosis and verification only — no source files, UI framework, or dashboard layout were modified.  
**Environment:** Windows 11 (`10.0.26300-SP0`), Python `3.14.3` (64-bit), 12 CPUs, `httpx 0.28.1`, `pytest 8.4.2`, `coverage 7.16.0`, `mypy 2.3.1`, `ruff 0.16.6`, `pip-audit 2.10.1`, `build 1.6.0`.

> **Final Verdict: `PASS WITH LIMITATIONS`**  
> Core request execution, retries, `Retry-After` handling, timeouts, circuit breaker `OPEN`/`HALF_OPEN` transitions, failover, fallback, live public API execution, concurrent backend accounting, `mypy`, and 275 automated tests (99.91% coverage) pass. However, several real defects and real-time gaps were discovered (most notably POST retry rejection even with an explicit `Idempotency-Key`, stale `CircuitBreaker.consecutive_failures`, blocking mid-flight dashboard polling, shared breaker across unrelated origins in the demo server, formatting drift, `pip-audit` vulnerabilities, and missing `setuptools` for `--no-isolation` builds).

---

## 1. Features Verified Successfully

- **Real public API execution** through `control_center_server.py` → `SelfHealingClient` → `https://jsonplaceholder.typicode.com/todos/1` returned genuine HTTP `200` and payload.
- **9 of 10 failure-recovery scenarios** verified against controlled local mock HTTP servers (`ThreadingHTTPServer`):
  - HTTP `200` normal request
  - Temporary HTTP `503` → retry with jitter → HTTP `200`
  - Persistent HTTP `503` → retries exhausted → `RetryExhaustedError`
  - HTTP `429` with `Retry-After: 1` → delayed `1000 ms` → HTTP `200`
  - Timeout (`read=0.25s` vs `0.8s` slow mock) → aborted and retried → `RetryExhaustedError`
  - Circuit breaker `OPEN` state → fast-failed with `0` network calls
  - `HALF_OPEN` recovery → single canary probe → returned to `CLOSED`
  - Endpoint failover (`primary` `503` → `secondary` `200`)
  - Configured fallback (`FallbackHandler` returned `degraded=True`, HTTP `200`)
- **Control Center empty state**: `total_requests=0`, `success_rate_pct=null`, `avg_pipeline_ms=null`, `system_health="Idle"`, `history=[]`.
- **Control Center concurrency**: 10 simultaneous `POST /api/request` calls completed with `0` errors, `10` recorded requests, `100.0%` success rate, and `10` history entries.
- **Network vs. package overhead separation**: For an `800 ms` slow request, `total_pipeline_ms` was `805.25 ms`, `transport_ms` was `804.57 ms`, leaving `0.68 ms` non-transport pipeline overhead.
- **Automated suite & typing**: `pytest` (`275 passed`, `99.91%` statement+branch coverage) and `mypy src/` (`0 issues` in 45 files) passed.

---

## 2. Features That Failed / Gaps Identified

| Area | Check | Result | Root Cause |
|---|---|---|---|
| Scenario 10 | POST retry with explicit `Idempotency-Key` header | **FAIL** | `sync_client.py` and `async_client.py` pass `is_idempotent=self._idempotency_guard.is_idempotent_method(method)` to `RetryEngine.evaluate()`, ignoring an already-present `Idempotency-Key` header (or `auto_generate=True`). `POST /idemp-post` aborted after 1 attempt with `RetryExhaustedError`. |
| Circuit Breaker | `CircuitBreaker.consecutive_failures` property | **FAIL** | Returns `0` even after failures trip the breaker (`window_failures=2`, `consecutive_failures=0`). Property lines `103-104` in `breaker.py` are also the only 2 uncovered lines in the package. |
| Control Center | Per-origin circuit breaker isolation | **FAIL** | `control_center_server.py` shares the primary breaker keyed to `self.base_url` with unrelated origins. Tripping the demo breaker fast-fails external URL requests (`shared_breaker_blocks_other_origins=true`). |
| Control Center | True mid-flight real-time streaming | **LIMITATION** | Uses request/response JSON + `1.5s` polling rather than SSE/WebSocket. Holding `self.lock` (`RLock`) across `execute_request()` blocked `/api/state` polling for `663.5 ms` during an `800 ms` request. |
| Frontend | Multi-tab live sync | **LIMITATION** | `startLivePoll()` in `frontend/index.html` refreshes only header health and breaker cooldown, not KPIs/charts/events initiated from another tab. |
| Ruff check | `src/ tests/` | **FAIL** | 1 error: `E501` line length (`116 > 100`) at `src/self_healing_api/client/events.py:18`. |
| Ruff check | `control_center_server.py` | **FAIL** (default rules) | Line-length (`E501`) and `print` (`T201`) warnings; passes non-length/print subset (`E,W,F,B,C4,UP,S,RUF --ignore E501`). |
| Ruff format | `ruff format --check src/ tests/` | **FAIL** | `34 files would be reformatted, 41 files already formatted`. |
| Security scan | `pip-audit --skip-editable` | **FAIL** | `102` known vulnerabilities across `8` installed packages in `.venv` (`certifi 2026.7.22`, `docutils 0.23`, `filelock 3.32.5`, `msgpack 1.2.2`, `pillow 12.3.0`, `pip 25.3`, `pytest 8.4.2`, `urllib3 2.7.0`). Only `certifi` is a transitive dependency of core runtime dependency `httpx`. |
| Package build | `python -m build --no-isolation` | **FAIL** | `BackendUnavailable: Cannot import 'setuptools.build_meta'` (`setuptools` not installed in `.venv`). Pre-existing artifacts in `dist/` (`self_healing_api-0.1.0-py3-none-any.whl`, `66282` bytes; `.tar.gz`, `53754` bytes) are from `2026-10-05`. |

---

## 3. Captured Test Logs & Evidence

### A. Automated Suite & Coverage
```text
pytest --cov=src/self_healing_api --cov-branch --cov-report=term-missing -q
TOTAL: 1741 stmts, 2 miss, 424 branches, 0 partial -> 99% (99.91% total coverage; required >= 80.0%)
Missing: src/self_healing_api/circuit_breaker/breaker.py lines 103-104
275 passed, 1 warning in 12.96s
PYTEST_COV_EXIT=0
```
*(The 1 warning is the expected `UserWarning` from `tests/unit/test_idempotency.py::TestIdempotencyGuard::test_auto_generate_key_on_retry`.)*

### B. Static Analysis, Formatting, Security & Build
```text
mypy src/                    -> Success: no issues found in 45 source files (MYPY_EXIT=0)
ruff check src/ tests/       -> 1 error (E501 in src/self_healing_api/client/events.py:18)
ruff format --check src/ tests/ -> 34 files would be reformatted, 41 files already formatted
pip-audit --skip-editable    -> Found 102 known vulnerabilities in 8 packages (PIP_AUDIT_EXIT=1)
python -m build --no-isolation -> ERROR Backend 'setuptools.build_meta' is not available (BUILD_EXIT=1)
```

---

## 4. Real vs. Simulated API Scenarios

| Scenario | Type | Target | Evidence |
|---|---|---|---|
| Public GET request | **REAL** | `https://jsonplaceholder.typicode.com/todos/1` | HTTP `200`, `313.4 ms`, `simulated: false`, real JSON payload returned via live `http://127.0.0.1:8000/api/request`. |
| 1. Normal HTTP 200 | **SIMULATED (local mock)** | `/ok` | `passed: true`, HTTP `200`, `mock_hits: 1`, `10.78 ms` |
| 2. Temp 503 → 200 | **SIMULATED (local mock)** | `/temp503` | `passed: true`, HTTP `200`, `mock_hits: 2`, retry delay `56.75 ms`, `93.19 ms` |
| 3. Persistent 503 | **SIMULATED (local mock)** | `/persist503` | `passed: true`, `RetryExhaustedError`, `mock_hits: 3`, delays `[50.0, 100.0] ms` |
| 4. HTTP 429 + `Retry-After` | **SIMULATED (local mock)** | `/ratelimit429` | `passed: true`, HTTP `200`, `mock_hits: 2`, delay `1000.0 ms`, `1010.74 ms` |
| 5. Timeout | **SIMULATED (local mock)** | `/slow` (`0.8s` vs `0.25s` read timeout) | `passed: true`, `RetryExhaustedError` (`Read timeout after 0.25s`), `mock_hits: 2`, `574.32 ms` |
| 6. Breaker OPEN | **SIMULATED (local mock)** | `/persist503` then `/ok` | `passed: true` for fast-fail (`network_calls_while_open: 0`); **bug**: `consecutive_failures_property: 0` while `window_failures: 2` |
| 7. HALF_OPEN recovery | **SIMULATED (local mock)** | `/ok` after `0.5s` cooldown | `passed: true`, `state_before_probe: HALF_OPEN`, HTTP `200`, `state_after_probe: CLOSED` |
| 8. Endpoint failover | **SIMULATED (local mock)** | Primary `/secondary-only` (`503`) → Secondary (`200`) | `passed: true`, hits: `["primary:/secondary-only", "secondary:/secondary-only"]` |
| 9. Configured fallback | **SIMULATED (local mock)** | `/persist503` with `FallbackConfig(handler=...)` | `passed: true`, HTTP `200`, `degraded: true`, `attempts: 2`, `err: "RetryExhaustedError"` |
| 10. Idempotent POST retry | **SIMULATED (local mock)** | `/idemp-post` with `Idempotency-Key: verify-key-abc-123` | **FAIL**: aborted on attempt 1 with `RetryExhaustedError`; server saw key only once |

---

## 5. Request & Response Evidence (Real Public API)

Request sent to live Control Center server (`http://127.0.0.1:8000/api/request`):
```json
{
  "url": "https://jsonplaceholder.typicode.com/todos/1",
  "method": "GET",
  "max_attempts": 3,
  "timeout_s": 5.0
}
```

Response received (HTTP `200`):
```json
{
  "meta": {
    "name": "Self-Healing API Resilience Mesh",
    "version": "0.1.0",
    "backend_connected": true,
    "mode": "live_python_sdk",
    "system_health": "Healthy",
    "server_time": "2026-12-25T17:28:57.989+05:30",
    "demo_base_url": "http://127.0.0.1:8000"
  },
  "last_response": {
    "request_id": "req-1798199937674",
    "url": "https://jsonplaceholder.typicode.com/todos/1",
    "method": "GET",
    "status_code": 200,
    "outcome": "success",
    "degraded": false,
    "simulated": false,
    "attempts": 1,
    "retries": 0,
    "pipeline_ms": 313.4,
    "selected_endpoint": "https://jsonplaceholder.typicode.com",
    "failover_occurred": false,
    "payload_preview": "{\n  \"userId\": 1,\n  \"id\": 1,\n  \"title\": \"delectus aut autem\",\n  \"completed\": false\n}",
    "error": null
  },
  "kpis": {
    "total_requests": 1,
    "success_rate_pct": 100.0,
    "auto_healed": 0,
    "retries_executed": 0,
    "fallbacks_used": 0,
    "failures": 0,
    "avg_pipeline_ms": 313.4
  }
}
```

---

## 6. Dashboard Accuracy & Real-Time Delivery Audit

- **Verified accurate:**
  - Empty state displays `—` / `null` (no fabricated `100%` or baseline latency).
  - Request count, success rate, retry count, and history length matched actual execution (`10/10` under concurrent load).
  - Backoff and `Retry-After` durations are captured from real `ObservabilityManager` `on_retry` events.
  - Network duration (`transport_ms`) is tracked separately from `total_pipeline_ms` (`804.57 ms` vs `805.25 ms`, `0.68 ms` non-transport overhead).
  - Backend-offline condition explicitly switches the UI to **Standalone Mode** with a warning banner and `SIMULATED` badges.
- **Not verified via browser screenshots:** Automated Chrome UI screenshots could not be captured because Chrome remote debugging was unavailable (`DevToolsActivePort` not found).
- **Real-time delivery mechanism (verified from code + timing test):**
  - Event delivery is **HTTP request/response JSON + `1.5s` `setInterval` polling**, **not** SSE or WebSocket streaming.
  - During an `800 ms` request, `GET /api/state` waited `663.5 ms` because `self.lock` (`RLock`) is held across `execute_request()`.
  - Therefore, running pipeline steps are **not** streamed mid-flight while retries/sleeps are executing; the full trace arrives when the request finishes.

---

## 7. Runtime & Performance Measurements (Controlled Local Server)

**Methodology:** Local loopback (`127.0.0.1`) Python `ThreadingHTTPServer` serving `GET /fast` (`{"ok": true}`), `10` warmup iterations followed by `100` timed iterations per sync client, `20` concurrent requests for async, and `tracemalloc` around the 100-iteration sync run.

| Metric | Direct `httpx.Client` | `SelfHealingClient` (sync) | Delta / Notes |
|---|---:|---:|---:|
| Mean latency | `2.469 ms` | `6.772 ms` | `+4.303 ms` |
| P50 latency | `2.269 ms` | `6.615 ms` | `+4.346 ms` |
| P95 latency | `4.686 ms` | `8.661 ms` | `+3.975 ms` |
| P99 latency | `5.396 ms` | `10.382 ms` | `+4.986 ms` |
| Throughput | `81.4 req/s` | `58.3 req/s` | `-23.1 req/s` |
| Memory (`tracemalloc`, 100 reqs) | — | `672.9 KB` current / `869.7 KB` peak | — |
| Async concurrency (20 concurrent) | — | `1301.63 ms` total (`15.4 req/s`), P50 `740.216 ms`, P95 `857.185 ms`, P99 `1134.867 ms` | Caveat below |

*Caveat:* Because the local mock target is Python's stdlib `ThreadingHTTPServer` on Windows loopback, the 20-request concurrent burst reflects server-side thread/accept queuing rather than pure async client ceiling.

---

## 8. Bugs Discovered & Proposed Fixes (Not Yet Applied)

No source code was altered during this verification run, per instructions. Recommended fixes in priority order:

1. **Allow retries on non-idempotent methods when an idempotency key is present** (`src/self_healing_api/client/sync_client.py`, `src/self_healing_api/client/async_client.py`): Compute `is_idempotent` as `self._idempotency_guard.is_idempotent_method(method) or has_key or auto_generate` (matching `IdempotencyGuard` semantics) and add regression tests for POST retry with explicit `Idempotency-Key`.
2. **Maintain `CircuitBreaker._consecutive_failures`** (`src/self_healing_api/circuit_breaker/breaker.py`): Increment on `record_failure()`, reset to `0` on `record_success()`, `_transition_to_closed()`, and `reset()`. Add unit tests covering lines `103-104` to reach `100%` coverage.
3. **Isolate breakers per endpoint origin & release lock during HTTP I/O** (`control_center_server.py`): Track separate `CircuitBreaker` instances per origin instead of sharing `self.base_url`, and release `self.lock` around `req_client.request(...)` so `/api/state` (or an SSE stream) updates live during slow retries/timeouts.
4. **Upgrade dependencies flagged by `pip-audit`**: Priority upgrade `certifi` (`>=2026.10.18`), plus dev/tooling packages (`pytest`, `pillow`, `urllib3`, `filelock`, `docutils`, `msgpack`, `pip`).
5. **Formatting & build hygiene**: Run `ruff format src/ tests/`, wrap line 18 in `src/self_healing_api/client/events.py`, and install `setuptools` in `.venv` (or run `python -m build` with network isolation enabled) to verify clean wheel/sdist builds.

---

## 9. Remaining Limitations

- **Per-process in-memory state:** `CircuitBreaker` and `HealthTracker` do not synchronize across multiple worker processes (e.g., multi-worker Gunicorn/Uvicorn) without an external store such as Redis.
- **Blocking sleeps in sync client:** `SelfHealingClient` calls `time.sleep()` during retries and `Retry-After` waits; concurrent workloads should use `AsyncSelfHealingClient`.
- **Static-only deploys:** `vercel.json` and `netlify.toml` deploy only `frontend/` with no Python backend, so hosted previews run in Standalone Mode.
- **Visual browser audit:** Screenshot/viewport verification requires Chrome remote debugging to be enabled.

---

## 10. Final Verdict

**Initial Diagnosis Verdict:** `PASS WITH LIMITATIONS`  
**Post-Fix Verdict:** **`PASS WITH LIMITATIONS`** *(all core code, retry, breaker, isolation, mid-flight polling, lint, format, and runtime `certifi` issues are fixed and verified; remaining items are architectural/hosting notes and dev-only package CVEs listed below).*

---

## 11. Post-Fix Re-Verification Summary (2026-12-25)

### Fixes Applied
1. **`IdempotencyGuard.is_safe_to_retry()` + client wiring** (`src/self_healing_api/idempotency/guard.py`, `src/self_healing_api/client/sync_client.py`, `src/self_healing_api/client/async_client.py`) — `POST`/`PATCH` retries are now permitted when an explicit `Idempotency-Key` header is present or `auto_generate=True`, and blocked when missing in strict mode.
2. **`CircuitBreaker._consecutive_failures` tracking** (`src/self_healing_api/circuit_breaker/breaker.py`) — Properly incremented in `record_failure()` and reset to `0` in `record_success()`, `_transition_to_closed()`, and `reset()`.
3. **Per-origin breakers + non-blocking mid-flight I/O + thread-local traces** (`control_center_server.py`) — Demo breaker trips no longer block unrelated external URLs; `self.lock` is released during HTTP I/O; `active_trace` uses `threading.local()`; `add_event()` guards deque writes with `self.lock`; `clear_history()` resets all per-origin breakers.
4. **Multi-tab live sync** (`frontend/index.html`) — `startLivePoll()` now refreshes full dashboard state whenever `total_requests`, `events.length`, or `circuit_breaker.state` changes.
5. **Lint & formatting** — Wrapped line 18 of `src/self_healing_api/client/events.py` and formatted `src/` and `tests/` (`34` files reformatted).
6. **Regression tests** — Added tests in `tests/unit/test_idempotency.py` and `tests/unit/test_circuit_breaker.py`.
7. **Core runtime TLS bundle** — Upgraded `certifi` from `2026.7.22` to `2026.11.20`.

### Re-Verification Results
| Check | Before | After |
|---|---|---|
| Failure-recovery scenarios (controlled local mock) | `9/10` passed | **`10/10` passed** (`POST` retry with `Idempotency-Key` preserved across both attempts) |
| `CircuitBreaker.consecutive_failures` | `0` (bug) | **`2`** (matches `window_failures: 2`) |
| Shared breaker blocking other origins | `true` (bug) | **`false`** (per-origin isolation) |
| `/api/state` wait during `800 ms` request | `663.5 ms` | **`5.34 ms`** |
| `pytest --cov=src/self_healing_api --cov-branch` | `275 passed`, `99.91%` | **`278 passed`, `100.00%`** (`1754/1754` stmts, `428/428` branches) |
| `mypy src/` | `0` issues | **`0` issues** (45 files) |
| `ruff check src/ tests/` | `1` error (`E501`) | **`All checks passed!`** |
| `ruff format --check src/ tests/` | `34` to reformat | **`75 files already formatted`** |
| Live public API (`jsonplaceholder.typicode.com/todos/1`) | HTTP `200`, `313.4 ms` | **HTTP `200`, `220.73 ms`, `Healthy`** |
| `certifi` (core transitive dep) | `2026.7.22` (flagged) | **`2026.11.20`** |

### Remaining Non-Blocking Notes Before Production Launch
- **Hosting architecture:** `vercel.json` / `netlify.toml` deploy only static `frontend/` (Standalone Mode). To run the live Python SDK dashboard in production, host `control_center_server.py` (or a production ASGI/WSGI wrapper) separately.
- **Multi-worker state:** Circuit breaker and health tracking remain in-memory per Python process (use Redis or a shared store if scaling horizontally across multiple workers).
- **Dev-tooling CVEs & `setuptools`:** Non-runtime dev/tooling packages in `.venv` (`pip`, `pytest`, `pillow`, `urllib3`, `filelock`, `docutils`, `msgpack`) were not bulk-upgraded to avoid destabilizing unrelated tools; `pip-audit` should be re-run after upgrading those in your CI/release environment.
- **Browser screenshot audit:** Enable Chrome remote debugging (`chrome://inspect/#remote-debugging`) if automated visual viewport checks are desired.
