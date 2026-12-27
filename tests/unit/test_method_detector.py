"""Unit, integration, and safety tests for automatic HTTP method detection."""

from __future__ import annotations

import json
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import control_center_server as ccs  # noqa: E402
from method_detector import (  # noqa: E402
    detect_http_methods,
    extract_methods_from_openapi,
    parse_allow_header,
)


@pytest.mark.unit
class TestAllowHeaderParsing:
    def test_parses_normalizes_deduplicates_and_orders(self) -> None:
        assert parse_allow_header("delete, get, GET, patch, options") == [
            "GET",
            "PATCH",
            "DELETE",
            "OPTIONS",
        ]

    def test_rejects_invalid_tokens(self) -> None:
        assert parse_allow_header("GET, FOO, TRACE, BREW, ; DROP TABLE") == ["GET"]

    def test_empty_or_none_returns_empty_list(self) -> None:
        assert parse_allow_header(None) == []
        assert parse_allow_header("") == []
        assert parse_allow_header("   ") == []


@pytest.mark.unit
class TestOpenAPIExtraction:
    def test_openapi_3_exact_and_template_match(self) -> None:
        spec = {
            "openapi": "3.0.3",
            "servers": [{"url": "https://api.example.com/v1"}],
            "paths": {
                "/users": {"get": {}, "post": {}},
                "/users/{id}": {"get": {}, "put": {}, "patch": {}, "delete": {}},
            },
        }
        methods, matched = extract_methods_from_openapi(spec, "/v1/users/10")
        assert methods == ["GET", "PUT", "PATCH", "DELETE"]
        assert matched == "/users/{id}"

        exact_methods, exact_path = extract_methods_from_openapi(spec, "/v1/users")
        assert exact_methods == ["GET", "POST"]
        assert exact_path == "/users"

    def test_swagger_2_base_path(self) -> None:
        spec = {
            "swagger": "2.0",
            "basePath": "/api",
            "paths": {
                "/items": {"get": {}, "post": {}, "invalid_method": {}},
            },
        }
        methods, matched = extract_methods_from_openapi(spec, "/api/items")
        assert methods == ["GET", "POST"]
        assert matched == "/items"

    def test_invalid_or_missing_spec_returns_empty(self) -> None:
        assert extract_methods_from_openapi({}, "/users") == ([], None)
        assert extract_methods_from_openapi({"not_openapi": True, "paths": {}}, "/users") == (
            [],
            None,
        )
        assert extract_methods_from_openapi({"openapi": "3.0.0", "paths": "bad"}, "/users") == (
            [],
            None,
        )
        assert extract_methods_from_openapi(
            {"openapi": "3.0.0", "paths": {"/other": {"get": {}}}}, "/users/10"
        ) == ([], None)


