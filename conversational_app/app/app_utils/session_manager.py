# Copyright (c) 2024 Maggie Mhanna
# All rights reserved.

"""ADK session managers for local in-memory and durable Vertex AI backends.

Provides two interchangeable async session managers sharing a common interface:

- :class:`BoundedInMemorySessionManager` for local development and offline unit tests,
  backed by ADK's ``InMemorySessionService`` with TTL expiration and LRU eviction.
- :class:`VertexAiSessionManager` for production multi-instance deployments, backed by
  ADK's durable ``VertexAiSessionService`` so conversation history survives container
  restarts and horizontal scaling.

Use :func:`build_session_manager` to construct the configured backend from environment
settings or explicit parameters.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import time
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
from uuid import uuid4

from google.adk.events import Event, EventActions
from google.adk.sessions import (
    BaseSessionService,
    InMemorySessionService,
    Session,
    VertexAiSessionService,
)

from app.app_utils.logging import setup_logging
from app.config import (
    GOOGLE_CLOUD_PROJECT,
    MAX_HISTORY_MESSAGES,
    MAX_IN_MEMORY_SESSIONS,
    SESSION_BACKEND,
    SESSION_TTL_SECONDS,
    VERTEX_AGENT_ENGINE_ID,
    VERTEX_SESSION_LOCATION,
)

logger = setup_logging(name=__name__)

SessionKey = Tuple[str, str]
_NEW_SESSION_LOCK_ID = "__new_session__"


def _trim_history(history: List[str], max_messages: int) -> List[str]:
    """Keeps only the most recent messages up to ``max_messages``.

    Args:
        history: Ordered list of conversation history entries (oldest first).
        max_messages: Maximum number of entries to retain.

    Returns:
        A list containing at most the last ``max_messages`` entries.
    """
    if len(history) <= max_messages:
        return history
    return history[-max_messages:]


def _format_ttl_duration(ttl_seconds: float) -> str:
    """Formats a positive TTL in seconds as a Vertex AI duration string (e.g. ``'1800s'``).

    Args:
        ttl_seconds: Time-to-live duration in seconds.

    Returns:
        Protobuf-style duration string ending in ``'s'``.

    Raises:
        ValueError: If ``ttl_seconds`` is less than 1 second.
    """
    whole_seconds = int(ttl_seconds)
    if whole_seconds <= 0:
        raise ValueError("ttl_seconds must be >= 1 second.")
    return f"{whole_seconds}s"


class BoundedInMemorySessionManager:
    """Wraps a process-wide ADK InMemorySessionService with TTL, LRU eviction, and locks.

    Intended for local development and offline unit tests where sessions live inside a
    single Python process.
    """

    def __init__(
        self,
        *,
        app_name: str,
        ttl_seconds: float = SESSION_TTL_SECONDS,
        max_sessions: int = MAX_IN_MEMORY_SESSIONS,
        max_history_messages: int = MAX_HISTORY_MESSAGES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Initializes the bounded in-memory session manager.

        Args:
            app_name: ADK application name used to namespace sessions.
            ttl_seconds: Idle time in seconds before a session is evicted.
            max_sessions: Maximum number of concurrent sessions kept in memory.
            max_history_messages: Maximum number of history entries retained per session.
            clock: Monotonic clock callable returning current time in seconds.

        Raises:
            ValueError: If ``ttl_seconds``, ``max_sessions``, or ``max_history_messages``
                is not strictly positive.
        """
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0.")
        if max_sessions <= 0:
            raise ValueError("max_sessions must be > 0.")
        if max_history_messages <= 0:
            raise ValueError("max_history_messages must be > 0.")

        self._app_name = app_name
        self._ttl_seconds = float(ttl_seconds)
        self._max_sessions = int(max_sessions)
        self._max_history_messages = int(max_history_messages)
        self._clock = clock

        self.service: BaseSessionService = InMemorySessionService()
        self._last_access: OrderedDict[SessionKey, float] = OrderedDict()
        self._locks: Dict[SessionKey, asyncio.Lock] = {}

    @property
    def backend_name(self) -> str:
        """Returns the identifier for this session backend (``'in_memory'``).

        Returns:
            The string ``'in_memory'``.
        """
        return "in_memory"

    @property
    def active_session_count(self) -> int:
        """Returns the number of currently tracked in-memory sessions.

        Returns:
            Count of non-evicted sessions currently tracked by this manager.
        """
        return len(self._last_access)

    def get_lock(
        self, *, user_id: str, session_id: Optional[str]
    ) -> asyncio.Lock:
        """Returns a per-session ``asyncio.Lock`` to serialize concurrent turns.

        Args:
            user_id: Identifier of the user owning the session.
            session_id: Session identifier, or ``None`` for a newly initiated session.

        Returns:
            An ``asyncio.Lock`` scoped to ``(user_id, session_id)``.
        """
        key: SessionKey = (user_id, session_id or _NEW_SESSION_LOCK_ID)
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def evict_expired(self) -> int:
        """Deletes all sessions whose idle time meets or exceeds ``ttl_seconds``.

        Returns:
            The number of expired sessions that were evicted.
        """
        now = self._clock()
        expired_keys: List[SessionKey] = []
        for key, last_ts in self._last_access.items():
            if now - last_ts >= self._ttl_seconds:
                expired_keys.append(key)
            else:
                # OrderedDict is sorted by recency (oldest first), so we can stop early.
                break

        for user_id, session_id in expired_keys:
            await self._delete_key((user_id, session_id))

        if expired_keys:
            logger.info("Evicted %d expired in-memory session(s).", len(expired_keys))
        return len(expired_keys)

    async def prepare_turn(
        self,
        *,
        user_id: str,
        session_id: Optional[str],
        turn_state: Dict[str, Any],
    ) -> Tuple[Session, List[str]]:
        """Loads an existing session (preserving history) or transparently creates one.

        If ``session_id`` is ``None`` or empty, a new UUIDv4 session identifier is
        generated automatically.

        Args:
            user_id: Identifier of the user owning the session.
            session_id: Existing session identifier, or ``None`` to create a new session.
            turn_state: Per-turn state dictionary merged into the session before running.

        Returns:
            A tuple ``(session, history_snapshot)`` containing the active ADK ``Session``
            and the trimmed pre-turn ``conversational_history`` list.
        """
        await self.evict_expired()
        resolved_session_id = session_id or str(uuid4())
        key: SessionKey = (user_id, resolved_session_id)

        existing = await self.service.get_session(
            app_name=self._app_name,
            user_id=user_id,
            session_id=resolved_session_id,
        )

        if existing is not None:
            history = _trim_history(
                list(existing.state.get("conversational_history") or []),
                self._max_history_messages,
            )
            state_delta = {
                **turn_state,
                "conversational_history": history,
            }
            await self.service.append_event(
                existing,
                Event(
                    invocation_id=f"turn-init-{uuid4().hex}",
                    author="user",
                    actions=EventActions(state_delta=state_delta),
                ),
            )
            self._touch(key)
            refreshed = await self.service.get_session(
                app_name=self._app_name,
                user_id=user_id,
                session_id=resolved_session_id,
            )
            return refreshed or existing, history

        # Enforce LRU capacity before creating a new session
        while len(self._last_access) >= self._max_sessions:
            oldest_key, _ = next(iter(self._last_access.items()))
            await self._delete_key(oldest_key)

        seed_history = _trim_history(
            list(turn_state.get("conversational_history") or []),
            self._max_history_messages,
        )
        initial_state = {
            **turn_state,
            "conversational_history": seed_history,
        }
        created = await self.service.create_session(
            app_name=self._app_name,
            user_id=user_id,
            session_id=resolved_session_id,
            state=initial_state,
        )
        self._touch(key)
        return created, seed_history

    async def reset_session_for_retry(
        self,
        *,
        user_id: str,
        session_id: str,
        turn_state: Dict[str, Any],
        history_snapshot: List[str],
    ) -> Session:
        """Rebuilds a clean session from the pre-turn snapshot before failover retry.

        Args:
            user_id: Identifier of the user owning the session.
            session_id: Identifier of the session to reset.
            turn_state: Per-turn state dictionary to restore on the fresh session.
            history_snapshot: Pre-turn ``conversational_history`` snapshot to preserve.

        Returns:
            The newly recreated ADK ``Session``.
        """
        key: SessionKey = (user_id, session_id)
        await self.service.delete_session(
            app_name=self._app_name,
            user_id=user_id,
            session_id=session_id,
        )
        recreated = await self.service.create_session(
            app_name=self._app_name,
            user_id=user_id,
            session_id=session_id,
            state={
                **turn_state,
                "conversational_history": _trim_history(
                    list(history_snapshot), self._max_history_messages
                ),
            },
        )
        self._touch(key)
        return recreated

    async def append_turn(
        self,
        *,
        user_id: str,
        session_id: str,
        user_message: str,
        agent_response: Optional[str],
    ) -> List[str]:
        """Appends the completed user/bot exchange to the session's conversation history.

        Args:
            user_id: Identifier of the user owning the session.
            session_id: Identifier of the active session.
            user_message: User prompt text from the completed turn.
            agent_response: Assistant reply text from the completed turn, or ``None``.

        Returns:
            The updated, trimmed ``conversational_history`` list (or ``[]`` if the
            session no longer exists).
        """
        session = await self.service.get_session(
            app_name=self._app_name,
            user_id=user_id,
            session_id=session_id,
        )
        if session is None:
            return []

        history = list(session.state.get("conversational_history") or [])
        history.append(f"user: {user_message}")
        if agent_response:
            history.append(f"bot: {agent_response}")
        history = _trim_history(history, self._max_history_messages)

        await self.service.append_event(
            session,
            Event(
                invocation_id=f"turn-commit-{uuid4().hex}",
                author="user",
                actions=EventActions(state_delta={"conversational_history": history}),
            ),
        )
        self._touch((user_id, session_id))
        return history

    async def delete_session(self, *, user_id: str, session_id: str) -> bool:
        """Deletes a session if present.

        Args:
            user_id: Identifier of the user owning the session.
            session_id: Identifier of the session to delete.

        Returns:
            ``True`` if the session existed before deletion, ``False`` otherwise.
        """
        key: SessionKey = (user_id, session_id)
        existed = key in self._last_access or (
            await self.service.get_session(
                app_name=self._app_name,
                user_id=user_id,
                session_id=session_id,
            )
            is not None
        )
        await self._delete_key(key)
        return existed

    async def clear(self) -> None:
        """Clears all tracked sessions and locks from memory (useful for test isolation)."""
        for key in list(self._last_access.keys()):
            await self._delete_key(key)
        self._locks.clear()

    def _touch(self, key: SessionKey) -> None:
        self._last_access[key] = self._clock()
        self._last_access.move_to_end(key)

    async def _delete_key(self, key: SessionKey) -> None:
        user_id, session_id = key
        self._last_access.pop(key, None)
        lock = self._locks.get(key)
        if lock is not None and not lock.locked():
            self._locks.pop(key, None)
        await self.service.delete_session(
            app_name=self._app_name,
            user_id=user_id,
            session_id=session_id,
        )


