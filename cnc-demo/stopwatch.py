"""Time since Start was pressed in the app, frozen when Stop is pressed.

Kept on the box, not in the phone: it goes on while the phone is locked or away, and any phone that connects
sees the same time. It starts again from zero at the next Start, and when the box restarts.
"""
from __future__ import annotations


class Stopwatch:
    def __init__(self):
        self.t0, self.last = None, 0.0

    @property
    def running(self) -> bool:
        return self.t0 is not None

    def start(self, t: float) -> None:
        self.t0 = t

    def stop(self, t: float) -> None:
        if self.t0 is not None:
            self.last, self.t0 = t - self.t0, None

    def seconds(self, t: float) -> int:
        """Seconds of the current run, or of the last one once it is stopped."""
        return int(t - self.t0) if self.t0 is not None else int(self.last)
