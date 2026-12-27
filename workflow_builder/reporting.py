"""
JSON and CSV report exporters for Workflow Builder executions.

All sensitive headers and URL query credentials are masked via ``SecretMasker``
before leaving the process.
"""

from __future__ import annotations

import csv
import io
import json
from typing import Any

from self_healing_api.utils.masking import SecretMasker

_masker = SecretMasker()


def build_execution_report(execution: dict[str, Any]) -> dict[str, Any]:
    """Build a structured, credential-safe execution report dictionary."""
    steps_raw = execution.get("step_results") or []
    failed_steps = [
        {"step_id": s.get("step_id"), "name": s.get("name"), "error": s.get("error")}
        for s in steps_raw
        if s.get("status") == "failed"
    ]
    events = execution.get("events") or []
    cb_events = [e for e in events if "circuit" in str(e.get("event_type", "")).lower()]
    fb_events = [e for e in events if "fallback" in str(e.get("event_type", "")).lower()]

    sanitized_steps: list[dict[str, Any]] = []
    for s in steps_raw:
        sanitized_steps.append(
            {
                "index": s.get("index"),
                "step_id": s.get("step_id"),
                "name": s.get("name"),
                "mode": s.get("mode"),
                "url": _masker.mask_url(str(s.get("url", ""))),
                "method": s.get("method"),
                "status": s.get("status"),
                "retry_executed": bool(s.get("retry_executed")),
                "attempts": s.get("attempts", 0),
                "retries": s.get("retries", 0),
                "http_status": s.get("http_status"),
                "expected_statuses": s.get("expected_statuses"),
                "duration_ms": s.get("duration_ms"),
                "recovered": bool(s.get("recovered")),
                "fallback_used": bool(s.get("fallback_used")),
                "breaker_state_before": s.get("breaker_state_before"),
                "breaker_state_after": s.get("breaker_state_after"),
                "error": s.get("error"),
            }
        )

    summary = execution.get("summary") or {}
    return {
        "workflow_name": execution.get("workflow_name"),
        "workflow_id": execution.get("workflow_id"),
        "execution_id": execution.get("execution_id"),
        "start_time": execution.get("started_at"),
        "end_time": execution.get("ended_at"),
        "total_duration_ms": execution.get("duration_ms"),
        "final_result": execution.get("status"),
        "execution_mode_summary": summary.get("modes_used", []),
        "summary": {
            "steps_total": summary.get("steps_total", len(sanitized_steps)),
            "steps_executed": summary.get("steps_executed", 0),
            "total_api_requests": summary.get("total_requests", 0),
            "successful_requests": summary.get("successful_requests", 0),
            "failed_requests": summary.get("failed_requests", 0),
            "retry_attempts": summary.get("retry_attempts", 0),
            "recovered_requests": summary.get("recovered_requests", 0),
            "fallback_events": summary.get("fallback_events", 0),
            "circuit_breaker_state": summary.get("breaker_state", "CLOSED"),
        },
        "steps_executed": sanitized_steps,
        "circuit_breaker_events": cb_events,
        "fallback_events": fb_events,
        "failed_steps": failed_steps,
        "events": events,
    }


def export_report_json(execution: dict[str, Any]) -> str:
    """Serialize the execution report as pretty-printed JSON."""
    return json.dumps(build_execution_report(execution), indent=2)


def export_report_csv(execution: dict[str, Any]) -> str:
    """Serialize per-step execution results as CSV."""
    report = build_execution_report(execution)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "execution_id",
            "workflow_name",
            "start_time",
            "end_time",
            "total_duration_ms",
            "final_result",
            "step_index",
            "step_name",
            "mode",
            "http_method",
            "api_endpoint",
            "step_status",
            "http_status",
            "attempts",
            "retry_attempts",
            "recovered",
            "fallback_used",
            "breaker_state_after",
            "step_duration_ms",
            "error_details",
        ]
    )
    for step in report["steps_executed"]:
        writer.writerow(
            [
                report["execution_id"],
                report["workflow_name"],
                report["start_time"],
                report["end_time"],
                report["total_duration_ms"],
                report["final_result"],
                step["index"],
                step["name"],
                step["mode"],
                step["method"],
                step["url"],
                step["status"],
                step["http_status"] if step["http_status"] is not None else "",
                step["attempts"],
                step["retries"],
                step["recovered"],
                step["fallback_used"],
                step["breaker_state_after"] or "",
                step["duration_ms"] if step["duration_ms"] is not None else "",
                step["error"] or "",
            ]
        )
    return buf.getvalue()
