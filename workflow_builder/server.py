#!/usr/bin/env python3
"""
Standalone server for the isolated API Resilience Workflow Builder.

Runs independently on its own port (default ``http://127.0.0.1:8010``) so it
never conflicts with or modifies the existing Control Center on port 8000.

Usage:
    python -m workflow_builder.server --port 8010
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import re
import sys
import urllib.parse
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
for p in (str(REPO_ROOT), str(SRC_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from workflow_builder import __version__  # noqa: E402
from workflow_builder.engine import WorkflowEngine  # noqa: E402
from workflow_builder.mock_server import MockFaultRegistry, handle_mock_request  # noqa: E402
from workflow_builder.models import StepConfig, validate_workflow_payload  # noqa: E402
from workflow_builder.reporting import export_report_csv, export_report_json  # noqa: E402
from workflow_builder.storage import WorkflowStore  # noqa: E402
from workflow_builder.templates import get_templates  # noqa: E402

FRONTEND_DIR = Path(__file__).resolve().parent / "frontend"


def _iso_now() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="milliseconds")


class WorkflowBuilderApp:
    """Container binding storage, mock fault registry, and execution engine."""

    def __init__(
        self, *, host: str = "127.0.0.1", port: int = 8010, db_path: Path | str | None = None
    ) -> None:
        self.host = host
        self.port = port
        self.base_url = f"http://{host}:{port}"
        self.store = WorkflowStore(db_path=db_path)
        self.mock_registry = MockFaultRegistry()
        self.engine = WorkflowEngine(self.store, self.mock_registry)


def make_handler(app: WorkflowBuilderApp) -> type[BaseHTTPRequestHandler]:
    """Build an HTTP handler class bound to ``app``."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _send_bytes(
            self,
            code: int,
            data: bytes,
            content_type: str,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                    pass

        def _send_json(
            self, code: int, payload: Any, extra_headers: dict[str, str] | None = None
        ) -> None:
            self._send_bytes(
                code,
                json.dumps(payload).encode("utf-8"),
                "application/json; charset=utf-8",
                extra_headers,
            )

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            if length > 2_000_000:
                raise ValueError("Request body exceeds 2 MB safety limit.")
            raw = self.rfile.read(length)
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("JSON body must be an object.")
            return parsed

        def _serve_static(self, rel_path: str) -> None:
            clean = rel_path.lstrip("/") or "index.html"
            target = (FRONTEND_DIR / clean).resolve()
            if not str(target).startswith(str(FRONTEND_DIR.resolve())) or not target.is_file():
                target = (FRONTEND_DIR / "index.html").resolve()
                if not target.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Frontend not found."})
                    return
            mime, _ = mimetypes.guess_type(str(target))
            self._send_bytes(
                HTTPStatus.OK,
                target.read_bytes(),
                f"{mime or 'text/html'}; charset=utf-8",
            )

        def _drain_body(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if 0 < length <= 2_000_000:
                self.rfile.read(length)

        def _dispatch_mock(self, method: str) -> None:
            self._drain_body()
            hdrs = dict(self.headers.items())
            code, payload, extra = handle_mock_request(app.mock_registry, method, self.path, hdrs)
            self._send_json(code, payload, extra)

        def do_OPTIONS(self) -> None:
            if self.path.startswith("/mock/"):
                self.send_response(HTTPStatus.NO_CONTENT)
                self.send_header("Allow", "GET, POST, PUT, PATCH, DELETE, HEAD, OPTIONS")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Allow", "GET, POST, PUT, DELETE, OPTIONS")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_HEAD(self) -> None:
            if self.path.startswith("/mock/"):
                self._dispatch_mock("HEAD")
                return
            self._send_bytes(HTTPStatus.OK, b"", "text/html; charset=utf-8")

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)

            if path.startswith("/mock/"):
                self._dispatch_mock("GET")
                return
            if path == "/favicon.ico":
                self.send_response(HTTPStatus.NO_CONTENT)
                self.end_headers()
                return
            if path == "/api/health":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "service": "workflow_builder",
                        "version": __version__,
                        "mock_base_url": app.base_url,
                        "timestamp": _iso_now(),
                    },
                )
                return
            if path == "/api/templates":
                self._send_json(
                    HTTPStatus.OK,
                    {"templates": get_templates(app.base_url)},
                )
                return
            if path == "/api/workflows":
                self._send_json(HTTPStatus.OK, {"workflows": app.store.list_workflows()})
                return
            m_wf = re.fullmatch(r"/api/workflows/([^/]+)", path)
            if m_wf:
                wf = app.store.get_workflow(m_wf.group(1))
                if wf is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Workflow not found."})
                else:
                    self._send_json(HTTPStatus.OK, {"workflow": wf})
                return
            if path == "/api/executions/active":
                self._send_json(HTTPStatus.OK, {"execution": app.engine.get_active_snapshot()})
                return
            if path == "/api/executions":
                self._send_json(HTTPStatus.OK, {"executions": app.store.list_executions()})
                return
            m_exp = re.fullmatch(r"/api/executions/([^/]+)/export", path)
            if m_exp:
                exec_id = m_exp.group(1)
                execution = app.store.get_execution(exec_id)
                if execution is None:
                    active = app.engine.get_active_snapshot()
                    if active and active["execution_id"] == exec_id:
                        execution = active
                if execution is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Execution not found."})
                    return
                fmt = (query.get("format", ["json"])[0] or "json").lower()
                if fmt == "csv":
                    csv_data = export_report_csv(execution)
                    self._send_bytes(
                        HTTPStatus.OK,
                        csv_data.encode("utf-8"),
                        "text/csv; charset=utf-8",
                        {"Content-Disposition": f'attachment; filename="{exec_id}.csv"'},
                    )
                else:
                    json_data = export_report_json(execution)
                    self._send_bytes(
                        HTTPStatus.OK,
                        json_data.encode("utf-8"),
                        "application/json; charset=utf-8",
                        {"Content-Disposition": f'attachment; filename="{exec_id}.json"'},
                    )
                return
            m_ex = re.fullmatch(r"/api/executions/([^/]+)", path)
            if m_ex:
                exec_id = m_ex.group(1)
                execution = app.store.get_execution(exec_id)
                if execution is None:
                    active = app.engine.get_active_snapshot()
                    if active and active["execution_id"] == exec_id:
                        execution = active
                if execution is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Execution not found."})
                else:
                    self._send_json(HTTPStatus.OK, {"execution": execution})
                return
            self._serve_static(path)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if path.startswith("/mock/"):
                self._dispatch_mock("POST")
                return

            try:
                body = self._read_json()
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            except Exception:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON body."})
                return

            try:
                if path == "/api/workflows":
                    valid = validate_workflow_payload(body)
                    wf = app.store.create_workflow(
                        valid["name"], valid["description"], valid["steps"]
                    )
                    self._send_json(HTTPStatus.CREATED, {"workflow": wf})
                    return

                m_dup = re.fullmatch(r"/api/workflows/([^/]+)/duplicate", path)
                if m_dup:
                    dup = app.store.duplicate_workflow(m_dup.group(1))
                    if dup is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Workflow not found."})
                    else:
                        self._send_json(HTTPStatus.CREATED, {"workflow": dup})
                    return

                if path == "/api/executions/start":
                    wf_id = body.get("workflow_id")
                    if wf_id and not body.get("steps"):
                        loaded_wf = app.store.get_workflow(str(wf_id))
                        if loaded_wf is None:
                            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Workflow not found."})
                            return
                        wf_name = loaded_wf["name"]
                        raw_steps = loaded_wf["steps"]
                    else:
                        wf_name = (
                            str(body.get("name", "Untitled Workflow")).strip()
                            or "Untitled Workflow"
                        )
                        raw_steps = body.get("steps") or []
                    if not isinstance(raw_steps, list) or not raw_steps:
                        raise ValueError("Workflow must contain at least one step.")
                    steps = [StepConfig.from_dict(s, index=i + 1) for i, s in enumerate(raw_steps)]
                    async_mode = bool(body.get("async_mode", True))
                    snap = app.engine.start_execution(
                        workflow_id=str(wf_id) if wf_id else None,
                        workflow_name=wf_name,
                        steps=steps,
                        async_mode=async_mode,
                    )
                    self._send_json(HTTPStatus.OK, {"execution": snap})
                    return

                if path == "/api/executions/pause":
                    self._send_json(HTTPStatus.OK, {"execution": app.engine.pause()})
                    return
                if path == "/api/executions/resume":
                    self._send_json(HTTPStatus.OK, {"execution": app.engine.resume()})
                    return
                if path == "/api/executions/stop":
                    self._send_json(HTTPStatus.OK, {"execution": app.engine.stop()})
                    return
                if path == "/api/executions/reset":
                    app.engine.reset()
                    self._send_json(HTTPStatus.OK, {"execution": None})
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {path}"})
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(exc).__name__}: {exc}"}
                )

        def do_PUT(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if path.startswith("/mock/"):
                self._dispatch_mock("PUT")
                return
            m_wf = re.fullmatch(r"/api/workflows/([^/]+)", path)
            if not m_wf:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {path}"})
                return
            try:
                body = self._read_json()
                valid = validate_workflow_payload(body)
                updated = app.store.update_workflow(
                    m_wf.group(1), valid["name"], valid["description"], valid["steps"]
                )
                if updated is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Workflow not found."})
                else:
                    self._send_json(HTTPStatus.OK, {"workflow": updated})
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        def do_PATCH(self) -> None:
            if self.path.startswith("/mock/"):
                self._dispatch_mock("PATCH")
                return
            self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed."})

        def do_DELETE(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if path.startswith("/mock/"):
                self._dispatch_mock("DELETE")
                return
            m_wf = re.fullmatch(r"/api/workflows/([^/]+)", path)
            if not m_wf:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {path}"})
                return
            deleted = app.store.delete_workflow(m_wf.group(1))
            if not deleted:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Workflow not found."})
            else:
                self._send_json(HTTPStatus.OK, {"deleted": True, "id": m_wf.group(1)})

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description="Isolated API Resilience Workflow Builder Server")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8010, help="Bind port (default: 8010)")
    args = parser.parse_args()

    app = WorkflowBuilderApp(host=args.host, port=args.port)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(app))
    print(f"API Resilience Workflow Builder v{__version__}")
    print(f"Standalone UI + API + mock simulator at http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Workflow Builder server.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
