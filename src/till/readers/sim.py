"""The simulator backend: no device at all (spec 7.2)."""

from till.readers import OnScan, OnState, ReaderState, Source


class SimReader:
    """Stands for a reader that is always plugged in.

    Its strings do not pass through here: `POST /api/sim/scan` hands them
    straight to the scan pipeline, with the source the debug panel chose.
    """

    state: ReaderState = "ok"

    def __init__(self, source: Source) -> None:
        self.source: Source = source

    async def start(self, on_scan: OnScan, on_state: OnState) -> None:
        pass

    async def stop(self) -> None:
        pass
