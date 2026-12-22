"""Simulated drilling/punching CNC used for the demo. It never touches real IO.

Cycle rules follow IOTDevice/cnc-iot-logic-reference.pdf:
  - a cycle starts at clamp; the piece counts once it is unclamped after an operation
  - cycle time includes the travel home
  - an interrupted cycle is not counted, but its finished operations are

To drive a real machine later, replace this class and keep command() and status().
"""
from __future__ import annotations

import time
from collections import deque

# (phase, seconds). OPERATIONS are the phases that count as real work on the piece.
PHASES = [("CLAMP", 1.5), ("PUNCH", 3.0), ("DRILL", 4.0), ("STAMP", 2.0), ("UNCLAMP", 1.0), ("HOME", 2.5)]
OPERATIONS = {"PUNCH", "DRILL", "STAMP"}
LOAD_SECONDS = 6.0  # simulated unload + load between two cycles in auto mode
MAX_TARGET = 9999

STOPPED, RUNNING, LOADING, PAUSED = "STOPPED", "RUNNING", "LOADING", "PAUSED"


class Machine:
    def __init__(self, target: int = 50):
        self.state = STOPPED
        self.target = target
        self.auto = True
        self.hold = False  # set when the phone drops: finish this cycle, start nothing new
        self.phase = 0
        self.phase_t = 0.0
        self.load_t = 0.0
        self.cycle_t = 0.0
        self.events: deque[tuple[str, str]] = deque(maxlen=20)
        self._zero()

    def _zero(self) -> None:
        self.pieces = self.ops = self.interrupted = self.cycles_timed = 0
        self.last_cycle = self.total_cycle = self.run_s = self.idle_s = 0.0

    def log(self, text: str) -> None:
        self.events.appendleft((time.strftime("%H:%M:%S"), text))

    # ── simulation ───────────────────────────────────────────────────────────
    def _begin_cycle(self) -> None:
        self.state, self.phase, self.phase_t, self.cycle_t = RUNNING, 0, 0.0, 0.0

    def tick(self, dt: float) -> None:
        if self.state == RUNNING:
            self.run_s += dt
            self.cycle_t += dt
            self.phase_t += dt
            while self.state == RUNNING and self.phase_t >= PHASES[self.phase][1]:
                self.phase_t -= PHASES[self.phase][1]
                self._phase_done(PHASES[self.phase][0])
        elif self.state != STOPPED:
            self.idle_s += dt
            if self.state == LOADING and self.auto and not self.hold:
                self.load_t += dt
                if self.load_t >= LOAD_SECONDS:
                    self._begin_cycle()

    def _phase_done(self, name: str) -> None:
        if name in OPERATIONS:
            self.ops += 1
        elif name == "UNCLAMP":
            self.pieces += 1
            self.log(f"Piece {self.pieces} finished")
        if self.phase + 1 < len(PHASES):
            self.phase += 1
            return
        self.last_cycle = self.cycle_t
        self.total_cycle += self.cycle_t
        self.cycles_timed += 1
        if self.pieces >= self.target:
            self.state = STOPPED
            self.log(f"Target of {self.target} reached")
        else:
            self.state, self.load_t = LOADING, 0.0

    # ── commands: each returns (accepted, message) ───────────────────────────
    def command(self, cmd: str, value=None) -> tuple[bool, str]:
        handler = getattr(self, f"_cmd_{cmd}", None) if isinstance(cmd, str) else None
        if handler is None:
            return False, "Unknown command"
        ok, msg = handler(value)
        self.log(msg if ok else f"Refused {cmd}: {msg}")
        return ok, msg

    def _cmd_start(self, _):
        if self.state != STOPPED:
            return False, "Machine is already started"
        if self.pieces >= self.target:
            return False, "Target reached. Reset the count or raise the target"
        self.hold = False
        self._begin_cycle()
        return True, "Machine started"

    def _cmd_stop(self, _):
        if self.state == STOPPED:
            return False, "Machine is already stopped"
        unfinished = self.state in (RUNNING, PAUSED) and PHASES[self.phase][0] != "HOME"
        if unfinished:
            self.interrupted += 1
        self.state = STOPPED
        return True, "Machine stopped, cycle not counted" if unfinished else "Machine stopped"

    def _cmd_pause(self, _):
        if self.state != RUNNING:
            return False, "No cycle is running"
        self.state = PAUSED
        return True, "Cycle paused"

    def _cmd_resume(self, _):
        if self.state != PAUSED:
            return False, "Machine is not paused"
        self.state = RUNNING
        return True, "Cycle resumed"

    def _cmd_next(self, _):
        if self.state == STOPPED:
            return False, "Press Start first"
        if self.state != LOADING:
            return False, "Wait for this cycle to finish"
        self.hold = False
        self._begin_cycle()
        return True, "Next cycle started"

    def _cmd_auto(self, value):
        if not isinstance(value, bool):
            return False, "Auto must be on or off"
        self.auto, self.load_t = value, 0.0
        return True, "Auto repeat on" if value else "Auto repeat off"

    def _cmd_target(self, value):
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_TARGET:
            return False, f"Target must be 1 to {MAX_TARGET}"
        if value <= self.pieces and self.state != STOPPED:
            return False, f"{self.pieces} pieces are already done"
        self.target = value
        return True, f"Target set to {value}"

    def _cmd_reset(self, _):
        if self.state in (RUNNING, PAUSED):
            return False, "Stop the machine before resetting"
        self._zero()
        return True, "Count reset"

    def link_lost(self) -> None:
        """Phone gone: let the current cycle finish, but never start another by itself."""
        self.hold = True

    # ── status (short keys so it fits in one Bluetooth notification) ─────────
    def status(self) -> dict:
        busy = self.state in (RUNNING, PAUSED)
        active = self.run_s + self.idle_s
        return {
            "st": self.state,
            "ph": PHASES[self.phase][0] if busy else "",
            "pr": round(100 * self.cycle_t / sum(s for _, s in PHASES)) if busy else 0,
            "pc": self.pieces, "tg": self.target, "op": self.ops, "ir": self.interrupted,
            "lc": round(self.last_cycle, 1),
            "ac": round(self.total_cycle / self.cycles_timed, 1) if self.cycles_timed else 0,
            "rt": int(self.run_s), "it": int(self.idle_s),
            "ut": round(100 * self.run_s / active) if active else 0,
            "au": self.auto, "hd": self.hold,
        }
