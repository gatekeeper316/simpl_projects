"""The box's own Wi-Fi link, for the Wi-Fi lamp and the app's signal readout.

Reads /proc and /sys only (the CM4 has no iw), so it is cheap enough to call every second.
"""
from __future__ import annotations

from pathlib import Path


def signal(proc: Path = Path("/proc/net"), net: Path = Path("/sys/class/net")) -> int | None:
    """Signal in dBm of the Wi-Fi link that carries the default route, else the strongest one; None if none is up."""
    try:
        lines = (proc / "wireless").read_text().splitlines()[2:]
    except OSError:
        return None
    levels = {}
    for line in lines:
        name, _, rest = line.partition(":")
        fields = rest.split()
        try:
            level = int(float(fields[2]))
        except (IndexError, ValueError):
            continue
        name = name.strip()
        if level < 0 and _up(net, name):  # 0 or more: not associated, or a driver without dBm
            levels[name] = level
    if not levels:
        return None
    for name in _default_routes(proc):
        if name in levels:
            return levels[name]
    return max(levels.values())


def _up(net: Path, name: str) -> bool:
    try:
        return (net / name / "operstate").read_text().strip() == "up"
    except OSError:
        return False


def _default_routes(proc: Path) -> list[str]:
    """Interfaces with a default route, best (lowest metric) first."""
    routes = []
    try:
        for line in (proc / "route").read_text().splitlines()[1:]:
            f = line.split()
            if len(f) >= 8 and f[1] == "00000000" and f[7] == "00000000":
                routes.append((int(f[6]), f[0]))
    except (OSError, ValueError):
        return []
    return [name for _, name in sorted(routes)]
