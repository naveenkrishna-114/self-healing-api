"""Independent unit, integration, export, and safety tests for Workflow Builder."""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
for p in (str(REPO_ROOT), str(REPO_ROOT / "src")):
    if p not in sys.path:
        sys.path.insert(0, p)

from workflow_builder.models import (  # noqa: E402
    MAX_RETRY_ATTEMPTS,
    MAX_WORKFLOW_STEPS,
    StepConfig,
    validate_workflow_payload,
)
from workflow_builder.reporting import (  # noqa: E402
    build_execution_report,
    export_report_csv,
    export_report_json,
)
from workflow_builder.server import WorkflowBuilderApp, make_handler  # noqa: E402
from workflow_builder.storage import WorkflowStore  # noqa: E402
from workflow_builder.templates import get_templates  # noqa: E402


@pytest.mark.unit
class TestModelsAndValidation:
    def test_valid_workflow_and_templates(self) -> None:
        templates = get_templates("http://127.0.0.1:9999")
        assert len(templates) == 8
        for tpl in templates:
            norm = validate_workflow_payload(
                {"name": tpl["name"], "description": tpl["description"], "steps": tpl["steps"]}
            )
            assert len(norm["steps"]) >= 1

    def test_rejects_invalid_url_and_limits(self) -> None:
        with pytest.raises(ValueError, match="http:// or https://"):
            StepConfig.from_dict({"name": "bad", "url": "ftp://example.com/a"})
        with pytest.raises(ValueError, match="max_attempts"):
            StepConfig.from_dict(
                {
                    "name": "bad",
                    "url": "http://127.0.0.1/ok",
                    "max_attempts": MAX_RETRY_ATTEMPTS + 1,
                }
            )
        with pytest.raises(ValueError, match="unsupported HTTP method"):
            StepConfig.from_dict({"name": "bad", "url": "http://127.0.0.1/ok", "method": "TRACE"})
        with pytest.raises(ValueError, match=f"exceed {MAX_WORKFLOW_STEPS}"):
            validate_workflow_payload(
                {
                    "name": "too many",
                    "steps": [
                        {"name": f"s{i}", "url": "http://127.0.0.1/ok"}
                        for i in range(MAX_WORKFLOW_STEPS + 1)
                    ],
                }
            )


@pytest.mark.unit
class TestStoragePersistence:
    def test_crud_and_restart_persistence(self, tmp_path: Path) -> None:
        db = tmp_path / "wf.db"
        store1 = WorkflowStore(db_path=db)
        created = store1.create_workflow(
            "My Workflow",
            "Test desc",
            [{"id": "s1", "name": "Ping", "url": "http://127.0.0.1:9999/mock/ok"}],
        )
        assert created["id"].startswith("wf-")
        dup = store1.duplicate_workflow(created["id"])
        assert dup is not None and "(Copy)" in dup["name"]

        # Simulate server restart with a new WorkflowStore pointing to the same DB
        store2 = WorkflowStore(db_path=db)
        listed = store2.list_workflows()
        assert len(listed) == 2

        updated = store2.update_workflow(created["id"], "Renamed", "Updated", created["steps"])
        assert updated is not None and updated["name"] == "Renamed"
        assert store2.delete_workflow(dup["id"]) is True
        assert store2.get_workflow(dup["id"]) is None


