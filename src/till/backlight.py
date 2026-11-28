"""The panel backlight (spec 7.1: OS blanking is off, the app dims the backlight itself).

The config key `backlight` names a directory under `/sys/class/backlight`. With no
directory configured, as in simulator mode, the UI's dark layer is the only dimming.
"""

import logging
from pathlib import Path

DIMMED_PERCENT = 10  # of max_brightness; low, but the screen stays readable

log = logging.getLogger(__name__)


def set_dimmed(directory: str, dimmed: bool) -> None:
    """Dim the backlight or set it to full. A failure is logged, never raised: it is only light."""
    if not directory:
        return
    try:
        full = int((Path(directory) / "max_brightness").read_text())
        level = max(1, full * DIMMED_PERCENT // 100) if dimmed else full
        (Path(directory) / "brightness").write_text(str(level))
    except (OSError, ValueError) as exc:
        log.warning("cannot set the backlight in %s: %s", directory, exc)
