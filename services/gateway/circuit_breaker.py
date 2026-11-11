"""Circuit Breaker state machine protecting against failing or interrupted GPU pods."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum


class CircuitState(StrEnum):
    """Lifecycle states of an upstream inference target circuit breaker."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass
class CircuitBreakerStats:
    """Observable snapshot of breaker state."""

    state: CircuitState
    consecutive_failures: int
    half_open_successes: int
    opened_at: float | None


class CircuitBreaker:
    """Thread-safe/async-compatible circuit breaker per upstream vLLM target."""

    def __init__(
        self,
        name: str,
        *,
        failure_threshold: int = 3,
        recovery_timeout_seconds: float = 20.0,
        half_open_max_calls: int = 2,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.name = name
        self._failure_threshold = max(1, failure_threshold)
        self._recovery_timeout = max(0.5, recovery_timeout_seconds)
        self._half_open_max_calls = max(1, half_open_max_calls)
        self._clock = clock

        self._state = CircuitState.CLOSED
        self._consecutive_failures = 0
        self._half_open_successes = 0
        self._half_open_in_flight = 0
        self._opened_at: float | None = None

    @property
    def state(self) -> CircuitState:
        """Current state after checking open-cooldown expiration."""
        if self._state == CircuitState.OPEN and self._opened_at is not None:
            if (self._clock() - self._opened_at) >= self._recovery_timeout:
                self._state = CircuitState.HALF_OPEN
                self._half_open_successes = 0
                self._half_open_in_flight = 0
        return self._state

    def allow_request(self) -> bool:
        """Return True if a call may attempt this target."""
        current = self.state
        if current == CircuitState.CLOSED:
            return True
        if current == CircuitState.OPEN:
            return False
        if self._half_open_in_flight < self._half_open_max_calls:
            self._half_open_in_flight += 1
            return True
        return False

    def record_success(self) -> None:
        """Reset failure counters or graduate from HALF_OPEN back to CLOSED."""
        current = self.state
        if current == CircuitState.HALF_OPEN:
            self._half_open_in_flight = max(0, self._half_open_in_flight - 1)
            self._half_open_successes += 1
            if self._half_open_successes >= self._half_open_max_calls:
                self._state = CircuitState.CLOSED
                self._consecutive_failures = 0
                self._opened_at = None
        else:
            self._state = CircuitState.CLOSED
            self._consecutive_failures = 0
            self._opened_at = None

    def record_failure(self) -> None:
        """Trip breaker OPEN once failure threshold is hit or a HALF_OPEN probe fails."""
        current = self.state
        if current == CircuitState.HALF_OPEN:
            self._half_open_in_flight = max(0, self._half_open_in_flight - 1)
            self._trip_open()
            return

        self._consecutive_failures += 1
        if self._consecutive_failures >= self._failure_threshold:
            self._trip_open()

    def _trip_open(self) -> None:
        self._state = CircuitState.OPEN
        self._opened_at = self._clock()
        self._half_open_successes = 0
        self._half_open_in_flight = 0

    def stats(self) -> CircuitBreakerStats:
        return CircuitBreakerStats(
            state=self.state,
            consecutive_failures=self._consecutive_failures,
            half_open_successes=self._half_open_successes,
            opened_at=self._opened_at,
        )


class CircuitBreakerRegistry:
    """Manages isolated circuit breakers per upstream target."""

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        recovery_timeout_seconds: float = 20.0,
        half_open_max_calls: int = 2,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._failure_threshold = failure_threshold
        self._recovery_timeout_seconds = recovery_timeout_seconds
        self._half_open_max_calls = half_open_max_calls
        self._clock = clock
        self._breakers: dict[str, CircuitBreaker] = {}

    def get(self, target_name: str) -> CircuitBreaker:
        breaker = self._breakers.get(target_name)
        if breaker is None:
            breaker = CircuitBreaker(
                target_name,
                failure_threshold=self._failure_threshold,
                recovery_timeout_seconds=self._recovery_timeout_seconds,
                half_open_max_calls=self._half_open_max_calls,
                clock=self._clock,
            )
            self._breakers[target_name] = breaker
        return breaker

    def snapshot(self) -> dict[str, str]:
        return {name: cb.state.value for name, cb in self._breakers.items()}