class VertexAiSessionManager:
    """Durable session manager backed by ADK's ``VertexAiSessionService``.

    Persists session state and events in Vertex AI Agent Engine Sessions so multi-turn
    conversations survive container restarts, deployments, and horizontal scaling across
    Cloud Run instances.
    """

    def __init__(
        self,
        *,
        app_name: str,
        project: str,
        location: str,
        agent_engine_id: str,
        ttl_seconds: float = SESSION_TTL_SECONDS,
        max_history_messages: int = MAX_HISTORY_MESSAGES,
    ) -> None:
        """Initializes the Vertex AI durable session manager.

        Args:
            app_name: ADK application name passed to the session service.
            project: Google Cloud project ID hosting the Agent Engine resource.
            location: Vertex AI region (e.g. ``'europe-west9'``).
            agent_engine_id: Numeric Vertex AI Agent Engine / Reasoning Engine ID.
            ttl_seconds: Session TTL in seconds passed to Vertex AI on session creation.
            max_history_messages: Maximum number of history entries retained per session.

        Raises:
            ValueError: If ``project``, ``location``, or ``agent_engine_id`` is empty,
                or if ``ttl_seconds`` / ``max_history_messages`` is not strictly positive.
        """
        resolved_project = (project or "").strip()
        resolved_location = (location or "").strip()
        resolved_engine_id = (agent_engine_id or "").strip()

        if not resolved_project:
            raise ValueError(
                "GOOGLE_CLOUD_PROJECT (project) is required when SESSION_BACKEND='vertex'."
            )
        if not resolved_location:
            raise ValueError(
                "VERTEX_SESSION_LOCATION (location) is required when SESSION_BACKEND='vertex'."
            )
        if not resolved_engine_id:
            raise ValueError(
                "VERTEX_AGENT_ENGINE_ID (agent_engine_id) is required when SESSION_BACKEND='vertex'."
            )
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0.")
        if max_history_messages <= 0:
            raise ValueError("max_history_messages must be > 0.")

        self._app_name = app_name
        self._project = resolved_project
        self._location = resolved_location
        self._agent_engine_id = resolved_engine_id
        # Vertex AI Agent Engine Sessions enforces a minimum TTL of 24 hours (86400s).
        effective_ttl = max(float(ttl_seconds), 86400.0)
        self._ttl_seconds = effective_ttl
        self._ttl_duration = _format_ttl_duration(self._ttl_seconds)
        self._max_history_messages = int(max_history_messages)

        self.service: BaseSessionService = VertexAiSessionService(
            project=self._project,
            location=self._location,
            agent_engine_id=self._agent_engine_id,
        )
        self._locks: Dict[SessionKey, asyncio.Lock] = {}

    @property
    def backend_name(self) -> str:
        """Returns the identifier for this session backend (``'vertex'``).

        Returns:
            The string ``'vertex'``.
        """
        return "vertex"

    def get_lock(
        self, *, user_id: str, session_id: Optional[str]
    ) -> asyncio.Lock:
        """Returns an in-process per-session ``asyncio.Lock`` to serialize concurrent turns.

        Args:
            user_id: Identifier of the user owning the session.
            session_id: Session identifier, or ``None`` for a newly initiated session.

        Returns:
            An ``asyncio.Lock`` scoped to ``(user_id, session_id)``.
        """
        key: SessionKey = (user_id, session_id or _NEW_SESSION_LOCK_ID)
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def prepare_turn(
        self,
        *,
        user_id: str,
        session_id: Optional[str],
        turn_state: Dict[str, Any],
    ) -> Tuple[Session, List[str]]:
        """Loads an existing Vertex AI session or creates a new durable session with TTL.

        When ``session_id`` is ``None`` or not found in Vertex AI, a new session is
        created with ``ttl=f"{int(ttl_seconds)}s"``. Callers must always use the
        returned ``session.id``, as Vertex AI may assign its own server-side session ID.

        Args:
            user_id: Identifier of the user owning the session.
            session_id: Existing Vertex AI session ID, or ``None`` to let Vertex AI assign one.
            turn_state: Per-turn state dictionary merged into the session before running.

        Returns:
            A tuple ``(session, history_snapshot)`` containing the active ADK ``Session``
            (with authoritative ``session.id``) and the trimmed pre-turn
            ``conversational_history`` list.
        """
        existing: Optional[Session] = None
        if session_id:
            existing = await self.service.get_session(
                app_name=self._app_name,
                user_id=user_id,
                session_id=session_id,
            )

        if existing is not None:
            history = _trim_history(
                list(existing.state.get("conversational_history") or []),
                self._max_history_messages,
            )
            state_delta = {
                **turn_state,
                "conversational_history": history,
            }
            await self.service.append_event(
                existing,
                Event(
                    invocation_id=f"turn-init-{uuid4().hex}",
                    author="user",
                    actions=EventActions(state_delta=state_delta),
                ),
            )
            refreshed = await self.service.get_session(
                app_name=self._app_name,
                user_id=user_id,
                session_id=existing.id,
            )
            return refreshed or existing, history

        seed_history = _trim_history(
            list(turn_state.get("conversational_history") or []),
            self._max_history_messages,
        )
        initial_state = {
            **turn_state,
            "conversational_history": seed_history,
        }
        create_kwargs: Dict[str, Any] = {
            "app_name": self._app_name,
            "user_id": user_id,
            "state": initial_state,
            "ttl": self._ttl_duration,
        }
        if session_id:
            create_kwargs["session_id"] = session_id

        created = await self.service.create_session(**create_kwargs)
        return created, seed_history

    async def reset_session_for_retry(
        self,
        *,
        user_id: str,
        session_id: str,
        turn_state: Dict[str, Any],
        history_snapshot: List[str],
    ) -> Session:
        """Deletes a failed turn's session and recreates a clean one from the snapshot.

        Callers should use the returned ``session.id`` for the retry run in case Vertex AI
        assigns a new identifier upon recreation.

        Args:
            user_id: Identifier of the user owning the session.
            session_id: Identifier of the session to reset.
            turn_state: Per-turn state dictionary to restore on the fresh session.
            history_snapshot: Pre-turn ``conversational_history`` snapshot to preserve.

        Returns:
            The newly recreated ADK ``Session``.
        """
        await self.service.delete_session(
            app_name=self._app_name,
            user_id=user_id,
            session_id=session_id,
        )
        recreated = await self.service.create_session(
            app_name=self._app_name,
            user_id=user_id,
            session_id=session_id,
            state={
                **turn_state,
                "conversational_history": _trim_history(
                    list(history_snapshot), self._max_history_messages
                ),
            },
            ttl=self._ttl_duration,
        )
        return recreated

    async def append_turn(
        self,
        *,
        user_id: str,
        session_id: str,
        user_message: str,
        agent_response: Optional[str],
    ) -> List[str]:
        """Appends the completed user/bot exchange to the durable Vertex AI session.

        Args:
            user_id: Identifier of the user owning the session.
            session_id: Identifier of the active Vertex AI session.
            user_message: User prompt text from the completed turn.
            agent_response: Assistant reply text from the completed turn, or ``None``.

        Returns:
            The updated, trimmed ``conversational_history`` list (or ``[]`` if the
            session no longer exists).
        """
        session = await self.service.get_session(
            app_name=self._app_name,
            user_id=user_id,
            session_id=session_id,
        )
        if session is None:
            return []

        history = list(session.state.get("conversational_history") or [])
        history.append(f"user: {user_message}")
        if agent_response:
            history.append(f"bot: {agent_response}")
        history = _trim_history(history, self._max_history_messages)

        await self.service.append_event(
            session,
            Event(
                invocation_id=f"turn-commit-{uuid4().hex}",
                author="user",
                actions=EventActions(state_delta={"conversational_history": history}),
            ),
        )
        return history

    async def delete_session(self, *, user_id: str, session_id: str) -> bool:
        """Deletes a Vertex AI session if it exists.

        Args:
            user_id: Identifier of the user owning the session.
            session_id: Identifier of the session to delete.

        Returns:
            ``True`` if the session existed and was deleted, ``False`` if not found.
        """
        key: SessionKey = (user_id, session_id)
        lock = self._locks.get(key)
        if lock is not None and not lock.locked():
            self._locks.pop(key, None)

        existing = await self.service.get_session(
            app_name=self._app_name,
            user_id=user_id,
            session_id=session_id,
        )
        if existing is None:
            return False

        await self.service.delete_session(
            app_name=self._app_name,
            user_id=user_id,
            session_id=session_id,
        )
        return True

    async def clear(self) -> None:
        """Clears local in-process locks without deleting remote Vertex AI sessions."""
        self._locks.clear()


