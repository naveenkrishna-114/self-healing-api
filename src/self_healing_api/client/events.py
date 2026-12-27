"""
events.py — Structured pipeline event definitions for fine-grained execution monitoring.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PipelineEvent:
    """
    Structured event emitted per resilience pipeline step.

    Parameters
    ----------
    step_name : str
        Name of the pipeline step (e.g. "circuit_breaker", "idempotency",
        "transport", "retry_backoff", "fallback").
    attempt : int
        Attempt sequence number (1-based).
    status : str
        Step outcome status (e.g. "pass", "open", "ok", "error", "retry", "served").
    duration_ms : float
        Elapsed execution time of this specific step in milliseconds. Default: 0.0.
    backoff_ms : float
        Backoff delay applied in milliseconds (if applicable). Default: 0.0.
    """

    step_name: str
    attempt: int
    status: str
    duration_ms: float = 0.0
    backoff_ms: float = 0.0
