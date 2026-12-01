# Copyright (c) 2024 Maggie Mhanna
# All rights reserved.

"""Unit tests for conversational_app runtime safety, contract enforcement, PII-safe logging, and parity."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any, Dict, List

import pytest

from app.app_utils.circuit_breaker import (
    CircuitBreaker,
    CircuitBreakerOpenError,
    CircuitState,
)
from app.app_utils.contract_validator import (
    ContractValidationResult,
    enforce_conversational_contract,
    validate_conversational_output,
)
from app.app_utils.logging import sanitize_request_metadata
from tests.eval.metrics.custom_metrics import evaluate_schema_and_contract


def _sample_flights() -> List[Dict[str, Any]]:
    """Return canonical sample session flights for filter_smart contract tests."""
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


class _FakeClock:
    """Deterministic monotonic clock for circuit breaker unit tests."""

    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# ---------------------------------------------------------------------------
# 1. CircuitBreaker Tests
# ---------------------------------------------------------------------------


def test_circuit_breaker_constructor_validation() -> None:
    """Verify invalid constructor parameters raise ValueError."""
    with pytest.raises(ValueError, match="name"):
        CircuitBreaker(name="   ")
    with pytest.raises(ValueError, match="failure_threshold"):
        CircuitBreaker(name="primary", failure_threshold=0)
    with pytest.raises(ValueError, match="recovery_timeout_seconds"):
        CircuitBreaker(name="primary", recovery_timeout_seconds=0.0)


def test_circuit_breaker_lifecycle_transitions() -> None:
    """Verify CLOSED -> OPEN -> HALF_OPEN -> CLOSED and HALF_OPEN failure -> OPEN transitions."""
    clock = _FakeClock(start=1000.0)
    breaker = CircuitBreaker(
        name="conv_primary",
        failure_threshold=3,
        recovery_timeout_seconds=30.0,
        clock=clock,
    )

    async def _always_fail() -> str:
        raise RuntimeError("503 upstream failure")

    async def _always_ok() -> str:
        return "ok"

    async def _exercise() -> None:
        assert breaker.state == CircuitState.CLOSED
        assert breaker.state == "CLOSED"

        # 2 failures keep circuit CLOSED; a success resets failure_count
        for _ in range(2):
            with pytest.raises(RuntimeError):
                await breaker.call(_always_fail)
        assert breaker.state == CircuitState.CLOSED
        assert breaker.failure_count == 2

        assert await breaker.call(_always_ok) == "ok"
        assert breaker.failure_count == 0

        # 3 consecutive failures trip circuit to OPEN
        for _ in range(3):
            with pytest.raises(RuntimeError):
                await breaker.call(_always_fail)
        assert breaker.state == CircuitState.OPEN

        # While OPEN, calls fail fast with CircuitBreakerOpenError and retry_after_seconds
        clock.advance(10.0)
        with pytest.raises(CircuitBreakerOpenError) as exc_info:
            await breaker.call(_always_ok)
        assert exc_info.value.breaker_name == "conv_primary"
        assert exc_info.value.retry_after_seconds == pytest.approx(20.0)

        # After recovery timeout elapses, state transitions to HALF_OPEN
        clock.advance(20.0)
        assert breaker.state == CircuitState.HALF_OPEN

        # Failed probe in HALF_OPEN immediately re-opens circuit
        with pytest.raises(RuntimeError):
            await breaker.call(_always_fail)
        assert breaker.state == CircuitState.OPEN
        assert breaker.retry_after_seconds == pytest.approx(30.0)

        # Advance past timeout again; successful probe closes circuit
        clock.advance(30.0)
        assert breaker.state == CircuitState.HALF_OPEN
        assert await breaker.call(_always_ok) == "ok"
        assert breaker.state == CircuitState.CLOSED
        assert breaker.failure_count == 0

        # Manual record_failure + reset
        for _ in range(3):
            breaker.record_failure()
        assert breaker.state == CircuitState.OPEN
        breaker.reset()
        assert breaker.state == CircuitState.CLOSED
        assert breaker.failure_count == 0

    asyncio.run(_exercise())


# ---------------------------------------------------------------------------
# 2. Output Contract Validator & Enforcer Tests
# ---------------------------------------------------------------------------


def test_validate_and_enforce_all_four_valid_decisions() -> None:
    """All four valid ConversationalOutput decisions pass both validate and enforce."""
    flights = _sample_flights()

    valid_payloads = [
        {
            "agent_response": "Filtering to direct flights only.",
            "agent_decision": "filter",
            "filter_type": "direct",
            "filter_value": 1,
            "flights_output": None,
            "flights_search_output": None,
        },
        {
            "agent_response": "Showing Air France flight AF006 with strong Wi-Fi.",
            "agent_decision": "filter_smart",
            "filter_type": None,
            "filter_value": None,
            "flights_output": [flights[0]],
            "flights_search_output": None,
        },
        {
            "agent_response": "Let's search for flights to Lisbon instead.",
            "agent_decision": "inspiration",
            "filter_type": None,
            "filter_value": None,
            "flights_output": None,
            "flights_search_output": {
                "origin": "Paris",
                "destination": "Lisbon",
                "departure_date": "2026-06-01",
                "return_date": "2026-06-08",
                "passengers": 2,
            },
        },
        {
            "agent_response": "Could you clarify your preferred budget or dates?",
            "agent_decision": "continue",
            "filter_type": None,
            "filter_value": None,
            "flights_output": None,
            "flights_search_output": None,
        },
    ]

    for payload in valid_payloads:
        res = validate_conversational_output(payload, flights_input=flights)
        assert isinstance(res, ContractValidationResult)
        assert res.is_valid is True
        assert res.score == 1.0
        assert res.sanitized_output is not None

        enforced = enforce_conversational_contract(payload, flights_input=flights)
        assert enforced["agent_decision"] == payload["agent_decision"]


def test_validate_and_enforce_unrecoverable_violations() -> None:
    """Invalid schema, empty response, and broken decision invariants fail validation and raise ValueError."""
    invalid_cases = [
        "not-a-dict",
        {"agent_response": "   ", "agent_decision": "continue"},
        {"agent_response": "Missing decision"},
        {
            "agent_response": "Direct flights",
            "agent_decision": "filter",
            "filter_type": "direct",
            "filter_value": 0,
        },
        {
            "agent_response": "Max price",
            "agent_decision": "filter",
            "filter_type": "max_price",
            "filter_value": None,
        },
        {
            "agent_response": "Smart filter missing list",
            "agent_decision": "filter_smart",
            "flights_output": None,
        },
        {
            "agent_response": "Inspiration missing params",
            "agent_decision": "inspiration",
            "flights_search_output": None,
        },
        {
            "agent_response": "Continue should not include filters",
            "agent_decision": "continue",
            "filter_type": "max_price",
            "filter_value": 500,
        },
    ]

    for payload in invalid_cases:
        res = validate_conversational_output(payload, flights_input=_sample_flights())
        assert res.is_valid is False
        assert res.score == 0.0
        assert res.sanitized_output is None

        with pytest.raises(ValueError):
            enforce_conversational_contract(payload, flights_input=_sample_flights())


def test_filter_smart_hallucinated_and_mutated_flight_enforcement(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """validate rejects hallucinated/mutated flights; enforce drops hallucinated and restores mutated with warning."""
    flights = _sample_flights()
    hallucinated_flight = dict(flights[0])
    hallucinated_flight["flight_number"] = "XX999"

    mutated_flight = dict(flights[1])
    mutated_flight["price"] = "$1"  # tampered price

    payload = {
        "agent_response": "Here are the best flights.",
        "agent_decision": "filter_smart",
        "flights_output": [flights[0], hallucinated_flight, mutated_flight],
    }

    # Strict validation rejects the tampered payload
    res = validate_conversational_output(payload, flights_input=flights)
    assert res.is_valid is False
    assert res.score == 0.0
    assert "XX999" in res.explanation

    # Runtime enforcement drops hallucinated XX999 and restores mutated DL265 to canonical $690
    with caplog.at_level(logging.WARNING):
        enforced = enforce_conversational_contract(payload, flights_input=flights)

    returned_numbers = [f["flight_number"] for f in enforced["flights_output"]]
    assert returned_numbers == ["AF006", "DL265"]
    assert enforced["flights_output"][1]["price"] == "$690"
    assert any("XX999" in rec.message and "DL265" in rec.message for rec in caplog.records)

    # Confirm the eval metric delegates to the exact same validator
    eval_instance = {
        "response": {"parts": [{"text": json.dumps(payload)}]},
        "session_inputs": {"state": {"flights_input": flights}},
    }
    eval_result = evaluate_schema_and_contract(eval_instance)
    assert eval_result["score"] == 0.0
    assert "XX999" in eval_result["explanation"]

    valid_eval_instance = {
        "response": {"parts": [{"text": json.dumps(enforced)}]},
        "session_inputs": {"state": {"flights_input": flights}},
    }
    assert evaluate_schema_and_contract(valid_eval_instance)["score"] == 1.0


# ---------------------------------------------------------------------------
# 3. PII-Safe Request Metadata Logging Tests
# ---------------------------------------------------------------------------


def test_sanitize_request_metadata_strips_user_text_and_history() -> None:
    """Raw user_message and conversational_history must never appear in sanitized metadata."""
    secret_msg = "My name is Jane Doe, SSN 123-45-6789, email jane@example.com"
    secret_hist_entry = "user: My passport number is P987654321"
    payload = {
        "session_id": "sess-abc-123",
        "user_message": secret_msg,
        "conversational_history": ["bot: Hello", secret_hist_entry],
        "flights_input": _sample_flights(),
        "flights_search_input": {
            "origin": "Paris",
            "destination": "New York",
            "departure_date": "2026-05-10",
            "return_date": "2026-05-20",
            "passengers": 2,
        },
    }

    sanitized = sanitize_request_metadata(payload)
    serialized = json.dumps(sanitized)

    assert sanitized["session_id"] == "sess-abc-123"
    assert sanitized["user_message_length"] == len(secret_msg)
    assert sanitized["conversational_history_turns"] == 2
    assert sanitized["flights_count"] == 2
    assert sanitized["origin"] == "Paris"
    assert sanitized["destination"] == "New York"
    assert sanitized["passengers"] == 2

    assert "user_message" not in sanitized
    assert "conversational_history" not in sanitized
    assert "Jane Doe" not in serialized
    assert "123-45-6789" not in serialized
    assert "P987654321" not in serialized


# ---------------------------------------------------------------------------
# 4. Cross-App Parity Tests
# ---------------------------------------------------------------------------


def test_telemetry_plugin_and_circuit_breaker_byte_for_byte_parity() -> None:
    """telemetry_plugin.py and circuit_breaker.py must remain byte-for-byte identical across both apps."""
    repo_root = Path(__file__).resolve().parents[3]
    for filename in ("telemetry_plugin.py", "circuit_breaker.py"):
        conv_file = repo_root / "conversational_app" / "app" / "app_utils" / filename
        fs_file = repo_root / "flights_search_app" / "app" / "app_utils" / filename
        assert conv_file.exists(), f"Missing {conv_file}"
        assert fs_file.exists(), f"Missing {fs_file}"
        assert conv_file.read_bytes() == fs_file.read_bytes(), (
            f"Drift detected between {conv_file} and {fs_file}"
        )
