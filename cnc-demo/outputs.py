"""The relays the box drives: Start (to the PLC's start input) and Stop (to the PLC's stop input).

Each is a short pulse, or with outputs.latch (demo) a held level: Start holds Start on and Stop off, Stop holds
Stop on and Start off. Emergency stop stays on the machine itself: the app's Stop is a normal stop
over Bluetooth, which can be late or lost, so it must never be the only way to stop the machine.
The GPIOs are config.json outputs.start and outputs.stop (null = not set up). On the CM4 box, DO4 = GPIO 6 and
DO5 = GPIO 5 (relay click test, 2026-12-23). outputs.do1, the old name for start, still works.
With outputs.quiet_if_unset (for demos), pressing Start or Stop with no relay set up is accepted without a message.
"""
from __future__ import annotations

# role -> (config.json key under "outputs", name in the log)
RELAYS = {"start": ("start", "Start relay"), "stop": ("stop", "Stop relay")}


class Outputs:
    def __init__(self, config: dict, log=print):
        out = config.get("outputs", {})
        self.pulse_s = out.get("pulse_ms", 500) / 1000
        self.relays = {}
        self.quiet_if_unset = bool(out.get("quiet_if_unset", False))
        self.latch = bool(out.get("latch", False))
        for role, (key, label) in RELAYS.items():
            pin = out.get(key, out.get("do1") if role == "start" else None)
            if pin is None:
                log(f"{label} not set up (outputs.{key} in config.json)")
                continue
            try:
                from gpiozero import DigitalOutputDevice
                self.relays[role] = DigitalOutputDevice(pin, active_high=out.get("active_high", True), initial_value=False)
                log(f"{label} on GPIO {pin}, " + ("latched" if self.latch else f"pulse {self.pulse_s:.1f} s"))
            except Exception as error:
                log(f"{label} off:", error)

    def ready(self, role: str) -> bool:
        return role in self.relays

    def pulse(self, role: str) -> None:
        self.relays[role].blink(on_time=self.pulse_s, off_time=0.05, n=1, background=True)

    def press(self, role: str) -> None:
        """Start or Stop pressed in the app: a pulse, or with latch this relay held on and the other let go."""
        if not self.latch:
            self.pulse(role)
            return
        other = self.relays.get("stop" if role == "start" else "start")
        if other:
            other.off()
        self.relays[role].on()

    def is_on(self, role: str) -> bool:
        return role in self.relays and bool(self.relays[role].value)

    def close(self) -> None:
        for relay in self.relays.values():
            relay.off()  # first, because the kernel keeps the last level after the pin is released
            relay.close()
        self.relays = {}
