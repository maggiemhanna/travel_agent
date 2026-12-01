# Copyright (c) 2024 Maggie Mhanna
# All rights reserved.

"""Lightweight asynchronous circuit breaker for upstream LLM resilience.

Protects FastAPI endpoints from cascading failures and slow timeouts when an
upstream model backend experiences an outage or sustained error burst. The
breaker tracks consecutive failures and transitions through three states:

- ``CLOSED``: Normal operation; calls pass through to the upstream coroutine.
- ``OPEN``: Fail-fast mode; calls immediately raise ``CircuitBreakerOpenError``
  without invoking the upstream coroutine until ``recovery_timeout_seconds``
  have elapsed.
- ``HALF_OPEN``: Recovery probe mode; allows a call through to test upstream
  health. A success resets the breaker to ``CLOSED``; a failure immediately
  re-opens it to ``OPEN``.
"""

from __future__ import annotations

from enum import Enum
import time
from typing import Any, Awaitable, Callable, Optional, TypeVar

T = TypeVar("T")


class CircuitState(str, Enum):
    """Lifecycle states for :class:`CircuitBreaker`."""

    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


class CircuitBreakerOpenError(RuntimeError):
    """Raised when a call is rejected because the circuit breaker is open.

    Attributes:
        breaker_name: Identifier of the circuit breaker that rejected the call.
        retry_after_seconds: Estimated seconds remaining before the circuit
            transitions to ``HALF_OPEN`` and permits a recovery probe.
    """

    def __init__(
        self,
        breaker_name: str,
        retry_after_seconds: float,
        message: Optional[str] = None,
    ) -> None:
        """Initialize the error with breaker identity and retry-after duration.

        Args:
            breaker_name: Name of the open circuit breaker.
            retry_after_seconds: Non-negative seconds until recovery probe.
            message: Optional custom error message.
        """
        self.breaker_name = breaker_name
        self.retry_after_seconds = max(0.0, float(retry_after_seconds))
        default_msg = (
            f"Circuit breaker '{breaker_name}' is OPEN; "
            f"retry after {self.retry_after_seconds:.2f}s."
        )
        super().__init__(message or default_msg)


class CircuitBreaker:
    """Asynchronous circuit breaker with CLOSED, OPEN, and HALF_OPEN states.

    Args:
        name: Human-readable identifier for logging and error messages.
        failure_threshold: Consecutive failures required to trip the circuit
            from ``CLOSED`` to ``OPEN`` (must be >= 1).
        recovery_timeout_seconds: Duration in seconds to stay ``OPEN`` before
            transitioning to ``HALF_OPEN`` (must be > 0).
        clock: Monotonic clock callable returning seconds as a float.
            Defaults to :func:`time.monotonic`.

    Raises:
        ValueError: If ``name`` is empty, ``failure_threshold < 1``, or
            ``recovery_timeout_seconds <= 0``.
    """

    def __init__(
        self,
        name: str,
        failure_threshold: int = 3,
        recovery_timeout_seconds: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not name or not name.strip():
            raise ValueError("CircuitBreaker name must be a non-empty string.")
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be >= 1.")
        if recovery_timeout_seconds <= 0:
            raise ValueError("recovery_timeout_seconds must be > 0.")

        self.name = name
        self.failure_threshold = failure_threshold
        self.recovery_timeout_seconds = float(recovery_timeout_seconds)
        self._clock = clock

        self._state: CircuitState = CircuitState.CLOSED
        self._failure_count: int = 0
        self._opened_at: Optional[float] = None

    @property
    def state(self) -> CircuitState:
        """Return the current circuit state, advancing OPEN to HALF_OPEN on timeout.

        Returns:
            Current :class:`CircuitState` (``CLOSED``, ``OPEN``, or ``HALF_OPEN``).
        """
        if self._state == CircuitState.OPEN and self._opened_at is not None:
            elapsed = self._clock() - self._opened_at
            if elapsed >= self.recovery_timeout_seconds:
                return CircuitState.HALF_OPEN
        return self._state

    @property
    def failure_count(self) -> int:
        """Return the current count of consecutive recorded failures."""
        return self._failure_count

    @property
    def retry_after_seconds(self) -> float:
        """Return seconds remaining until an OPEN circuit allows a probe.

        Returns:
            Remaining seconds (>= 0.0), or ``0.0`` when not in ``OPEN`` state.
        """
        if self._state != CircuitState.OPEN or self._opened_at is None:
            return 0.0
        elapsed = self._clock() - self._opened_at
        return max(0.0, self.recovery_timeout_seconds - elapsed)

    def record_success(self) -> None:
        """Record a successful upstream call and close the circuit."""
        self._state = CircuitState.CLOSED
        self._failure_count = 0
        self._opened_at = None

    def record_failure(self) -> None:
        """Record a failed upstream call and open the circuit if threshold is reached."""
        current_state = self.state
        if current_state == CircuitState.HALF_OPEN:
            self._state = CircuitState.OPEN
            self._failure_count = max(self._failure_count + 1, self.failure_threshold)
            self._opened_at = self._clock()
            return

        self._failure_count += 1
        if self._failure_count >= self.failure_threshold:
            self._state = CircuitState.OPEN
            self._opened_at = self._clock()

    def reset(self) -> None:
        """Reset the circuit breaker to its initial CLOSED state."""
        self._state = CircuitState.CLOSED
        self._failure_count = 0
        self._opened_at = None

    async def call(
        self,
        coro_fn: Callable[..., Awaitable[T]],
        *args: Any,
        **kwargs: Any,
    ) -> T:
        """Execute an async callable guarded by the circuit breaker.

        Args:
            coro_fn: Asynchronous callable to invoke.
            *args: Positional arguments forwarded to ``coro_fn``.
            **kwargs: Keyword arguments forwarded to ``coro_fn``.

        Returns:
            The awaited return value of ``coro_fn(*args, **kwargs)``.

        Raises:
            CircuitBreakerOpenError: If the circuit is currently ``OPEN``.
            Exception: Any exception raised by ``coro_fn`` is recorded as a
                failure and re-raised unchanged.
        """
        current_state = self.state
        if current_state == CircuitState.OPEN:
            raise CircuitBreakerOpenError(
                breaker_name=self.name,
                retry_after_seconds=self.retry_after_seconds,
            )

        if current_state == CircuitState.HALF_OPEN:
            self._state = CircuitState.HALF_OPEN

        try:
            result = await coro_fn(*args, **kwargs)
        except Exception:
            self.record_failure()
            raise

        self.record_success()
        return result
