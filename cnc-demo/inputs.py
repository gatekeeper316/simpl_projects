"""Where machine signals come from: the IO board's DI1-DI10 inputs, or a simulator.

Both call on_edge(role, active, t) with t = time.monotonic(), and both offer roles(),
levels() and tick(t). config.json "source" picks one: "gpio" (default) or "sim".

The IO board's inputs go through optocouplers and read low while the 24 V signal is on,
so input_active_low defaults to true.
"""
from __future__ import annotations

import time
from collections import deque


class GpioInputs:
    sim = False

    def __init__(self, config: dict, on_edge, log=print):
        from gi.repository import GLib
        from gpiozero import DigitalInputDevice

        self.GLib, self.on_edge, self.devices = GLib, on_edge, {}
        active_high = not config.get("input_active_low", True)
        bounce = config.get("debounce_ms", 20) / 1000
        for role, pin in config.get("inputs", {}).items():
            if pin is None:
                continue
            device = DigitalInputDevice(pin, pull_up=None, active_state=active_high, bounce_time=bounce)
            device.when_activated = lambda r=role: self._post(r, True)
            device.when_deactivated = lambda r=role: self._post(r, False)
            self.devices[role] = device
        log("Inputs on GPIO", {r: d.pin.number for r, d in self.devices.items()}, "now", self.levels())

    def _post(self, role: str, active: bool) -> None:
        """gpiozero calls this from its own thread: hand the edge to the main loop."""
        self.GLib.idle_add(self._deliver, role, active, time.monotonic())

    def _deliver(self, role, active, t):
        self.on_edge(role, active, t)
        return False

    def roles(self) -> list[str]:
        return list(self.devices)

    def levels(self) -> dict[str, bool]:
        return {role: bool(d.is_active) for role, d in self.devices.items()}

    def tick(self, t: float) -> None:
        pass

    def close(self) -> None:
        for device in self.devices.values():
            device.close()
        self.devices = {}


# One simulated part: (seconds after the previous step, role, level). Home drops as the
# pincer moves off and comes back 2.5 s after unclamping.
CYCLE = [
    (0.0, "clamp", True), (0.5, "home", False),
    (1.0, "hole_a", True), (0.3, "hole_a", False), (0.8, "hole_b", True), (0.3, "hole_b", False),
    (1.5, "stamp", True), (0.4, "stamp", False), (1.5, "cut", True), (0.6, "cut", False),
    (0.8, "clamp", False), (2.5, "home", True),
]
LOAD_SECONDS = 6.0


class SimInputs:
    """A machine that runs parts in auto mode after Start, until stop() is called."""
    sim = True

    def __init__(self, config: dict, on_edge, log=print):
        self.on_edge = on_edge
        self.level = {"pump": True, "auto": True, "clamp": False, "home": True,
                      "hole_a": False, "hole_b": False, "stamp": False, "cut": False}
        self.queue: deque[tuple[float, str, bool]] = deque()
        self.running, self.next_t = False, None
        self.held, self.held_at = False, 0.0  # "hold": the machine stops mid-part, to test the pause popup
        log("Simulated machine: no IO is read or driven")

    def roles(self) -> list[str]:
        return list(self.level)

    def levels(self) -> dict[str, bool]:
        return dict(self.level)

    def start(self, t: float) -> None:
        self.running = True
        if not self.queue:
            self.next_t = t

    def stop(self) -> None:
        self.running = False  # the part in progress still finishes

    def toggle(self, role, t: float) -> tuple[bool, str]:
        """Flip the pump, auto or hold switch, to show the reason popups without a machine."""
        if role == "hold":
            return self._hold(t)
        if role not in ("pump", "auto"):
            return False, "Only pump, auto or hold can be switched"
        self.held = False
        self._set(role, not self.level[role], t)
        if not self.level[role]:  # the part in progress is abandoned, the pincer opens
            self.queue.clear()
            self.next_t = None
            for name, rest in (("clamp", False), ("home", True)):
                if self.level[name] != rest:
                    self._set(name, rest, t)
        elif self.running:
            self.next_t = t + LOAD_SECONDS
        return True, f"Simulated {role} {'on' if self.level[role] else 'off'}"

    def _hold(self, t: float) -> tuple[bool, str]:
        if not self.held:
            self.held, self.held_at = True, t
            return True, "Simulated machine held: nothing moves"
        shift = t - self.held_at
        self.held = False
        self.queue = deque((at + shift, role, active) for at, role, active in self.queue)
        if self.next_t is not None:
            self.next_t += shift
        return True, "Simulated machine released"

    def _set(self, role, active, t):
        self.level[role] = active
        self.on_edge(role, active, t)

    def tick(self, t: float) -> None:
        if self.held:
            return
        if self.running and not self.queue and self.next_t is not None and t >= self.next_t:
            at = t
            for delay, role, active in CYCLE:
                at += delay
                self.queue.append((at, role, active))
            self.next_t = None
        while self.queue and self.queue[0][0] <= t:
            at, role, active = self.queue.popleft()
            self._set(role, active, at)
            if not self.queue:
                self.next_t = at + LOAD_SECONDS if self.running else None

    def close(self) -> None:
        pass
