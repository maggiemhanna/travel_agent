# Copyright (c) 2024 Maggie Mhanna
# All rights reserved.

"""Unit tests for conversational_app/app/main.py Wave 1/Wave 2 runtime wiring.

Verifies:
1. Primary and fallback ``CircuitBreaker`` failover, fail-fast bypass when primary
   is OPEN, and HTTP 503 + ``Retry-After`` responses when circuits are OPEN.
2. Runtime ``enforce_conversational_contract`` sanitization of hallucinated or
   mutated ``filter_smart`` flights and rejection of unrecoverable violations.
3. PII-safe request metadata logging (raw ``user_message`` and
   ``conversational_history`` never appear in emitted log records).
4. Authoritative backend-assigned ``session.id`` propagation from
   ``session_manager.prepare_turn`` (e.g., Vertex AI Agent Engine session IDs).
"""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import patch

from fastapi.testclient import TestClient
from google.adk.runners import Runner
from google.adk.sessions import Session
import pytest

import app.main as main_mod
from app.app_utils.circuit_breaker import CircuitBreaker, CircuitState


def _sample_flights() -> List[Dict[str, Any]]:
    """Return canonical session flights for contract enforcement tests."""
    return [
        {
            "origin": "Paris",
            "destination": "New York",
            "departure_date": "2026-05-10",
            "return_date": "2026-05-20",
            "departure_time": "10:00",
            "arrival_time": "12:30",
            "return_time": "18:00",
            "return_arrival_time": "07:30",
            "price": "$720",
            "airline": "Air France",
            "flight_number": "AF006",
            "stops": 0,
            "stopover_cities": [],
        },
        {
            "origin": "Paris",
            "destination": "New York",
            "departure_date": "2026-05-10",
            "return_date": "2026-05-20",
            "departure_time": "13:15",
            "arrival_time": "16:00",
            "return_time": "20:00",
            "return_arrival_time": "09:15",
            "price": "$690",
            "airline": "Delta",
            "flight_number": "DL265",
            "stops": 0,
            "stopover_cities": [],
        },
    ]


def _make_request_payload(
    *,
    user_message: str = "Show me direct Air France flights",
    conversational_history: List[str] | None = None,
    flights_input: List[Dict[str, Any]] | None = None,
    session_id: str | None = None,
) -> Dict[str, Any]:
    """Build a valid ``ConversationalInput`` JSON payload."""
    payload: Dict[str, Any] = {
        "user_message": user_message,
        "conversational_history": conversational_history or [],
        "flights_search_input": {
            "origin": "Paris",
            "destination": "New York",
            "departure_date": "2026-05-10",
            "return_date": "2026-05-20",
            "passengers": 1,
        },
        "flights_input": _sample_flights() if flights_input is None else flights_input,
    }
    if session_id is not None:
        payload["session_id"] = session_id
    return payload


def _mock_text_event(body: Dict[str, Any]) -> Any:
    """Wrap a JSON-serializable dict as a mock ADK runner text event."""
    return SimpleNamespace(
        content=SimpleNamespace(parts=[SimpleNamespace(text=json.dumps(body))])
    )


@pytest.fixture(autouse=True)
def _reset_runtime_state():
    """Reset module-level circuit breakers and sessions before and after each test."""
    main_mod.primary_circuit_breaker.reset()
    main_mod.fallback_circuit_breaker.reset()
    asyncio.run(main_mod.session_manager.clear())
    yield
    main_mod.primary_circuit_breaker.reset()
    main_mod.fallback_circuit_breaker.reset()
    asyncio.run(main_mod.session_manager.clear())


