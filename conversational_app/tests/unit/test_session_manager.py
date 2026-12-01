# Copyright (c) 2024 Maggie Mhanna
# All rights reserved.

"""Unit tests for in-memory and Vertex AI ADK session managers."""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

from fastapi.testclient import TestClient
from google.adk.events import Event
from google.adk.models.google_llm import Gemini
from google.adk.models.llm_response import LlmResponse
from google.adk.sessions import Session
from google.genai import types as genai_types

from app.app_utils.logging import setup_logging
from app.app_utils.session_manager import (
    BoundedInMemorySessionManager,
    VertexAiSessionManager,
    build_session_manager,
)
from app.config import DEFAULT_SESSION_USER_ID
from app.main import api, session_manager

logger = setup_logging(name=__name__)

BASE_FLIGHT_PARAMS = {
    "origin": "Paris",
    "destination": "New York",
    "departure_date": "2026-05-10",
    "return_date": "2026-05-20",
    "passengers": 1,
}


class _FakeVertexSessionStore:
    """In-memory stand-in for remote Vertex AI Agent Engine session persistence."""

    def __init__(self) -> None:
        self.sessions: Dict[Tuple[str, str, str], Session] = {}
        self.create_calls: List[Dict[str, Any]] = []
        self.delete_calls: List[Tuple[str, str, str]] = []
        self._id_counter = 0

    def next_session_id(self) -> str:
        self._id_counter += 1
        return f"vertex-sess-{self._id_counter}"


class _FakeVertexAiSessionService:
    """Offline mock of ``google.adk.sessions.VertexAiSessionService`` backed by a shared store."""

    def __init__(
        self,
        *,
        store: _FakeVertexSessionStore,
        project: Optional[str] = None,
        location: Optional[str] = None,
        agent_engine_id: Optional[str] = None,
    ) -> None:
        self.store = store
        self.project = project
        self.location = location
        self.agent_engine_id = agent_engine_id

    async def create_session(
        self,
        *,
        app_name: str,
        user_id: str,
        state: Optional[Dict[str, Any]] = None,
        session_id: Optional[str] = None,
        **kwargs: Any,
    ) -> Session:
        assigned_id = session_id or self.store.next_session_id()
        self.store.create_calls.append(
            {
                "app_name": app_name,
                "user_id": user_id,
                "session_id": session_id,
                "assigned_id": assigned_id,
                "state": dict(state or {}),
                "kwargs": dict(kwargs),
            }
        )
        session = Session(
            id=assigned_id,
            app_name=app_name,
            user_id=user_id,
            state=dict(state or {}),
        )
        self.store.sessions[(app_name, user_id, assigned_id)] = session
        return session

    async def get_session(
        self,
        *,
        app_name: str,
        user_id: str,
        session_id: str,
    ) -> Optional[Session]:
        stored = self.store.sessions.get((app_name, user_id, session_id))
        if stored is None:
            return None
        return Session(
            id=stored.id,
            app_name=stored.app_name,
            user_id=stored.user_id,
            state=dict(stored.state),
        )

    async def append_event(self, session: Session, event: Event) -> Event:
        key = (session.app_name, session.user_id, session.id)
        stored = self.store.sessions.get(key)
        if stored is not None and event.actions and event.actions.state_delta:
            stored.state.update(event.actions.state_delta)
            session.state.update(event.actions.state_delta)
        return event

    async def delete_session(
        self,
        *,
        app_name: str,
        user_id: str,
        session_id: str,
    ) -> None:
        key = (app_name, user_id, session_id)
        self.store.delete_calls.append(key)
        self.store.sessions.pop(key, None)


def _assert_raises_value_error(callable_fn, expected_substring: str) -> None:
    """Asserts ``callable_fn()`` raises ValueError containing ``expected_substring``."""
    try:
        callable_fn()
    except ValueError as exc:
        assert expected_substring in str(exc), (
            f"Expected {expected_substring!r} in ValueError message, got: {exc!r}"
        )
        return
    raise AssertionError(
        f"Expected ValueError containing {expected_substring!r}, but no error was raised."
    )