@pytest.mark.integration
class TestEndToEndExecutionAndAPI:
    def test_full_lifecycle_scenarios_and_exports(self, tmp_path: Path) -> None:
        app = WorkflowBuilderApp(host="127.0.0.1", port=0, db_path=tmp_path / "e2e.db")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        port = srv.server_address[1]
        app.port = port
        app.base_url = f"http://127.0.0.1:{port}"
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        def req(method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[int, Any]:
            data = json.dumps(payload).encode("utf-8") if payload is not None else None
            r = urllib.request.Request(
                f"{app.base_url}{path}",
                data=data,
                headers={"Content-Type": "application/json"} if data else {},
                method=method,
            )
            with urllib.request.urlopen(r, timeout=15) as resp:
                raw = resp.read().decode("utf-8")
                ctype = resp.headers.get("Content-Type", "")
                return resp.status, (json.loads(raw) if "json" in ctype else raw)

        try:
            # 1. Frontend HTML served & health OK
            code, html = req("GET", "/")
            assert code == 200 and "Workflow Builder" in html and "Route by Failure" in html
            code, health = req("GET", "/api/health")
            assert code == 200 and health["service"] == "workflow_builder"

            # 2. Templates API returns all 8
            code, tpls = req("GET", "/api/templates")
            assert code == 200 and len(tpls["templates"]) == 8

            # 3. Save & load workflow
            code, saved = req(
                "POST",
                "/api/workflows",
                {
                    "name": "Saved Retry Check",
                    "description": "Checks retry + secret masking",
                    "steps": [
                        {
                            "id": "s1",
                            "name": "Healthy",
                            "mode": "simulated",
                            "url": f"{app.base_url}/mock/ok?api_key=TOPSECRET777",
                            "method": "GET",
                            "max_attempts": 1,
                        },
                        {
                            "id": "s2",
                            "name": "Recover 503",
                            "mode": "simulated",
                            "url": f"{app.base_url}/mock/fail-once?key=e2e",
                            "method": "GET",
                            "max_attempts": 3,
                            "base_delay": 0.05,
                        },
                    ],
                },
            )
            assert code == 201
            wf_id = saved["workflow"]["id"]

            # 4. Execute saved workflow (sync mode for deterministic assertion)
            code, ex_resp = req(
                "POST",
                "/api/executions/start",
                {"workflow_id": wf_id, "async_mode": False},
            )
            assert code == 200
            ex = ex_resp["execution"]
            assert ex["status"] == "completed"
            assert ex["summary"]["retry_attempts"] >= 1
            assert ex["summary"]["recovered_requests"] == 1
            assert ex["step_results"][1]["retry_executed"] is True
            assert "TOPSECRET777" not in json.dumps(ex)

            # 5. Export JSON & CSV reports (with masking verified)
            code, json_txt = req("GET", f"/api/executions/{ex['execution_id']}/export?format=json")
            assert code == 200
            report = json_txt if isinstance(json_txt, dict) else json.loads(json_txt)
            assert report["workflow_name"] == "Saved Retry Check"
            assert "TOPSECRET777" not in json.dumps(report)

            code, csv_txt = req("GET", f"/api/executions/{ex['execution_id']}/export?format=csv")
            assert code == 200 and "execution_id,workflow_name" in csv_txt
            assert "TOPSECRET777" not in csv_txt

            # 6. Circuit Breaker OPEN → fast-fail → HALF_OPEN → CLOSED template
            cb_tpl = next(t for t in tpls["templates"] if t["id"] == "tpl-circuit-breaker")
            code, cb_resp = req(
                "POST",
                "/api/executions/start",
                {"name": cb_tpl["name"], "steps": cb_tpl["steps"], "async_mode": False},
            )
            assert code == 200
            cb_ex = cb_resp["execution"]
            assert cb_ex["step_results"][0]["breaker_state_after"] == "OPEN"
            assert cb_ex["step_results"][1]["status"] == "failed"
            assert "CircuitOpenError" in (cb_ex["step_results"][1]["error"] or "")
            assert cb_ex["step_results"][2]["breaker_state_after"] == "CLOSED"

            # 7. Timeout + Fallback template
            to_tpl = next(t for t in tpls["templates"] if t["id"] == "tpl-timeout-handling")
            code, to_resp = req(
                "POST",
                "/api/executions/start",
                {"name": to_tpl["name"], "steps": to_tpl["steps"], "async_mode": False},
            )
            assert code == 200
            assert to_resp["execution"]["step_results"][0]["fallback_used"] is True

            # 8. Idempotent POST retry template
            rt_tpl = next(t for t in tpls["templates"] if t["id"] == "tpl-retry-recovery")
            code, rt_resp = req(
                "POST",
                "/api/executions/start",
                {"name": rt_tpl["name"], "steps": rt_tpl["steps"], "async_mode": False},
            )
            assert code == 200
            assert rt_resp["execution"]["status"] == "completed"
            assert rt_resp["execution"]["step_results"][1]["recovered"] is True

            # 9. Stop workflow mid-execution
            req(
                "POST",
                "/api/executions/start",
                {
                    "name": "Stop Test",
                    "async_mode": True,
                    "steps": [
                        {
                            "id": "s1",
                            "name": "Wait Step",
                            "mode": "simulated",
                            "url": f"{app.base_url}/mock/ok",
                            "delay_before_ms": 800,
                        },
                        {
                            "id": "s2",
                            "name": "Never Run",
                            "mode": "simulated",
                            "url": f"{app.base_url}/mock/ok",
                        },
                    ],
                },
            )
            time.sleep(0.1)
            req("POST", "/api/executions/stop", {})
            for _ in range(30):
                _, act = req("GET", "/api/executions/active")
                if act["execution"] and act["execution"]["status"] == "stopped":
                    break
                time.sleep(0.05)
            assert act["execution"]["status"] == "stopped"
            assert act["execution"]["step_results"][1]["status"] == "skipped"

            # 10. Direct report helper sanity
            built = build_execution_report(ex)
            assert "workflow_name" in built
            assert json.loads(export_report_json(ex))["execution_id"] == ex["execution_id"]
            assert "Saved Retry Check" in export_report_csv(ex)

            # 11. Delete workflow
            code, del_resp = req("DELETE", f"/api/workflows/{wf_id}")
            assert code == 200 and del_resp["deleted"] is True
        finally:
            srv.shutdown()
            srv.server_close()
