# Copyright (c) 2024 Maggie Mhanna
# All rights reserved.

"""Locust load-test suite for the Travel Agent microservices.

Simulates realistic end-to-end user traffic against ``flights_search_app`` and
``conversational_app``:

1. Readiness probes (``GET /readyz``) on both services.
2. Flight searches (``POST /api/v1/run-flights-search``).
3. Multi-turn conversational flows (``POST /api/v1/run-conversational``) that
   preserve the server-assigned ``session_id`` across turns and release
   server-side state via ``DELETE /api/v1/sessions/{session_id}``.

Configure target hosts via environment variables (see ``tests/load/README.md``):
- ``FLIGHTS_SEARCH_HOST`` (default: ``http://127.0.0.1:8000``)
- ``CONVERSATIONAL_HOST`` (default: ``http://127.0.0.1:8001``)
"""

from __future__ import annotations

import os
from typing import Any, Dict, List

from locust import HttpUser, between, task

FLIGHTS_SEARCH_HOST = os.getenv("FLIGHTS_SEARCH_HOST", "http://127.0.0.1:8000").rstrip(
    "/"
)
CONVERSATIONAL_HOST = os.getenv("CONVERSATIONAL_HOST", "http://127.0.0.1:8001").rstrip(
    "/"
)

DEFAULT_FLIGHT_SEARCH_PAYLOAD: Dict[str, Any] = {
    "origin": os.getenv("LOAD_TEST_ORIGIN", "Paris"),
    "destination": os.getenv("LOAD_TEST_DESTINATION", "New York"),
    "departure_date": os.getenv("LOAD_TEST_DEPARTURE_DATE", "2026-06-15"),
    "return_date": os.getenv("LOAD_TEST_RETURN_DATE", "2026-06-22"),
    "passengers": int(os.getenv("LOAD_TEST_PASSENGERS", "1")),
}

FALLBACK_SAMPLE_FLIGHTS: List[Dict[str, Any]] = [
    {
        "origin": "Paris (CDG)",
        "destination": "New York (JFK)",
        "departure_date": "2026-06-15",
        "return_date": "2026-06-22",
        "departure_time": "10:30",
        "arrival_time": "13:00",
        "return_time": "17:30",
        "return_arrival_time": "06:45 +1",
        "price": "650 EUR",
        "airline": "Air France",
        "flight_number": "AF006",
        "stops": 0,
        "stopover_cities": [],
    },
    {
        "origin": "Paris (CDG)",
        "destination": "New York (JFK)",
        "departure_date": "2026-06-15",
        "return_date": "2026-06-22",
        "departure_time": "14:00",
        "arrival_time": "19:15",
        "return_time": "20:00",
        "return_arrival_time": "11:20 +1",
        "price": "510 EUR",
        "airline": "Delta",
        "flight_number": "DL265",
        "stops": 1,
        "stopover_cities": ["Boston"],
    },
]


class TravelAgentUser(HttpUser):
    """Simulated traveler exercising readiness, flight search, and multi-turn chat."""

    host = CONVERSATIONAL_HOST
    wait_time = between(1, 3)

    def on_start(self) -> None:
        """Initialize per-user cached flight search results."""
        self.cached_flights: List[Dict[str, Any]] = list(FALLBACK_SAMPLE_FLIGHTS)

    @task(1)
    def check_readiness(self) -> None:
        """Verify ``GET /readyz`` on both conversational and flights-search services."""
        with self.client.get(
            f"{CONVERSATIONAL_HOST}/readyz",
            name="conversational:/readyz",
            catch_response=True,
        ) as conv_resp:
            if conv_resp.status_code != 200:
                conv_resp.failure(
                    f"Conversational /readyz returned {conv_resp.status_code}"
                )

        with self.client.get(
            f"{FLIGHTS_SEARCH_HOST}/readyz",
            name="flights_search:/readyz",
            catch_response=True,
        ) as fs_resp:
            if fs_resp.status_code != 200:
                fs_resp.failure(
                    f"Flights Search /readyz returned {fs_resp.status_code}"
                )

    @task(2)
    def run_flights_search(self) -> None:
        """Execute ``POST /api/v1/run-flights-search`` and cache valid flights."""
        with self.client.post(
            f"{FLIGHTS_SEARCH_HOST}/api/v1/run-flights-search",
            json=DEFAULT_FLIGHT_SEARCH_PAYLOAD,
            name="flights_search:/api/v1/run-flights-search",
            catch_response=True,
        ) as response:
            if response.status_code != 200:
                response.failure(f"Unexpected HTTP {response.status_code}")
                return

            try:
                body = response.json()
            except ValueError as exc:
                response.failure(f"Invalid JSON response: {exc}")
                return

            if body.get("status") != "success":
                response.failure(f"Unexpected status payload: {body.get('status')!r}")
                return

            results = body.get("results") or []
            if results and isinstance(results[0], dict):
                flights = results[0].get("flights")
                if isinstance(flights, list) and flights:
                    self.cached_flights = flights

    @task(3)
    def run_multi_turn_conversational(self) -> None:
        """Execute a 2-turn stateful chat preserving ``session_id`` and clean up."""
        turn_1_payload = {
            "user_message": "Show me direct flights only",
            "flights_search_input": DEFAULT_FLIGHT_SEARCH_PAYLOAD,
            "flights_input": self.cached_flights,
        }

        session_id = None
        with self.client.post(
            f"{CONVERSATIONAL_HOST}/api/v1/run-conversational",
            json=turn_1_payload,
            name="conversational:/api/v1/run-conversational [turn 1]",
            catch_response=True,
        ) as resp_1:
            if resp_1.status_code != 200:
                resp_1.failure(f"Turn 1 returned HTTP {resp_1.status_code}")
                return
            try:
                body_1 = resp_1.json()
            except ValueError as exc:
                resp_1.failure(f"Turn 1 invalid JSON: {exc}")
                return
            session_id = body_1.get("session_id")
            if not session_id:
                resp_1.failure("Turn 1 response missing session_id")
                return

        turn_2_payload = {
            "session_id": session_id,
            "user_message": "Actually, keep flights under 600 EUR instead",
            "flights_search_input": DEFAULT_FLIGHT_SEARCH_PAYLOAD,
            "flights_input": self.cached_flights,
        }
        with self.client.post(
            f"{CONVERSATIONAL_HOST}/api/v1/run-conversational",
            json=turn_2_payload,
            name="conversational:/api/v1/run-conversational [turn 2]",
            catch_response=True,
        ) as resp_2:
            if resp_2.status_code != 200:
                resp_2.failure(f"Turn 2 returned HTTP {resp_2.status_code}")
            else:
                try:
                    body_2 = resp_2.json()
                    if body_2.get("session_id") != session_id:
                        resp_2.failure(
                            f"Session ID drifted: expected {session_id!r}, got {body_2.get('session_id')!r}"
                        )
                except ValueError as exc:
                    resp_2.failure(f"Turn 2 invalid JSON: {exc}")

        # Clean up server-side session state after the multi-turn workflow completes
        with self.client.delete(
            f"{CONVERSATIONAL_HOST}/api/v1/sessions/{session_id}",
            name="conversational:DELETE /api/v1/sessions/{session_id}",
            catch_response=True,
        ) as del_resp:
            if del_resp.status_code != 200:
                del_resp.failure(
                    f"Session cleanup returned HTTP {del_resp.status_code}"
                )
