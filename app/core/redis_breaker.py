"""Per-process Redis circuit breaker with atomic check-and-set transitions."""

import logging
import time
from collections.abc import Callable

from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app.core.metrics import record_redis_breaker_transition

logger = logging.getLogger(__name__)


def is_redis_connectivity_error(exc: BaseException) -> bool:
    """Return True only for transport/timeout errors, never application ResponseErrors."""
    return isinstance(exc, (RedisConnectionError, RedisTimeoutError, OSError, TimeoutError))


class RedisCircuitBreaker:
    """Synchronous CLOSED/OPEN/HALF_OPEN breaker (zero awaits inside state transitions)."""

    def __init__(
        self,
        failure_threshold: int = 5,
        open_seconds: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._failure_threshold = max(1, failure_threshold)
        self._open_seconds = max(0.05, open_seconds)
        self._clock = clock
        self._state = "closed"
        self._consecutive_failures = 0
        self._open_until = 0.0
        self._half_open_probe_in_flight = False

    @property
    def state(self) -> str:
        """Return current breaker state ('closed', 'open', or 'half_open')."""
        return self._state

    @property
    def consecutive_failures(self) -> int:
        """Return current consecutive connectivity failure count."""
        return self._consecutive_failures

    def _transition(self, new_state: str) -> None:
        if self._state == new_state:
            return
        old_state = self._state
        self._state = new_state
        level = logging.INFO if new_state == "closed" else logging.WARNING
        logger.log(
            level,
            "Redis circuit breaker transition: %s -> %s (failures=%d)",
            old_state,
            new_state,
            self._consecutive_failures,
        )
        record_redis_breaker_transition(new_state)

    def allow_request(self) -> bool:
        """Check whether a Redis call may proceed; check-and-set with no await."""
        if self._state == "closed":
            return True
        if self._state == "open":
            if self._clock() >= self._open_until:
                self._half_open_probe_in_flight = True
                self._transition("half_open")
                return True
            return False
        # HALF_OPEN: allow only the single in-flight probe request.
        return False

    def record_success(self) -> None:
        """Reset failure count and close the breaker if recovering from HALF_OPEN."""
        self._consecutive_failures = 0
        self._open_until = 0.0
        self._half_open_probe_in_flight = False
        if self._state != "closed":
            self._transition("closed")

    def record_failure(self, exc: BaseException) -> None:
        """Count connectivity/timeout failures and open the breaker at threshold."""
        if not is_redis_connectivity_error(exc):
            # A Redis ResponseError proves Redis is reachable over the network.
            if self._state == "half_open":
                self.record_success()
            return

        self._consecutive_failures += 1
        if self._state == "half_open":
            self._half_open_probe_in_flight = False
            self._open_until = self._clock() + self._open_seconds
            self._transition("open")
            return

        if self._state == "closed" and self._consecutive_failures >= self._failure_threshold:
            self._open_until = self._clock() + self._open_seconds
            self._transition("open")

    def release_cancelled_probe(self) -> None:
        """Re-open without stranding HALF_OPEN if the probe coroutine is cancelled."""
        if self._state == "half_open" and self._half_open_probe_in_flight:
            self._half_open_probe_in_flight = False
            self._open_until = self._clock()
            self._transition("open")