def test_primary_circuit_breaker_trips_and_fails_fast_to_fallback() -> None:
    """After reaching failure threshold, primary circuit opens and fails fast to fallback_app."""
    primary_breaker = CircuitBreaker(
        name="test_conv_primary",
        failure_threshold=2,
        recovery_timeout_seconds=30.0,
    )
    fallback_breaker = CircuitBreaker(
        name="test_conv_fallback",
        failure_threshold=2,
        recovery_timeout_seconds=30.0,
    )
    call_counts = {"primary": 0, "fallback": 0}

    async def _primary_fails_fallback_succeeds(runner_self, *args, **kwargs):
        if runner_self.app is main_mod.app:
            call_counts["primary"] += 1
            raise RuntimeError("503 primary Gemini outage")
        call_counts["fallback"] += 1
        return [
            _mock_text_event(
                {
                    "agent_response": "Served by fallback model.",
                    "agent_decision": "continue",
                }
            )
        ]

    with (
        patch.object(main_mod, "primary_circuit_breaker", primary_breaker),
        patch.object(main_mod, "fallback_circuit_breaker", fallback_breaker),
        patch.object(
            Runner,
            "run_debug",
            autospec=True,
            side_effect=_primary_fails_fallback_succeeds,
        ),
        TestClient(main_mod.api) as client,
    ):
        # First 2 calls hit primary (failing) and fail over to fallback
        for _ in range(2):
            resp = client.post(
                "/api/v1/run-conversational", json=_make_request_payload()
            )
            assert resp.status_code == 200
            assert resp.json()["results"]["agent_response"] == "Served by fallback model."

        assert primary_breaker.state == CircuitState.OPEN
        assert call_counts == {"primary": 2, "fallback": 2}

        # 3rd call must bypass primary completely (fail fast) and go straight to fallback
        resp3 = client.post(
            "/api/v1/run-conversational", json=_make_request_payload()
        )
        assert resp3.status_code == 200
        assert resp3.json()["results"]["agent_response"] == "Served by fallback model."
        assert call_counts == {"primary": 2, "fallback": 3}


def test_both_circuits_open_returns_503_with_retry_after() -> None:
    """When both primary and fallback circuits are OPEN, endpoint returns HTTP 503 with Retry-After."""
    primary_breaker = CircuitBreaker(
        name="test_conv_primary",
        failure_threshold=2,
        recovery_timeout_seconds=25.0,
    )
    fallback_breaker = CircuitBreaker(
        name="test_conv_fallback",
        failure_threshold=2,
        recovery_timeout_seconds=25.0,
    )
    invocations = 0

    async def _all_models_down(runner_self, *args, **kwargs):
        nonlocal invocations
        invocations += 1
        raise RuntimeError("503 upstream outage")

    with (
        patch.object(main_mod, "primary_circuit_breaker", primary_breaker),
        patch.object(main_mod, "fallback_circuit_breaker", fallback_breaker),
        patch.object(
            Runner, "run_debug", autospec=True, side_effect=_all_models_down
        ),
        TestClient(main_mod.api) as client,
    ):
        # 2 failing requests trip both primary and fallback circuits (2 * 2 = 4 calls)
        for _ in range(2):
            resp = client.post(
                "/api/v1/run-conversational", json=_make_request_payload()
            )
            assert resp.status_code == 500

        assert primary_breaker.state == CircuitState.OPEN
        assert fallback_breaker.state == CircuitState.OPEN
        assert invocations == 4

        # Next request is rejected immediately with HTTP 503 + Retry-After header
        resp_503 = client.post(
            "/api/v1/run-conversational", json=_make_request_payload()
        )
        assert resp_503.status_code == 503
        assert "Retry-After" in resp_503.headers
        assert int(resp_503.headers["Retry-After"]) >= 1
        assert "circuits are open" in resp_503.json()["detail"].lower()
        assert invocations == 4


def test_open_primary_circuit_without_fallback_returns_503() -> None:
    """When fallback_app is None and primary circuit is OPEN, endpoint returns HTTP 503 + Retry-After."""
    primary_breaker = CircuitBreaker(
        name="test_conv_primary_only",
        failure_threshold=1,
        recovery_timeout_seconds=20.0,
    )

    async def _primary_down(runner_self, *args, **kwargs):
        raise RuntimeError("503 primary down")

    with (
        patch.object(main_mod, "primary_circuit_breaker", primary_breaker),
        patch.object(main_mod, "fallback_app", None),
        patch.object(Runner, "run_debug", autospec=True, side_effect=_primary_down),
        TestClient(main_mod.api) as client,
    ):
        resp_500 = client.post(
            "/api/v1/run-conversational", json=_make_request_payload()
        )
        assert resp_500.status_code == 500
        assert primary_breaker.state == CircuitState.OPEN

        resp_503 = client.post(
            "/api/v1/run-conversational", json=_make_request_payload()
        )
        assert resp_503.status_code == 503
        assert int(resp_503.headers["Retry-After"]) >= 1


