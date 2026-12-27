"""Unit tests for IdempotencyGuard."""

import pytest

from self_healing_api.config.models import IdempotencyConfig
from self_healing_api.errors.exceptions import IdempotencyError
from self_healing_api.idempotency import IdempotencyGuard


@pytest.mark.unit
class TestIdempotencyGuard:
    def test_get_is_idempotent(self) -> None:
        guard = IdempotencyGuard(IdempotencyConfig())
        assert guard.is_idempotent_method("GET")
        assert guard.is_idempotent_method("PUT")
        assert guard.is_idempotent_method("DELETE")
        assert not guard.is_idempotent_method("POST")

    def test_retry_post_without_key_raises(self) -> None:
        guard = IdempotencyGuard(IdempotencyConfig(auto_generate=False))
        headers = {"content-type": "application/json"}
        with pytest.raises(IdempotencyError) as exc_info:
            guard.check_or_inject_key("POST", headers, attempt=2)
        assert exc_info.value.http_method == "POST"

    def test_retry_post_with_key_succeeds(self) -> None:
        guard = IdempotencyGuard(IdempotencyConfig(auto_generate=False))
        headers = {"idempotency-key": "my-custom-key"}
        result = guard.check_or_inject_key("POST", headers, attempt=2)
        assert result.get("idempotency-key") == "my-custom-key"

    def test_auto_generate_key_on_retry(self) -> None:
        guard = IdempotencyGuard(IdempotencyConfig(auto_generate=True))
        headers: dict[str, str] = {}
        with pytest.warns(UserWarning, match="Auto-generated"):
            result = guard.check_or_inject_key("POST", headers, attempt=2)
        assert "Idempotency-Key" in result
        assert len(result["Idempotency-Key"]) > 10

    def test_disabled_guard_returns_copy(self) -> None:
        guard = IdempotencyGuard(IdempotencyConfig(enabled=False))
        headers = {"h1": "v1"}
        res = guard.check_or_inject_key("POST", headers, attempt=2)
        assert res == headers
        assert res is not headers

    def test_is_safe_to_retry_matrix(self) -> None:
        strict = IdempotencyGuard(IdempotencyConfig(enabled=True, auto_generate=False))
        assert strict.is_safe_to_retry("GET", {}) is True
        assert strict.is_safe_to_retry("POST", {}) is False
        assert strict.is_safe_to_retry("POST", {"idempotency-key": "k-1"}) is True

        auto = IdempotencyGuard(IdempotencyConfig(enabled=True, auto_generate=True))
        assert auto.is_safe_to_retry("POST", {}) is True

        disabled = IdempotencyGuard(IdempotencyConfig(enabled=False))
        assert disabled.is_safe_to_retry("POST", {"Idempotency-Key": "k-1"}) is False

    def test_post_retries_when_explicit_idempotency_key_present(self) -> None:
        from self_healing_api import RetryConfig, SelfHealingClient
        from self_healing_api.transport.fake_transport import FakeTransport, make_response

        transport = FakeTransport(
            responses=[
                make_response(status_code=503),
                make_response(status_code=200, json_body={"ok": True}),
            ]
        )
        client = SelfHealingClient(
            base_url="https://api.example.com",
            retry=RetryConfig(max_attempts=2, base_delay=0.01, jitter=False),
            idempotency=IdempotencyConfig(enabled=True, auto_generate=False),
            transport=transport,
        )
        resp = client.post("/orders", headers={"Idempotency-Key": "order-123"}, json={"x": 1})
        assert resp.status_code == 200
        assert len(transport.requests) == 2
        assert transport.requests[0].headers["Idempotency-Key"] == "order-123"
        assert transport.requests[1].headers["Idempotency-Key"] == "order-123"
