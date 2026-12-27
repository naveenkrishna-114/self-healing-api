"""
Data models and strict validation for the API Resilience Workflow Builder.
"""

from __future__ import annotations

import json
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

VALID_METHODS: frozenset[str] = frozenset(
    {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
)
VALID_BACKOFF_STRATEGIES: frozenset[str] = frozenset({"exponential", "linear", "fixed"})
VALID_JITTER_STRATEGIES: frozenset[str] = frozenset({"full", "equal", "decorrelated"})
VALID_MODES: frozenset[str] = frozenset({"real", "simulated"})

MAX_WORKFLOW_STEPS = 25
MAX_RETRY_ATTEMPTS = 5
MAX_TIMEOUT_SECONDS = 30.0
MAX_WORKFLOW_DURATION_SECONDS = 180.0
MAX_RETRY_AFTER_CAP_SECONDS = 10.0


def validate_http_url(url: str) -> str:
    """Validate that ``url`` is an http:// or https:// URL with a non-empty host."""
    cleaned = (url or "").strip()
    if not cleaned:
        raise ValueError("Step URL is required.")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            f"Invalid URL '{cleaned}': must use http:// or https:// with a valid host."
        )
    return cleaned


@dataclass
class StepConfig:
    """Independent resilience configuration for a single workflow step."""

    id: str
    name: str
    mode: str = "simulated"  # "real" | "simulated"
    url: str = ""
    method: str = "GET"
    headers: dict[str, str] = field(default_factory=dict)
    json_body: Any = None
    idempotency_key: str = ""
    allow_auto_idempotency: bool = False
    timeout_connect: float = 3.0
    timeout_read: float = 3.0
    timeout_total: float = 15.0
    max_attempts: int = 3
    backoff_strategy: str = "exponential"
    base_delay: float = 0.15
    max_delay: float = 2.0
    jitter: bool = True
    jitter_strategy: str = "full"
    cb_enabled: bool = True
    cb_failure_threshold: int = 3
    cb_recovery_timeout: float = 5.0
    cb_success_threshold: int = 1
    fallback_enabled: bool = False
    fallback_payload: Any = None
    respect_retry_after: bool = True
    max_retry_after_wait: float = 3.0
    expected_statuses: list[int] = field(default_factory=lambda: [200])
    stop_on_failure: bool = False
    delay_before_ms: int = 0
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "mode": self.mode,
            "url": self.url,
            "method": self.method,
            "headers": dict(self.headers),
            "json_body": self.json_body,
            "idempotency_key": self.idempotency_key,
            "allow_auto_idempotency": self.allow_auto_idempotency,
            "timeout_connect": self.timeout_connect,
            "timeout_read": self.timeout_read,
            "timeout_total": self.timeout_total,
            "max_attempts": self.max_attempts,
            "backoff_strategy": self.backoff_strategy,
            "base_delay": self.base_delay,
            "max_delay": self.max_delay,
            "jitter": self.jitter,
            "jitter_strategy": self.jitter_strategy,
            "cb_enabled": self.cb_enabled,
            "cb_failure_threshold": self.cb_failure_threshold,
            "cb_recovery_timeout": self.cb_recovery_timeout,
            "cb_success_threshold": self.cb_success_threshold,
            "fallback_enabled": self.fallback_enabled,
            "fallback_payload": self.fallback_payload,
            "respect_retry_after": self.respect_retry_after,
            "max_retry_after_wait": self.max_retry_after_wait,
            "expected_statuses": list(self.expected_statuses),
            "stop_on_failure": self.stop_on_failure,
            "delay_before_ms": self.delay_before_ms,
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], index: int = 1) -> StepConfig:
        if not isinstance(data, dict):
            raise ValueError(f"Step #{index} must be an object.")

        name = str(data.get("name", f"Step {index}")).strip() or f"Step {index}"
        step_id = str(data.get("id", f"step-{index}")).strip() or f"step-{index}"
        mode = str(data.get("mode", "simulated")).strip().lower()
        if mode not in VALID_MODES:
            raise ValueError(f"Step '{name}': mode must be 'real' or 'simulated'.")

        url = validate_http_url(str(data.get("url", "")))
        method = str(data.get("method", "GET")).strip().upper()
        if method not in VALID_METHODS:
            raise ValueError(f"Step '{name}': unsupported HTTP method '{method}'.")

        raw_headers = data.get("headers") or {}
        if not isinstance(raw_headers, dict):
            raise ValueError(f"Step '{name}': headers must be a JSON object.")
        headers = {str(k): str(v) for k, v in raw_headers.items() if str(k).strip()}

        json_body = data.get("json_body")
        if isinstance(json_body, str) and json_body.strip():
            try:
                json_body = json.loads(json_body)
            except ValueError as exc:
                raise ValueError(f"Step '{name}': invalid JSON body ({exc}).") from exc
        elif json_body == "":
            json_body = None

        timeout_connect = float(data.get("timeout_connect", 3.0))
        timeout_read = float(data.get("timeout_read", 3.0))
        timeout_total = float(data.get("timeout_total", max(timeout_read * 3, 5.0)))
        if not (0.1 <= timeout_connect <= MAX_TIMEOUT_SECONDS):
            raise ValueError(
                f"Step '{name}': timeout_connect must be between 0.1 and {MAX_TIMEOUT_SECONDS}s."
            )
        if not (0.1 <= timeout_read <= MAX_TIMEOUT_SECONDS):
            raise ValueError(
                f"Step '{name}': timeout_read must be between 0.1 and {MAX_TIMEOUT_SECONDS}s."
            )
        if not (timeout_connect <= MAX_TIMEOUT_SECONDS * 2 and 0.1 <= timeout_total <= 120.0):
            raise ValueError(f"Step '{name}': timeout_total must be between 0.1 and 120.0s.")
        if timeout_total < max(timeout_connect, timeout_read):
            timeout_total = max(timeout_connect, timeout_read) + 1.0

        max_attempts = int(data.get("max_attempts", 3))
        if not (1 <= max_attempts <= MAX_RETRY_ATTEMPTS):
            raise ValueError(
                f"Step '{name}': max_attempts must be between 1 and {MAX_RETRY_ATTEMPTS}."
            )

        backoff_strategy = str(data.get("backoff_strategy", "exponential")).strip().lower()
        if backoff_strategy not in VALID_BACKOFF_STRATEGIES:
            raise ValueError(f"Step '{name}': invalid backoff_strategy '{backoff_strategy}'.")

        jitter_strategy = str(data.get("jitter_strategy", "full")).strip().lower()
        if jitter_strategy not in VALID_JITTER_STRATEGIES:
            raise ValueError(f"Step '{name}': invalid jitter_strategy '{jitter_strategy}'.")

        base_delay = max(0.01, min(float(data.get("base_delay", 0.15)), 5.0))
        max_delay = max(base_delay, min(float(data.get("max_delay", 2.0)), 15.0))
        cb_failure_threshold = max(1, min(int(data.get("cb_failure_threshold", 3)), 20))
        cb_recovery_timeout = max(0.1, min(float(data.get("cb_recovery_timeout", 5.0)), 120.0))
        cb_success_threshold = max(1, min(int(data.get("cb_success_threshold", 1)), 10))
        max_retry_after_wait = max(
            0.1, min(float(data.get("max_retry_after_wait", 3.0)), MAX_RETRY_AFTER_CAP_SECONDS)
        )

        fallback_payload = data.get("fallback_payload")
        if isinstance(fallback_payload, str) and fallback_payload.strip():
            try:
                fallback_payload = json.loads(fallback_payload)
            except ValueError:
                fallback_payload = {"message": fallback_payload}
        elif fallback_payload == "":
            fallback_payload = None

        raw_expected = data.get("expected_statuses", [200])
        if isinstance(raw_expected, str):
            expected_statuses = [
                int(part.strip()) for part in raw_expected.split(",") if part.strip().isdigit()
            ]
        elif isinstance(raw_expected, list):
            expected_statuses = [int(x) for x in raw_expected if 100 <= int(x) <= 599]
        else:
            expected_statuses = [200]
        if not expected_statuses:
            expected_statuses = [200]

        delay_before_ms = max(0, min(int(data.get("delay_before_ms", 0)), 10000))

        return cls(
            id=step_id,
            name=name,
            mode=mode,
            url=url,
            method=method,
            headers=headers,
            json_body=json_body,
            idempotency_key=str(data.get("idempotency_key", "")).strip(),
            allow_auto_idempotency=bool(data.get("allow_auto_idempotency", False)),
            timeout_connect=round(timeout_connect, 2),
            timeout_read=round(timeout_read, 2),
            timeout_total=round(timeout_total, 2),
            max_attempts=max_attempts,
            backoff_strategy=backoff_strategy,
            base_delay=round(base_delay, 3),
            max_delay=round(max_delay, 3),
            jitter=bool(data.get("jitter", True)),
            jitter_strategy=jitter_strategy,
            cb_enabled=bool(data.get("cb_enabled", True)),
            cb_failure_threshold=cb_failure_threshold,
            cb_recovery_timeout=round(cb_recovery_timeout, 2),
            cb_success_threshold=cb_success_threshold,
            fallback_enabled=bool(data.get("fallback_enabled", False)),
            fallback_payload=fallback_payload,
            respect_retry_after=bool(data.get("respect_retry_after", True)),
            max_retry_after_wait=round(max_retry_after_wait, 2),
            expected_statuses=expected_statuses,
            stop_on_failure=bool(data.get("stop_on_failure", False)),
            delay_before_ms=delay_before_ms,
            description=str(data.get("description", "")).strip(),
        )


def validate_workflow_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Validate a workflow creation/update payload and return normalized dict."""
    if not isinstance(data, dict):
        raise ValueError("Workflow payload must be a JSON object.")

    name = str(data.get("name", "")).strip()
    if not name:
        raise ValueError("Workflow name is required.")
    if len(name) > 120:
        raise ValueError("Workflow name must be 120 characters or fewer.")

    description = str(data.get("description", "")).strip()
    if len(description) > 1000:
        raise ValueError("Workflow description must be 1000 characters or fewer.")

    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list):
        raise ValueError("Workflow 'steps' must be a list.")
    if len(raw_steps) > MAX_WORKFLOW_STEPS:
        raise ValueError(f"Workflow cannot exceed {MAX_WORKFLOW_STEPS} steps.")

    steps = [StepConfig.from_dict(item, index=i + 1).to_dict() for i, item in enumerate(raw_steps)]

    return {
        "name": name,
        "description": description,
        "steps": steps,
    }
