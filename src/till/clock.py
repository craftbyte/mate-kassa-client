"""The till's clock, injectable so tests can move time."""

from collections.abc import Callable

# Unix seconds, like `time.time`. Wall time rather than monotonic time, because
# PIN locks must survive a restart.
Clock = Callable[[], float]