def test_session_manager_ttl_and_lru_eviction() -> None:
    """Verify TTL expiration, LRU eviction order, and history length capping."""
    current_time = 100.0

    def fake_clock() -> float:
        return current_time

    async def _run() -> None:
        nonlocal current_time
        mgr = BoundedInMemorySessionManager(
            app_name="test_app",
            ttl_seconds=60.0,
            max_sessions=2,
            max_history_messages=4,
            clock=fake_clock,
        )
        assert mgr.backend_name == "in_memory"

        # Create two sessions (at capacity)
        await mgr.prepare_turn(
            user_id="u1",
            session_id="s1",
            turn_state={"user_message": "hi"},
        )
        current_time += 10.0
        await mgr.prepare_turn(
            user_id="u1",
            session_id="s2",
            turn_state={"user_message": "hello"},
        )
        assert mgr.active_session_count == 2

        # Touch s1 so s2 becomes least-recently-used
        current_time += 10.0
        await mgr.append_turn(
            user_id="u1",
            session_id="s1",
            user_message="hi",
            agent_response="welcome",
        )

        # Adding s3 must evict s2 (LRU), keeping s1 and s3
        current_time += 10.0
        await mgr.prepare_turn(
            user_id="u1",
            session_id="s3",
            turn_state={"user_message": "third"},
        )
        assert mgr.active_session_count == 2
        assert (
            await mgr.service.get_session(
                app_name="test_app", user_id="u1", session_id="s2"
            )
            is None
        )
        assert (
            await mgr.service.get_session(
                app_name="test_app", user_id="u1", session_id="s1"
            )
            is not None
        )

        # Verify history capping at max_history_messages=4
        for idx in range(3):
            await mgr.append_turn(
                user_id="u1",
                session_id="s1",
                user_message=f"msg-{idx}",
                agent_response=f"resp-{idx}",
            )
        s1 = await mgr.service.get_session(
            app_name="test_app", user_id="u1", session_id="s1"
        )
        assert s1 is not None
        assert len(s1.state["conversational_history"]) == 4
        assert s1.state["conversational_history"] == [
            "user: msg-1",
            "bot: resp-1",
            "user: msg-2",
            "bot: resp-2",
        ]

        # Advance past TTL -> all sessions evicted on next check
        current_time += 120.0
        evicted = await mgr.evict_expired()
        assert evicted == 2
        assert mgr.active_session_count == 0

        # Passing session_id=None generates a UUIDv4 session ID automatically
        auto_session, auto_history = await mgr.prepare_turn(
            user_id="u1",
            session_id=None,
            turn_state={"user_message": "auto"},
        )
        assert auto_session.id
        assert auto_history == []

    asyncio.run(_run())


