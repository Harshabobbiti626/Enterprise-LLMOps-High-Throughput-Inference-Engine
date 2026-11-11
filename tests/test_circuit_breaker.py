from __future__ import annotations

from services.gateway.circuit_breaker import CircuitBreaker, CircuitState


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_circuit_breaker_transitions_closed_open_half_open_closed() -> None:
    clock = FakeClock()
    cb = CircuitBreaker(
        "kserve-llama3-primary",
        failure_threshold=2,
        recovery_timeout_seconds=10.0,
        half_open_max_calls=2,
        clock=clock,
    )

    assert cb.state == CircuitState.CLOSED
    assert cb.allow_request()

    cb.record_failure()
    assert cb.state == CircuitState.CLOSED
    cb.record_failure()
    assert cb.state == CircuitState.OPEN
    assert not cb.allow_request()

    clock.advance(10.5)
    assert cb.state == CircuitState.HALF_OPEN
    assert cb.allow_request()
    assert cb.allow_request()
    assert not cb.allow_request()  # max half-open probes in flight

    cb.record_success()
    assert cb.state == CircuitState.HALF_OPEN
    cb.record_success()
    assert cb.state == CircuitState.CLOSED


def test_circuit_breaker_reopens_on_half_open_failure() -> None:
    clock = FakeClock()
    cb = CircuitBreaker(
        "kserve-llama3-primary",
        failure_threshold=1,
        recovery_timeout_seconds=5.0,
        half_open_max_calls=1,
        clock=clock,
    )
    cb.record_failure()
    assert cb.state == CircuitState.OPEN

    clock.advance(6.0)
    assert cb.allow_request()
    assert cb.state == CircuitState.HALF_OPEN
    cb.record_failure()
    assert cb.state == CircuitState.OPEN
