"""LEDs that show the app's buttons reaching the box.

Start, Stop, Pause and Auto stay lit while that state is on. Next cycle lights for a moment.
Reset count and Change target light all of them for a moment. Refused commands light nothing.

Pins are BCM numbers from config.json. They avoid the welding pendant's inputs, I2C, SPI and 1-Wire.
"""
from __future__ import annotations

import time

FLASH_SECONDS = 1.5


class Leds:
    def __init__(self, config: dict, log=print):
        self.leds, self.flash_until = {}, {}
        try:
            from gpiozero import LED
            for name, pin in config.get("leds", {}).items():
                self.leds[name] = LED(pin, active_high=config.get("led_active_high", True), initial_value=False)
            log("LEDs ready on GPIO", config.get("leds", {}))
        except Exception as error:  # the demo still works without LEDs
            self.close()
            log("LEDs off:", error)

    def pressed(self, cmd: str) -> None:
        """An accepted command that has no lasting state of its own."""
        names = [cmd] if cmd == "next" else list(self.leds) if cmd in ("reset", "target") else []
        for name in names:
            self.flash_until[name] = time.monotonic() + FLASH_SECONDS

    def wanted(self, state: str, auto: bool) -> dict[str, bool]:
        now = time.monotonic()
        steady = {"start": state in ("RUNNING", "LOADING"), "stop": state == "STOPPED", "pause": state == "PAUSED", "auto": auto}
        return {name: steady.get(name, False) or now < self.flash_until.get(name, 0) for name in self.leds}

    def update(self, state: str, auto: bool) -> None:
        for name, on in self.wanted(state, auto).items():
            if bool(self.leds[name].value) != on:
                self.leds[name].value = on

    def close(self) -> None:
        for led in self.leds.values():
            led.off()  # first, because the kernel keeps the last level after the pin is released
            led.close()
        self.leds = {}