def test_multi_turn_stateful_conversation_without_frontend_history() -> None:
    """Verify backend persists conversational_history across turns using only session_id."""
    asyncio.run(session_manager.clear())
    seen_instructions: list[str] = []

    async def _fake_generate_content_async(self, llm_request, stream=False):
        sys_inst = getattr(llm_request.config, "system_instruction", "") or ""
        seen_instructions.append(str(sys_inst))
        turn_num = len(seen_instructions)
        body = {
            "agent_response": f"Reply number {turn_num}",
            "agent_decision": "continue",
        }
        yield LlmResponse(
            content=genai_types.Content(
                role="model",
                parts=[genai_types.Part.from_text(text=json.dumps(body))],
            ),
            partial=False,
        )

    with patch.object(
        Gemini, "generate_content_async", new=_fake_generate_content_async
    ):
        with TestClient(api) as client:
            # Turn 1: no session_id, no conversational_history
            resp1 = client.post(
                "/api/v1/run-conversational",
                json={
                    "user_message": "Hello, I want to fly to New York",
                    "flights_search_input": BASE_FLIGHT_PARAMS,
                    "flights_input": [],
                },
            )
            assert resp1.status_code == 200
            body1 = resp1.json()
            session_id = body1["session_id"]
            assert session_id
            assert body1["results"]["agent_response"] == "Reply number 1"

            # Turn 2: pass ONLY session_id (no conversational_history)
            resp2 = client.post(
                "/api/v1/run-conversational",
                json={
                    "session_id": session_id,
                    "user_message": "Can you keep it under 600 EUR?",
                    "flights_search_input": BASE_FLIGHT_PARAMS,
                    "flights_input": [],
                },
            )
            assert resp2.status_code == 200
            body2 = resp2.json()
            assert body2["session_id"] == session_id
            assert body2["results"]["agent_response"] == "Reply number 2"

            # Turn 2's prompt must contain Turn 1's user + bot history from server memory
            assert len(seen_instructions) == 2
            assert "user: Hello, I want to fly to New York" in seen_instructions[1]
            assert "bot: Reply number 1" in seen_instructions[1]

            # Simulate an instance switch: clear in-memory store, reuse same session_id
            asyncio.run(session_manager.clear())
            resp3 = client.post(
                "/api/v1/run-conversational",
                json={
                    "session_id": session_id,
                    "user_message": "Are there direct options?",
                    "flights_search_input": BASE_FLIGHT_PARAMS,
                    "flights_input": [],
                },
            )
            assert resp3.status_code == 200
            body3 = resp3.json()
            assert body3["session_id"] == session_id
            # Fresh session transparently created on new instance (no error, empty prior history)
            assert "user: Hello, I want to fly to New York" not in seen_instructions[2]

            # Verify DELETE /api/v1/sessions/{session_id}
            del1 = client.delete(f"/api/v1/sessions/{session_id}")
            assert del1.status_code == 200
            assert del1.json() == {"status": "deleted", "session_id": session_id}

            del2 = client.delete(f"/api/v1/sessions/{session_id}")
            assert del2.status_code == 200
            assert del2.json() == {"status": "not_found", "session_id": session_id}

            stored = asyncio.run(
                session_manager.service.get_session(
                    app_name="conversational_app",
                    user_id=DEFAULT_SESSION_USER_ID,
                    session_id=session_id,
                )
            )
            assert stored is None


def test_build_session_manager_factory_and_validation() -> None:
    """Verify build_session_manager selects backends and validates required config."""
    in_memory_mgr = build_session_manager("test_app", backend="in_memory")
    assert isinstance(in_memory_mgr, BoundedInMemorySessionManager)
    assert in_memory_mgr.backend_name == "in_memory"

    _assert_raises_value_error(
        lambda: build_session_manager("test_app", backend="redis"),
        "Unsupported session backend",
    )
    _assert_raises_value_error(
        lambda: build_session_manager(
            "test_app",
            backend="vertex",
            project="",
            location="europe-west9",
            agent_engine_id="123456789",
        ),
        "GOOGLE_CLOUD_PROJECT",
    )
    _assert_raises_value_error(
        lambda: build_session_manager(
            "test_app",
            backend="vertex",
            project="my-gcp-project",
            location="europe-west9",
            agent_engine_id="",
        ),
        "VERTEX_AGENT_ENGINE_ID",
    )

    store = _FakeVertexSessionStore()
    captured_init: Dict[str, Any] = {}

    def _fake_vertex_ctor(*, project=None, location=None, agent_engine_id=None):
        captured_init.update(
            project=project,
            location=location,
            agent_engine_id=agent_engine_id,
        )
        return _FakeVertexAiSessionService(
            store=store,
            project=project,
            location=location,
            agent_engine_id=agent_engine_id,
        )

    with patch(
        "app.app_utils.session_manager.VertexAiSessionService",
        side_effect=_fake_vertex_ctor,
    ):
        vertex_mgr = build_session_manager(
            "test_app",
            backend="vertex",
            project="travel-agent-proj",
            location="europe-west9",
            agent_engine_id="987654321",
            ttl_seconds=900,
            max_history_messages=20,
        )
        assert isinstance(vertex_mgr, VertexAiSessionManager)
        assert vertex_mgr.backend_name == "vertex"
        assert captured_init == {
            "project": "travel-agent-proj",
            "location": "europe-west9",
            "agent_engine_id": "987654321",
        }

        _assert_raises_value_error(
            lambda: VertexAiSessionManager(
                app_name="test_app",
                project="travel-agent-proj",
                location="",
                agent_engine_id="987654321",
            ),
            "VERTEX_SESSION_LOCATION",
        )
        _assert_raises_value_error(
            lambda: VertexAiSessionManager(
                app_name="test_app",
                project="travel-agent-proj",
                location="europe-west9",
                agent_engine_id="987654321",
                ttl_seconds=0,
            ),
            "ttl_seconds",
        )


