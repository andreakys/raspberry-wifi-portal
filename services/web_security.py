"""Login throttling and small request checks used by the portal."""

from __future__ import annotations

import time
from collections.abc import Callable
from hmac import compare_digest
from threading import Lock


class LoginThrottle:
    """Slow down password guessing, separately for every client address."""

    def __init__(
        self,
        max_failures: int = 5,
        lock_seconds: int = 60,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_failures = max_failures
        self.lock_seconds = lock_seconds
        self._clock = clock
        self._lock = Lock()
        # client -> (failures, time of the last failure)
        self._failures: dict[str, tuple[int, float]] = {}

    def seconds_locked(self, client: str) -> int:
        with self._lock:
            failures, last_failure = self._failures.get(client, (0, 0.0))
            if failures < self.max_failures:
                return 0
            remaining = last_failure + self.lock_seconds - self._clock()
            return max(0, int(remaining + 0.999))

    def record_failure(self, client: str) -> None:
        with self._lock:
            now = self._clock()
            # Forget old failures, so the table cannot grow without limit.
            self._failures = {
                key: value
                for key, value in self._failures.items()
                if now - value[1] < self.lock_seconds * 10
            }
            failures = self._failures.get(client, (0, 0.0))[0]
            if failures >= self.max_failures:
                failures = 0
            self._failures[client] = (failures + 1, now)

    def record_success(self, client: str) -> None:
        with self._lock:
            self._failures.pop(client, None)


def secrets_match(submitted: str, expected: str) -> bool:
    """Constant-time comparison that also accepts accented characters."""
    return bool(expected) and compare_digest(
        submitted.encode("utf-8", "surrogatepass"), expected.encode("utf-8", "surrogatepass")
    )


def safe_local_path(target: str, default: str = "/") -> str:
    """Accept only paths of this site as a redirect target."""
    if (
        not target.startswith("/")
        or target.startswith("//")
        or "\\" in target
        or any(ord(character) < 32 for character in target)
    ):
        return default
    return target