SessionManager = Union[BoundedInMemorySessionManager, VertexAiSessionManager]


def build_session_manager(
    app_name: str,
    *,
    backend: Optional[str] = None,
    project: Optional[str] = None,
    location: Optional[str] = None,
    agent_engine_id: Optional[str] = None,
    ttl_seconds: float = SESSION_TTL_SECONDS,
    max_sessions: int = MAX_IN_MEMORY_SESSIONS,
    max_history_messages: int = MAX_HISTORY_MESSAGES,
) -> SessionManager:
    """Constructs the configured ADK session manager backend.

    Args:
        app_name: ADK application name used to namespace sessions.
        backend: Session backend selector (``'in_memory'`` or ``'vertex'``). Defaults to
            :data:`app.config.SESSION_BACKEND`.
        project: Google Cloud project ID for the ``'vertex'`` backend. Defaults to
            :data:`app.config.GOOGLE_CLOUD_PROJECT`.
        location: Vertex AI region for the ``'vertex'`` backend. Defaults to
            :data:`app.config.VERTEX_SESSION_LOCATION`.
        agent_engine_id: Vertex AI Agent Engine ID for the ``'vertex'`` backend. Defaults
            to :data:`app.config.VERTEX_AGENT_ENGINE_ID`.
        ttl_seconds: Session TTL in seconds.
        max_sessions: Maximum concurrent sessions (used by ``'in_memory'`` backend only).
        max_history_messages: Maximum number of conversation history entries retained.

    Returns:
        A :class:`VertexAiSessionManager` when ``backend == 'vertex'``, or a
        :class:`BoundedInMemorySessionManager` when ``backend == 'in_memory'``.

    Raises:
        ValueError: If ``backend`` is unrecognized, or if ``backend == 'vertex'`` and
            required GCP configuration (``project`` or ``agent_engine_id``) is missing.
    """
    resolved_backend = (
        backend if backend is not None else SESSION_BACKEND
    ).strip().lower()

    if resolved_backend == "vertex":
        resolved_project = (
            project if project is not None else GOOGLE_CLOUD_PROJECT
        ).strip()
        resolved_location = (
            location if location is not None else VERTEX_SESSION_LOCATION
        ).strip()
        resolved_engine_id = (
            agent_engine_id if agent_engine_id is not None else VERTEX_AGENT_ENGINE_ID
        ).strip()

        if not resolved_project:
            raise ValueError(
                "SESSION_BACKEND='vertex' requires GOOGLE_CLOUD_PROJECT to be set."
            )
        if not resolved_engine_id:
            raise ValueError(
                "SESSION_BACKEND='vertex' requires VERTEX_AGENT_ENGINE_ID to be set."
            )

        logger.info(
            "Initializing VertexAiSessionManager (project=%s, location=%s, agent_engine_id=%s, ttl=%ds).",
            resolved_project,
            resolved_location,
            resolved_engine_id,
            int(ttl_seconds),
        )
        return VertexAiSessionManager(
            app_name=app_name,
            project=resolved_project,
            location=resolved_location,
            agent_engine_id=resolved_engine_id,
            ttl_seconds=ttl_seconds,
            max_history_messages=max_history_messages,
        )

    if resolved_backend == "in_memory":
        logger.info(
            "Initializing BoundedInMemorySessionManager (ttl=%ds, max_sessions=%d).",
            int(ttl_seconds),
            int(max_sessions),
        )
        return BoundedInMemorySessionManager(
            app_name=app_name,
            ttl_seconds=ttl_seconds,
            max_sessions=max_sessions,
            max_history_messages=max_history_messages,
        )

    raise ValueError(
        f"Unsupported session backend '{resolved_backend}'. "
        "Expected 'in_memory' or 'vertex'."
    )