def test_vertex_session_manager_create_with_ttl_and_assigned_id() -> None:
    """Verify VertexAiSessionManager passes ttl on create_session and honors assigned IDs."""
    store = _FakeVertexSessionStore()

    async def _run() -> None:
        with patch(
            "app.app_utils.session_manager.VertexAiSessionService",
            side_effect=lambda **kw: _FakeVertexAiSessionService(store=store, **kw),
        ):
            mgr = VertexAiSessionManager(
                app_name="conversational_app",
                project="travel-agent-proj",
                location="europe-west9",
                agent_engine_id="123456",
                ttl_seconds=1200,
                max_history_messages=10,
            )

            # session_id=None lets Vertex AI assign a server-side session ID
            session, history = await mgr.prepare_turn(
                user_id="user-1",
                session_id=None,
                turn_state={"user_message": "Find flights to Tokyo"},
            )
            assert session.id == "vertex-sess-1"
            assert history == []
            assert len(store.create_calls) == 1
            assert store.create_calls[0]["session_id"] is None
            assert store.create_calls[0]["kwargs"] == {"ttl": "86400s"}

            # Missing explicit session_id transparently creates a durable session with TTL
            session2, history2 = await mgr.prepare_turn(
                user_id="user-1",
                session_id="custom-session-42",
                turn_state={"user_message": "Hello again"},
            )
            assert session2.id == "custom-session-42"
            assert history2 == []
            assert store.create_calls[1]["session_id"] == "custom-session-42"
            assert store.create_calls[1]["kwargs"] == {"ttl": "86400s"}

    asyncio.run(_run())


def test_vertex_session_manager_persists_across_container_restart() -> None:
    """Verify multi-turn state survives creating a brand-new VertexAiSessionManager instance."""
    shared_remote_store = _FakeVertexSessionStore()

    async def _run() -> None:
        with patch(
            "app.app_utils.session_manager.VertexAiSessionService",
            side_effect=lambda **kw: _FakeVertexAiSessionService(
                store=shared_remote_store, **kw
            ),
        ):
            # Container A handles Turn 1
            container_a_mgr = VertexAiSessionManager(
                app_name="conversational_app",
                project="travel-agent-proj",
                location="europe-west9",
                agent_engine_id="123456",
                ttl_seconds=1800,
                max_history_messages=10,
            )
            session_t1, history_t1 = await container_a_mgr.prepare_turn(
                user_id="traveler-9",
                session_id=None,
                turn_state={"user_message": "I want a beach vacation"},
            )
            assert history_t1 == []
            assigned_id = session_t1.id
            await container_a_mgr.append_turn(
                user_id="traveler-9",
                session_id=assigned_id,
                user_message="I want a beach vacation",
                agent_response="How about Crete or Mallorca?",
            )

            # Simulate container restart / scale-out: brand-new manager on Container B
            container_b_mgr = VertexAiSessionManager(
                app_name="conversational_app",
                project="travel-agent-proj",
                location="europe-west9",
                agent_engine_id="123456",
                ttl_seconds=1800,
                max_history_messages=10,
            )
            session_t2, history_t2 = await container_b_mgr.prepare_turn(
                user_id="traveler-9",
                session_id=assigned_id,
                turn_state={"user_message": "Crete sounds great!"},
            )
            assert session_t2.id == assigned_id
            assert history_t2 == [
                "user: I want a beach vacation",
                "bot: How about Crete or Mallorca?",
            ]
            assert session_t2.state["user_message"] == "Crete sounds great!"
            assert session_t2.state["conversational_history"] == history_t2

            updated = await container_b_mgr.append_turn(
                user_id="traveler-9",
                session_id=assigned_id,
                user_message="Crete sounds great!",
                agent_response="Searching direct flights to Heraklion.",
            )
            assert updated == [
                "user: I want a beach vacation",
                "bot: How about Crete or Mallorca?",
                "user: Crete sounds great!",
                "bot: Searching direct flights to Heraklion.",
            ]

    asyncio.run(_run())


