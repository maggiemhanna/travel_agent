# Copyright (c) 2024 Maggie Mhanna
# All rights reserved.

"""Unit tests for flights_search_app circuit breaker failover, PII-safe logging, and telemetry parity."""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import patch

from fastapi.testclient import TestClient
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import Runner
from google.genai import types as genai_types
import pytest

from app.agent import app as primary_app, fallback_app
from app.app_utils.circuit_breaker import CircuitBreaker, CircuitState
from app.app_utils.logging import sanitize_request_metadata
from app.app_utils.telemetry_plugin import ExecutionTelemetryPlugin
import app.main as main_module
from app.main import api


def _sample_payload() -> Dict[str, Any]:
    """Return a valid FlightsSearchInput payload."""
    return {
        "origin": "Paris",
        "destination": "New York",
        "departure_date": "2026-05-10",
        "return_date": "2026-05-20",
        "passengers": 2,
        "filters": {"direct": True, "max_price": 850, "max_stops": 0},
    }


def _mock_text_event(text: str) -> Any:
    return SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(text=text)]))


class _FakeClock:
    def __init__(self, start: float = 500.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture(autouse=True)
def _reset_circuit_breakers():
    """Ensure module-level circuit breakers start and end clean for every test."""
    main_module.primary_circuit_breaker.reset()
    main_module.fallback_circuit_breaker.reset()
    yield
    main_module.primary_circuit_breaker.reset()
    main_module.fallback_circuit_breaker.reset()


def test_circuit_breaker_failover_and_503_retry_after() -> None:
    """Verify primary open -> direct fallback -> both open returns HTTP 503 with Retry-After -> recovery."""
    clock = _FakeClock(start=500.0)
    primary_cb = CircuitBreaker(
        name="flights_search_primary",
        failure_threshold=2,
        recovery_timeout_seconds=15.0,
        clock=clock,
    )
    fallback_cb = CircuitBreaker(
        name="flights_search_fallback",
        failure_threshold=2,
        recovery_timeout_seconds=15.0,
        clock=clock,
    )

    seen_apps: List[Any] = []
    fail_primary = True
    fail_fallback = False

    async def _stub_run_debug(runner_self, *args, **kwargs):
        seen_apps.append(runner_self.app)
        if runner_self.app is primary_app and fail_primary:
            raise RuntimeError("503 Primary Model Overloaded")
        if runner_self.app is fallback_app and fail_fallback:
            raise RuntimeError("503 Fallback Model Overloaded")
        return [_mock_text_event(json.dumps({"flights": []}))]

    with (
        patch.object(main_module, "primary_circuit_breaker", primary_cb),
        patch.object(main_module, "fallback_circuit_breaker", fallback_cb),
        patch.object(Runner, "run_debug", autospec=True, side_effect=_stub_run_debug),
    ):
        with TestClient(api) as client:
            # 1. Two primary failures trip primary circuit while fallback succeeds
            for _ in range(2):
                resp = client.post("/api/v1/run-flights-search", json=_sample_payload())
                assert resp.status_code == 200
            assert primary_cb.state == CircuitState.OPEN
            assert fallback_cb.state == CircuitState.CLOSED
            assert seen_apps == [primary_app, fallback_app, primary_app, fallback_app]

            # 2. Next request bypasses primary completely and hits fallback directly
            seen_apps.clear()
            resp = client.post("/api/v1/run-flights-search", json=_sample_payload())
            assert resp.status_code == 200
            assert seen_apps == [fallback_app]

            # 3. Now fallback fails twice -> trips fallback circuit to OPEN
            fail_fallback = True
            for _ in range(2):
                resp = client.post("/api/v1/run-flights-search", json=_sample_payload())
                assert resp.status_code == 500
            assert fallback_cb.state == CircuitState.OPEN

            # 4. Both circuits are OPEN -> fast-fail HTTP 503 with Retry-After header (zero runner calls)
            seen_apps.clear()
            clock.advance(5.0)
            resp = client.post("/api/v1/run-flights-search", json=_sample_payload())
            assert resp.status_code == 503
            assert "Retry-After" in resp.headers
            assert int(resp.headers["Retry-After"]) >= 1
            assert seen_apps == []

            # 5. Advance past recovery timeout -> HALF_OPEN probe succeeds and closes primary circuit
            fail_primary = False
            clock.advance(15.0)
            resp = client.post("/api/v1/run-flights-search", json=_sample_payload())
            assert resp.status_code == 200
            assert seen_apps == [primary_app]
            assert primary_cb.state == CircuitState.CLOSED


def test_sanitized_logging_excludes_raw_user_input(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """run_flights_search logs sanitized metadata and never emits 'Raw User Input' or raw user_message."""
    sanitized = sanitize_request_metadata(
        {
            **_sample_payload(),
            "user_message": "Sensitive PII: John Smith 555-0199",
            "conversational_history": ["user: Secret history"],
        }
    )
    serialized = json.dumps(sanitized)
    assert "John Smith" not in serialized
    assert "Secret history" not in serialized
    assert sanitized["user_message_length"] == len("Sensitive PII: John Smith 555-0199")
    assert sanitized["origin"] == "Paris"
    assert sanitized["destination"] == "New York"
    assert sanitized["passengers"] == 2

    async def _ok_run_debug(runner_self, *args, **kwargs):
        return [_mock_text_event(json.dumps({"flights": []}))]

    with patch.object(Runner, "run_debug", autospec=True, side_effect=_ok_run_debug):
        with TestClient(api) as client:
            with caplog.at_level(logging.INFO):
                resp = client.post("/api/v1/run-flights-search", json=_sample_payload())
                assert resp.status_code == 200

    messages = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "Raw User Input" not in messages
    assert "Sanitized Request Metadata" in messages


def test_telemetry_plugin_tracks_cached_thoughts_and_grounding_queries() -> None:
    """ExecutionTelemetryPlugin in flights_search_app tracks cached tokens, thoughts tokens, and search queries."""
    plugin = ExecutionTelemetryPlugin()

    async def _exercise() -> None:
        inv_id = "inv-fs-telemetry-001"
        inv_ctx = SimpleNamespace(invocation_id=inv_id)
        cb_ctx = SimpleNamespace(invocation_id=inv_id, agent_name="flights_search")

        await plugin.before_run_callback(invocation_context=inv_ctx)
        await plugin.before_agent_callback(
            agent=SimpleNamespace(name="flights_search"), callback_context=cb_ctx
        )
        await plugin.after_model_callback(
            callback_context=cb_ctx,
            llm_response=LlmResponse(
                partial=False,
                usage_metadata=genai_types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=1500,
                    cached_content_token_count=900,
                    candidates_token_count=300,
                    thoughts_token_count=120,
                ),
                grounding_metadata=genai_types.GroundingMetadata(
                    web_search_queries=["Paris to New York direct flights May 2026"]
                ),
            ),
        )

        run_state = plugin._runs[inv_id]
        assert run_state["in_tokens"] == 1500
        assert run_state["out_tokens"] == 300
        assert run_state["cached_tokens"] == 900
        assert run_state["thoughts_tokens"] == 120
        assert run_state["rows"][0][4] == "Paris to New York direct flights May 2026"
        assert run_state["rows"][0][5] == 900
        assert run_state["rows"][0][6] == 120

        await plugin.after_run_callback(invocation_context=inv_ctx)
        assert inv_id not in plugin._runs

    asyncio.run(_exercise())