@pytest.mark.integration
class TestLiveDetectionAndSafety:
    def test_options_and_openapi_and_safety_on_mock_server(self) -> None:
        seen_methods: list[tuple[str, str]] = []

        class MockHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                pass

            def _send_json(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_OPTIONS(self) -> None:
                seen_methods.append(("OPTIONS", self.path))
                if self.path == "/only-options":
                    self.send_response(204)
                    self.send_header("Allow", "GET, HEAD, OPTIONS, INVALID")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif self.path == "/only-cors":
                    self.send_response(204)
                    if self.headers.get("Origin"):
                        self.send_header(
                            "Access-Control-Allow-Methods", "GET, POST, PATCH, PUT, DELETE"
                        )
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif self.path == "/reject-options":
                    self.send_response(405)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    self.send_response(204)
                    self.send_header("Content-Length", "0")
                    self.end_headers()

            def do_GET(self) -> None:
                seen_methods.append(("GET", self.path))
                if self.path == "/custom-spec.json":
                    self._send_json(
                        200,
                        {
                            "openapi": "3.0.3",
                            "paths": {
                                "/users/{id}": {"get": {}, "patch": {}, "delete": {}},
                            },
                        },
                    )
                elif self.path == "/bad-spec.json":
                    raw = b"{not-json"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                else:
                    self._send_json(404, {"error": "not found"})

        srv = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        port = srv.server_address[1]
        base = f"http://127.0.0.1:{port}"
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            # 1. OpenAPI detection with explicit spec URL
            res_oa = detect_http_methods(f"{base}/users/42", spec_url=f"{base}/custom-spec.json")
            assert res_oa["status"] == "detected"
            assert res_oa["source_code"] == "openapi"
            assert res_oa["methods"] == ["GET", "PATCH", "DELETE"]
            assert res_oa["matched_path"] == "/users/{id}"

            # 2. OPTIONS + Allow header detection
            res_opt = detect_http_methods(f"{base}/only-options")
            assert res_opt["status"] == "detected"
            assert res_opt["source_code"] == "options"
            assert res_opt["methods"] == ["GET", "HEAD", "OPTIONS"]

            # 2b. OPTIONS CORS preflight fallback (explicitly labeled options_cors + warning)
            res_cors = detect_http_methods(f"{base}/only-cors")
            assert res_cors["status"] == "detected"
            assert res_cors["source_code"] == "options_cors"
            assert res_cors["methods"] == ["GET", "POST", "PUT", "PATCH", "DELETE"]
            assert "CORS" in (res_cors["warning"] or "")

            # 3. Unsupported OPTIONS -> unavailable (never fabricates methods)
            res_unavail = detect_http_methods(f"{base}/reject-options")
            assert res_unavail["status"] == "unavailable"
            assert res_unavail["methods"] == []
            assert "405" in (res_unavail["reason"] or "")

            # 4. Malformed spec -> handled gracefully
            res_bad = detect_http_methods(
                f"{base}/reject-options", spec_url=f"{base}/bad-spec.json"
            )
            assert res_bad["status"] == "unavailable"
            assert "JSON" in (res_bad["reason"] or "")

            # 5. Invalid URL -> unavailable & masks secrets
            res_invalid = detect_http_methods("ftp://example.com/data?api_key=SECRET999")
            assert res_invalid["status"] == "unavailable"
            assert "SECRET999" not in res_invalid["url"]

            # 6. Safety guarantee: NEVER sent POST, PUT, PATCH, or DELETE during discovery
            assert all(m in ("GET", "OPTIONS") for m, _ in seen_methods)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_control_center_detect_and_method_logging(self) -> None:
        state = ccs.ControlCenterState(port=18095)
        srv = ThreadingHTTPServer(("127.0.0.1", 18095), ccs.make_handler(state))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:

            def post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
                req = urllib.request.Request(
                    f"http://127.0.0.1:18095{path}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            # OpenAPI discovery on demo endpoint must NOT increment total_requests
            det_resp = post("/api/detect-methods", {"url": "http://127.0.0.1:18095/demo/normal"})
            assert det_resp["detection"]["status"] == "detected"
            assert det_resp["detection"]["source_code"] == "openapi"
            assert det_resp["detection"]["methods"] == ["GET", "HEAD"]
            assert det_resp["state"]["kpis"]["total_requests"] == 0

            # Executing HEAD must use exact HEAD method and record it in events
            exec_resp = post(
                "/api/request",
                {
                    "url": "http://127.0.0.1:18095/demo/normal",
                    "method": "HEAD",
                    "max_attempts": 1,
                    "timeout_s": 2.0,
                },
            )
            assert exec_resp["last_response"]["method"] == "HEAD"
            assert exec_resp["last_response"]["status_code"] == 200
            assert exec_resp["events"][0]["method"] == "HEAD"

            # Executing OPTIONS must also work and never silently switch methods
            opt_resp = post(
                "/api/request",
                {
                    "url": "http://127.0.0.1:18095/demo/normal",
                    "method": "OPTIONS",
                    "max_attempts": 1,
                    "timeout_s": 2.0,
                },
            )
            assert opt_resp["last_response"]["method"] == "OPTIONS"
            assert opt_resp["last_response"]["status_code"] == 204
            assert opt_resp["events"][0]["method"] == "OPTIONS"
        finally:
            srv.shutdown()
            srv.server_close()
            state._inner_transport.close()
