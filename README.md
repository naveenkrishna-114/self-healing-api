<div align="center">

# Self-Healing API Resilience Mesh

**Production-grade Python resilience middleware with a live Developer Control Center, automatic HTTP method detection, and a visual branching Workflow Builder.**

[![Live Demo](https://img.shields.io/badge/Live%20Demo-Render-22d3ee?style=for-the-badge&logo=render&logoColor=white)](https://self-healing-api-mesh.onrender.com/)
[![Workflow Builder](https://img.shields.io/badge/Workflow%20Builder-Visual%20Graph-3b82f6?style=for-the-badge)](https://self-healing-api-mesh.onrender.com/workflow-builder)
[![CI](https://github.com/naveenkrishna-114/self-healing-api/actions/workflows/tests.yml/badge.svg?style=for-the-badge)](https://github.com/naveenkrishna-114/self-healing-api/actions/workflows/tests.yml)

![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.14-blue?style=flat-square)
![Coverage](https://img.shields.io/badge/coverage-100%25%20branch-10b981?style=flat-square)
![Tests](https://img.shields.io/badge/tests-290%20passing-10b981?style=flat-square)
![Mypy](https://img.shields.io/badge/mypy-strict-6366f1?style=flat-square)
![Ruff](https://img.shields.io/badge/linter-ruff-0ea5e9?style=flat-square)
![License](https://img.shields.io/badge/license-MIT-slate?style=flat-square)

[Live Control Center](https://self-healing-api-mesh.onrender.com/) · [Visual Workflow Builder](https://self-healing-api-mesh.onrender.com/workflow-builder) · [Verification Report](reports/REALTIME_END_TO_END_VERIFICATION.md) · [Documentation](docs/)

</div>

---

> **Render Free Tier Note:** The live demo may take ~30–50 seconds to wake up on the first request after inactivity. Subsequent requests respond immediately.

## Overview

Modern applications depend heavily on internal microservices, third-party SaaS APIs, payment gateways, webhooks, and AI/LLM endpoints. Transient `5xx` errors, `429` rate limits, slow connections, and sudden outages can cascade quickly without standardized resilience.

**Self-Healing API Resilience Mesh** (`self-healing-api`) wraps any HTTP/HTTPS dependency with reusable, thread-safe, zero-surprise resilience policies — requiring only **`httpx`** at runtime.

---

## Architecture

```mermaid
flowchart LR
    App["Developer App"] --> Client["SelfHealingClient / AsyncSelfHealingClient"]
    Client --> Val["Config Validator & Timeout Policy"]
    Val --> Router["Health-Aware Router"]
    Router --> CB["Circuit Breaker (CLOSED / OPEN / HALF_OPEN)"]
    CB --> Idem["Idempotency Guard"]
    Idem --> Transport["HTTPXTransport"]
    Transport --> API["HTTP / HTTPS API"]

    Transport -. "5xx / 429 / Timeout" .-> Retry["Retry Engine + Backoff + Jitter"]
    Retry -. "Retry-After" .-> RL["Rate-Limit Handler"]
    CB -. "OPEN / Exhausted" .-> FB["Failover / Fallback Handler"]
    Client --> Obs["Observability + SecretMasker"]
```

---

## Core Features

| Capability | Description |
|---|---|
| **Configurable Timeouts** | Strict `connect`, `read`, and `total` deadline enforcement via monotonic clock |
| **Retry + Backoff + Jitter** | Exponential, linear, and fixed backoff with `full`, `equal`, and `decorrelated` jitter |
| **Circuit Breaker FSM** | Thread-safe `CLOSED → OPEN → HALF_OPEN` state machine with sliding window & `consecutive_failures` tracking |
| **Error Classification** | Distinguishes retryable (`5xx`, `429`, timeouts) from permanent (`400`, `401`, `403`, `404`) errors |
| **Rate-Limit Awareness** | Honors RFC `Retry-After` headers on HTTP `429` with configurable wait caps |
| **Health-Aware Routing** | Passive health tracking and automatic failover to healthy secondary endpoints |
| **Fallback Handling** | Custom callable handler, cached last-good response, or static degraded payload |
| **Idempotency Safeguards** | Reuses explicit `Idempotency-Key` headers safely across `POST`/`PATCH` retries (blocks unsafe unkeyed retries in strict mode) |
| **Secret Masking** | Redacts `Authorization`, `X-Api-Key`, `Cookie`, and credential query params (`api_key`, `token`, etc.) with `***MASKED***` |
| **Observability Hooks** | Event listeners, structured spans, and optional Prometheus / OpenTelemetry extras |
| **Schema Compatibility** | Versioned mapping rules with non-bypassable approval gate for AI-assisted suggestions |

---

## Interactive Developer Tools

| Tool | Live URL | Local Command | Highlights |
|---|---|---|---|
| **Developer Control Center** | [Open Live →](https://self-healing-api-mesh.onrender.com/) | `python control_center_server.py --port 8000` | Live KPIs, pipeline node inspector, topology, circuit breaker FSM, masked event stream, SVG analytics, deterministic `/demo/*` fault playground |
| **Automatic HTTP Method Detection** | Built into Control Center | `POST /api/detect-methods` | Read-only discovery via OpenAPI/Swagger, RFC `Allow`, and labeled CORS `Access-Control-Allow-Methods` fallback |
| **Visual Workflow Builder** | [Open Live →](https://self-healing-api-mesh.onrender.com/workflow-builder) | `python -m workflow_builder.server --port 8010` | Branching node-graph canvas, draggable nodes, light/dark toggle, 8 templates, isolated SQLite storage, JSON/CSV report exports |
| **Live URL CLI Tester** | — | `python test_website.py https://httpbin.org/get` | Test any external endpoint directly from the terminal through `SelfHealingClient` |

---

## Installation

```bash
# Core package (single runtime dependency: httpx)
pip install self-healing-api

# Optional observability / AI extras
pip install "self-healing-api[opentelemetry]"
pip install "self-healing-api[prometheus]"
pip install "self-healing-api[ai]"
pip install "self-healing-api[full]"

# Local development
pip install -e ".[dev]"
```

---

## Quick Start

### Synchronous Client

```python
from self_healing_api import (
    CircuitBreakerConfig,
    RetryConfig,
    SelfHealingClient,
    TimeoutConfig,
)

with SelfHealingClient(
    base_url="https://api.example.com",
    timeout=TimeoutConfig(connect=3.0, read=10.0, total=30.0),
    retry=RetryConfig(max_attempts=3, backoff="exponential", jitter=True),
    circuit_breaker=CircuitBreakerConfig(
        enabled=True,
        failure_threshold=5,
        recovery_timeout=30.0,
    ),
) as client:
    response = client.get("/data")
    print(response.status_code, response.json())

    # Non-idempotent POST retries safely when an explicit Idempotency-Key is supplied
    created = client.post(
        "/orders",
        headers={"Idempotency-Key": "order-1001"},
        json={"item": "mesh-plan"},
    )
```

### Asynchronous Client

```python
import asyncio
from self_healing_api import AsyncSelfHealingClient, RetryConfig

async def main() -> None:
    async with AsyncSelfHealingClient(
        base_url="https://api.example.com",
        retry=RetryConfig(max_attempts=3, backoff="exponential", jitter=True),
    ) as client:
        resp = await client.get("/health")
        print(resp.status_code, resp.text())

asyncio.run(main())
```

---

## Verified Quality & Evidence

Full verification logs and benchmark methodology are documented in [reports/REALTIME_END_TO_END_VERIFICATION.md](reports/REALTIME_END_TO_END_VERIFICATION.md).

| Check | Result |
|---|---|
| Core test suite (`pytest --cov --cov-branch`) | **286 passed**, **0 warnings**, **100.00% coverage** (`1,754` statements, `428` branches) |
| Isolated Workflow Builder tests | **4/4 passed** (CRUD, SQLite persistence, breaker FSM, timeout fallback, idempotent POST, exports) |
| Static typing (`mypy` strict) | **0 issues** across `56` source files |
| Lint & format (`ruff check` + `ruff format --check`) | **0 issues** across `88` Python files |
| Package build (`python -m build --no-isolation`) | Clean wheel & sdist (`0` deprecation warnings) |
| Controlled mock recovery suite | **10/10 scenarios passed** (200, 503 recovery, persistent 503, 429 `Retry-After`, timeout, breaker `OPEN`, `HALF_OPEN → CLOSED`, failover, fallback, idempotent POST) |

---

## Project Structure

```text
self-healing-api/
├── src/self_healing_api/      # Core reusable Python package
│   ├── circuit_breaker/       # CLOSED / OPEN / HALF_OPEN state machine
│   ├── client/                # SelfHealingClient, AsyncSelfHealingClient, stats, events
│   ├── compatibility/         # Schema mapping & approval gate
│   ├── config/                # Frozen dataclass configs & eager validation
│   ├── errors/                # Exception hierarchy & ErrorClassifier
│   ├── fallback/              # Callable, cache, and static fallbacks
│   ├── health/                # Passive endpoint health tracker
│   ├── idempotency/           # IdempotencyGuard & retry safety checks
│   ├── observability/         # Event listeners, OTel/Prometheus hooks
│   ├── rate_limit/            # HTTP 429 Retry-After handler
│   ├── retry/                 # RetryEngine, backoff strategies, jitter
│   ├── routing/               # Health-aware router & failover
│   ├── timeout/               # Connect, read, and total timeout policy
│   ├── transport/             # AbstractTransport, HTTPXTransport, FakeTransport
│   └── utils/                 # Clock, UUID helpers, SecretMasker
├── control_center_server.py   # Unified local/cloud server (:8000 / Render)
├── method_detector.py         # Safe read-only HTTP method discovery
├── frontend/                  # Developer Control Center web UI
├── workflow_builder/          # Isolated visual branching Workflow Builder + tests
├── tests/                     # Unit, integration, concurrency, security, chaos, perf tests
├── examples/                  # Runnable SDK usage examples
├── reports/                   # Real-time end-to-end verification report
├── docs/                      # Architecture, configuration, runbook, API reference
├── render.yaml                # One-click Render Blueprint (free tier)
├── Procfile                   # Railway / Heroku start command
└── test_website.py            # Live URL CLI tester
```

---

## Development & Testing

```bash
# Run full core suite with branch coverage
pytest --cov=src/self_healing_api --cov-branch

# Run isolated Workflow Builder tests
pytest workflow_builder/tests/test_workflow_builder.py -v

# Lint, format, and type-check
ruff check src/ tests/ control_center_server.py method_detector.py workflow_builder/
ruff format --check src/ tests/ control_center_server.py method_detector.py workflow_builder/
mypy src/ method_detector.py control_center_server.py workflow_builder/ --ignore-missing-imports

# Build wheel & source distribution
python -m build --no-isolation
```

---

## Deploy Your Own Live Instance

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/naveenkrishna-114/self-healing-api)

1. Click **Deploy to Render** above (reads [render.yaml](render.yaml) with `plan: free`, `healthCheckPath: /api/health`).
2. Or manually create a Python **Web Service** with:
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `python control_center_server.py`
   - **Env Var:** `PYTHON_VERSION=3.12.7`

---

## Safety Guarantees & Known Scope

- **No infinite retries or retry storms** — bounded `max_attempts`, backoff with jitter, and circuit breaking.
- **No secret leakage** — credentials redacted before logs, events, or exported reports.
- **No unapproved AI changes** — schema suggestions require explicit approval.
- **Single-process state** — circuit breaker & health state live in memory per Python worker (add Redis when scaling horizontally across multiple workers).
- **HTTP/HTTPS focus** — supports REST, GraphQL-over-HTTP, webhooks, and AI HTTP APIs (use a custom `AbstractTransport` for non-HTTP protocols).

---

## Contributing & Security

- Contributions welcome — see [CONTRIBUTING.md](CONTRIBUTING.md).
- To report a security issue, see [SECURITY.md](SECURITY.md).
- Release history — see [CHANGELOG.md](CHANGELOG.md).

## License

MIT License — see [LICENSE](LICENSE) for details.