def test_runtime_contract_enforcement_sanitizes_hallucinated_and_mutated_flights(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Hallucinated flights are dropped and mutated flight fields are restored before returning."""
    flights = _sample_flights()
    hallucinated = {**flights[0], "flight_number": "XX999"}
    mutated = {**flights[1], "price": "$1"}

    async def _tampered_filter_smart(runner_self, *args, **kwargs):
        return [
            _mock_text_event(
                {
                    "agent_response": "Filtered to your best options.",
                    "agent_decision": "filter_smart",
                    "flights_output": [flights[0], hallucinated, mutated],
                }
            )
        ]

    with (
        patch.object(
            Runner, "run_debug", autospec=True, side_effect=_tampered_filter_smart
        ),
        TestClient(main_mod.api) as client,
        caplog.at_level(logging.WARNING),
    ):
        resp = client.post(
            "/api/v1/run-conversational",
            json=_make_request_payload(flights_input=flights),
        )

    assert resp.status_code == 200
    body = resp.json()
    returned_flights = body["results"]["flights_output"]
    assert [f["flight_number"] for f in returned_flights] == ["AF006", "DL265"]
    assert returned_flights[1]["price"] == "$690"
    assert any("XX999" in rec.message and "DL265" in rec.message for rec in caplog.records)


def test_runtime_contract_enforcement_rejects_unrecoverable_violation() -> None:
    """Unrecoverable ConversationalOutput contract violations return HTTP 500."""

    async def _invalid_filter_output(runner_self, *args, **kwargs):
        return [
            _mock_text_event(
                {
                    "agent_response": "Filtering direct flights.",
                    "agent_decision": "filter",
                    "filter_type": "direct",
                    "filter_value": 0,  # invalid: direct requires filter_value == 1
                }
            )
        ]

    with (
        patch.object(
            Runner, "run_debug", autospec=True, side_effect=_invalid_filter_output
        ),
        TestClient(main_mod.api) as client,
    ):
        resp = client.post(
            "/api/v1/run-conversational", json=_make_request_payload()
        )

    assert resp.status_code == 500


def test_pii_safe_logging_omits_raw_user_message_and_history(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Raw user_message and conversational_history PII must never be written to logs."""
    secret_user_message = "My SSN is 999-88-7777 and email is alice.secret@example.com"
    secret_history = "user: Passport number P123456789 for Alice Secret"

    async def _ok_continue(runner_self, *args, **kwargs):
        return [
            _mock_text_event(
                {
                    "agent_response": "How can I help with your Paris to New York trip?",
                    "agent_decision": "continue",
                }
            )
        ]

    with (
        patch.object(Runner, "run_debug", autospec=True, side_effect=_ok_continue),
        TestClient(main_mod.api) as client,
        caplog.at_level(logging.INFO, logger=main_mod.logger.name),
    ):
        resp = client.post(
            "/api/v1/run-conversational",
            json=_make_request_payload(
                user_message=secret_user_message,
                conversational_history=[secret_history],
            ),
        )

    assert resp.status_code == 200
    combined_logs = "\n".join(record.getMessage() for record in caplog.records)
    assert "999-88-7777" not in combined_logs
    assert "alice.secret@example.com" not in combined_logs
    assert "P123456789" not in combined_logs
    assert "Sanitized Request Metadata" in combined_logs
    assert f'"user_message_length": {len(secret_user_message)}' in combined_logs
    assert '"conversational_history_turns": 1' in combined_logs


def test_vertex_assigned_session_id_is_honored_in_response() -> None:
    """Endpoint returns and persists the authoritative session.id assigned by session_manager."""
    recorded_append_ids: List[str] = []

    class _FakeVertexAssignedManager:
        """Minimal async session manager stand-in returning a server-assigned session ID."""

        service = main_mod.session_manager.service

        def get_lock(self, *, user_id: str, session_id: str | None) -> asyncio.Lock:
            return asyncio.Lock()

        async def prepare_turn(
            self,
            *,
            user_id: str,
            session_id: str | None,
            turn_state: Dict[str, Any],
        ):
            assigned = session_id or "vertex-assigned-session-999"
            return (
                Session(
                    id=assigned,
                    app_name=main_mod.APP_NAME,
                    user_id=user_id,
                    state=dict(turn_state),
                ),
                [],
            )

        async def append_turn(
            self,
            *,
            user_id: str,
            session_id: str,
            user_message: str,
            agent_response: str | None,
        ):
            recorded_append_ids.append(session_id)
            return [f"user: {user_message}"]

    async def _ok_continue(runner_self, *args, **kwargs):
        return [
            _mock_text_event(
                {
                    "agent_response": "Session tracked on Vertex AI.",
                    "agent_decision": "continue",
                }
            )
        ]

    with (
        patch.object(main_mod, "session_manager", _FakeVertexAssignedManager()),
        patch.object(Runner, "run_debug", autospec=True, side_effect=_ok_continue),
        TestClient(main_mod.api) as client,
    ):
        resp = client.post(
            "/api/v1/run-conversational", json=_make_request_payload()
        )

    assert resp.status_code == 200
    assert resp.json()["session_id"] == "vertex-assigned-session-999"
    assert recorded_append_ids == ["vertex-assigned-session-999"]
