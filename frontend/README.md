# Self-Healing API Mesh — Developer Control Center

This directory contains the Developer Control Center dashboard for the **Self-Healing API Resilience Package** (`self-healing-api`).

**Live URL:** https://self-healing-api-mesh.onrender.com/  
**Workflow Builder:** https://self-healing-api-mesh.onrender.com/workflow-builder

## Features

- **Real Backend Integration**: Connects to `control_center_server.py` (backed directly by `SelfHealingClient`, `CircuitBreaker`, `HealthTracker`, `ObservabilityManager`, and `SecretMasker`). Falls back clearly to **Standalone Mode** when opened without the Python server.
- **Dynamic Header & KPIs**: Live package version, backend connection status, system health (`Idle` / `Healthy` / `Degraded` / `Open`), and 6 KPI cards that show `—` until real requests run.
- **API Request Control Center**: Endpoint URL, HTTP method, max retries, timeout, presets (`JSONPlaceholder`, `GitHub REST API`, local `/demo/*` endpoints), and synced `SelfHealingClient` Python + `test_website.py` CLI snippets.
- **Live Resilience Pipeline**: Visual primary execution path and conditional recovery path (with click-to-inspect stage details, real status indicators, and measured durations).
- **API Topology & Circuit Breaker Control Center**: Live endpoint health/availability, `CLOSED → OPEN → HALF_OPEN` state machine, cooldown countdown, and transition history.
- **Live Observability Center**: Filterable, credential-masked event stream (`All Events`, `Success`, `Warning`, `Error`).
- **Performance & Resilience Analytics**: Zero-dependency SVG charts rendered strictly from collected session data.
- **Failure Simulation Playground**: Deterministic local scenarios (`normal`, `fail_once`, `503`, `429`, `timeout`, `persistent_error`, breaker trip/reset, and recovery probe), each clearly labeled `SIMULATED`.

## How to Run

### Recommended: Live Python Control Center Server
From the repository root:
```bash
python control_center_server.py --port 8000
```
Then open:
```
http://127.0.0.1:8000
```

### Static / Standalone Preview (Vercel / Netlify compatible)
```bash
python -m http.server 8000 --directory frontend
```
When opened without `control_center_server.py`, the dashboard displays **Standalone Mode** and marks playground scenarios as `SIMULATED`.
