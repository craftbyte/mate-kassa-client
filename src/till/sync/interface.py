"""What the rest of the till knows about the sync worker."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class SyncStatus:
    """A snapshot for the status bar and Diagnostics. Never holds the device token."""

    online: bool  # the last full cycle succeeded less than 60 seconds ago
    setup_complete: bool  # False: the UI shows "Setting up" (spec 3.3)
    last_sync_at: str | None  # end of the last successful cycle, as a contract timestamp
    last_error: str | None
    clock_diff_seconds: float | None  # till clock minus server clock; None when unknown


# Called with no arguments after anything in `status()` changed, and after a
# pull or a snapshot changed local data. Safe to call from any thread.
OnChange = Callable[[], None]


class SyncWorker(Protocol):
    async def start(self, on_change: OnChange) -> None:
        """Start the background loop. Called once, inside the running event loop."""

    async def stop(self) -> None:
        """Stop the loop and wait until it has ended."""

    def request_cycle(self) -> None:
        """Ask for a cycle soon: after a local event, and from POST /api/sync.

        Returns at once and never raises. Safe to call from any thread.
        """

    def status(self) -> SyncStatus:
        """The current status. Cheap, and safe to call from any thread."""
