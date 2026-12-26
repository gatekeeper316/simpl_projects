"""The Pi's chip temperature, shown in the app. Reads /sys only, so it is cheap enough to call every second."""
from __future__ import annotations

from pathlib import Path

ZONE = Path("/sys/class/thermal/thermal_zone0/temp")  # "cpu-thermal" on the Pi, in thousandths of a degree C


def cpu(path: Path = ZONE) -> float | None:
    """Degrees C to one decimal, or None when the board gives no reading."""
    try:
        return round(int(path.read_text().strip()) / 1000, 1)
    except (OSError, ValueError):
        return None
