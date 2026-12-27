# API Resilience Workflow Builder (Isolated Feature)

A completely isolated, standalone Workflow Builder that reuses the existing `self_healing_api` package without modifying any existing project files, UI, routes, or schemas.

**Live URL:** https://self-healing-api-mesh.onrender.com/workflow-builder  
**Control Center:** https://self-healing-api-mesh.onrender.com/

## Structure

- `models.py` — Workflow & step dataclasses plus strict URL, timeout, retry, and limit validation.
- `storage.py` — Isolated SQLite persistence (`workflow_builder/data/workflows.db`).
- `templates.py` — 8 configurable templates (clearly labeled `CONTROLLED SIMULATION` vs `REAL`).
- `mock_server.py` — Safe local `/mock/*` fault endpoints (`ok`, `fail-once`, `503`, `429`, `timeout`, `flaky`, `health`, `post-idempotent`).
- `engine.py` — Sequential executor wrapping `SelfHealingClient` via a thin transport adapter, supporting Pause, Resume, Stop, Reset, and cross-step shared `CircuitBreaker` state.
- `reporting.py` — Credential-masked JSON and CSV report exporters.
- `server.py` — Standalone server (default `http://127.0.0.1:8010`).
- `frontend/index.html` — Dark-theme Workflow Builder matching the existing Control Center visual language.
- `tests/test_workflow_builder.py` — Independent test suite.

## Run Independently

```bash
python -m workflow_builder.server --port 8010
```

Then open:

```
http://127.0.0.1:8010
```

## Run Independent Tests

```bash
pytest workflow_builder/tests/test_workflow_builder.py -v
```

## Optional Future Integration (Requires Approval)

No existing files were modified. If you later want to link this from the existing Control Center:
1. Add a navigation link (`<a href="http://127.0.0.1:8010">Workflow Builder</a>`) in `frontend/index.html`, **or**
2. Mount `/workflow-builder` inside `control_center_server.py` forwarding to `WorkflowBuilderApp`.
