"""Counting repeated problems and reporting them at most once per interval."""

import time
from collections.abc import Callable


class ThrottledCounter:
    """Counts occurrences; :meth:`add` says when the count is due to be reported.

    The first occurrence is due at once; later ones at most once per ``interval`` seconds.
    """

    def __init__(self, interval: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._interval = interval
        self._clock = clock
        self._count = 0
        self._last_report: float | None = None

    def add(self, count: int = 1) -> int:
        """Count ``count`` occurrences; return the total to report now, or 0 if not due."""
        self._count += count
        now = self._clock()
        if self._last_report is not None and now - self._last_report < self._interval:
            return 0
        return self._take(now)

    def take(self) -> int:
        """Return and reset the count not reported yet (for a final report)."""
        return self._take(self._clock())

    def _take(self, now: float) -> int:
        count, self._count = self._count, 0
        if count:
            self._last_report = now
        return count