def test_vertex_session_manager_reset_delete_and_history_cap() -> None:
    """Verify retry reset, history capping, locking, clear, and delete semantics."""
    store = _FakeVertexSessionStore()

    async def _run() -> None:
        with patch(
            "app.app_utils.session_manager.VertexAiSessionService",
            side_effect=lambda **kw: _FakeVertexAiSessionService(store=store, **kw),
        ):
            mgr = VertexAiSessionManager(
                app_name="conversational_app",
                project="travel-agent-proj",
                location="europe-west9",
                agent_engine_id="123456",
                ttl_seconds=600,
                max_history_messages=4,
            )

            # Per-session lock identity
            lock1 = mgr.get_lock(user_id="u1", session_id="s1")
            lock2 = mgr.get_lock(user_id="u1", session_id="s1")
            assert lock1 is lock2

            session, _ = await mgr.prepare_turn(
                user_id="u1",
                session_id="s1",
                turn_state={"user_message": "first"},
            )
            assert session.id == "s1"

            # Append 3 turns (6 messages) -> capped at last 4 messages
            for idx in range(3):
                history = await mgr.append_turn(
                    user_id="u1",
                    session_id="s1",
                    user_message=f"q-{idx}",
                    agent_response=f"a-{idx}",
                )
            assert history == [
                "user: q-1",
                "bot: a-1",
                "user: q-2",
                "bot: a-2",
            ]

            # Reset session for failover retry preserves snapshot and sets TTL
            snapshot = ["user: q-1", "bot: a-1"]
            recreated = await mgr.reset_session_for_retry(
                user_id="u1",
                session_id="s1",
                turn_state={"user_message": "retry-msg"},
                history_snapshot=snapshot,
            )
            assert recreated.id == "s1"
            assert recreated.state["user_message"] == "retry-msg"
            assert recreated.state["conversational_history"] == snapshot
            assert store.create_calls[-1]["kwargs"] == {"ttl": "86400s"}
            assert ("conversational_app", "u1", "s1") in store.delete_calls

            # clear() drops local locks without deleting remote Vertex sessions
            await mgr.clear()
            assert mgr.get_lock(user_id="u1", session_id="s1") is not lock1
            assert ("conversational_app", "u1", "s1") in store.sessions

            # delete_session returns True when found, False when already gone
            assert await mgr.delete_session(user_id="u1", session_id="s1") is True
            assert await mgr.delete_session(user_id="u1", session_id="s1") is False

            # append_turn on missing session returns empty list safely
            assert (
                await mgr.append_turn(
                    user_id="u1",
                    session_id="s1",
                    user_message="ghost",
                    agent_response="none",
                )
                == []
            )

    asyncio.run(_run())


if __name__ == "__main__":
    try:
        test_session_manager_ttl_and_lru_eviction()
        logger.info("✅ test_session_manager_ttl_and_lru_eviction passed!")
        test_multi_turn_stateful_conversation_without_frontend_history()
        logger.info(
            "✅ test_multi_turn_stateful_conversation_without_frontend_history passed!"
        )
        test_build_session_manager_factory_and_validation()
        logger.info("✅ test_build_session_manager_factory_and_validation passed!")
        test_vertex_session_manager_create_with_ttl_and_assigned_id()
        logger.info(
            "✅ test_vertex_session_manager_create_with_ttl_and_assigned_id passed!"
        )
        test_vertex_session_manager_persists_across_container_restart()
        logger.info(
            "✅ test_vertex_session_manager_persists_across_container_restart passed!"
        )
        test_vertex_session_manager_reset_delete_and_history_cap()
        logger.info(
            "✅ test_vertex_session_manager_reset_delete_and_history_cap passed!"
        )
        logger.info("🎉 All session manager unit tests passed!")
    except Exception as exc:
        logger.exception(f"❌ Session manager test failed: {exc}")
        sys.exit(1)
