"""
stats.py — Read-only performance and resilience statistics snapshot.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ClientStats:
    """
    Thread-safe, read-only snapshot of client resilience statistics.

    Parameters
    ----------
    total_requests : int
        Total requests initiated through the client.
    successes : int
        Total requests that completed with a 2xx status code.
    retries : int
        Total retry attempts executed across all requests.
    fallbacks : int
        Total fallback executions served.
    auto_healed : int
        Total requests that recovered to success after an initial failure/retry.
    breaker_state : str
        Current state name of the primary circuit breaker ("CLOSED", "OPEN", "HALF_OPEN").
    consecutive_failures : int
        Current count of consecutive failures on the primary endpoint.
    last_pipeline_time_ms : float
        Elapsed wall-clock time in milliseconds for the most recent pipeline request.
    """

    total_requests: int
    successes: int
    retries: int
    fallbacks: int
    auto_healed: int
    breaker_state: str
    consecutive_failures: int
    last_pipeline_time_ms: float
