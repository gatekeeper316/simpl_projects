"""Indicator lamps on the box. Each one is optional: only the names in config.json "leds" are driven.

  cycle      blinks while a part is clamped and the machine is working on it
  bluetooth  lit while an operator's phone is connected through the app (logged in)
  wifi       lit while the box is on Wi-Fi
  start      lit while the machine works (running, or loading between parts)
  stop   lit while the machine is off or nobody is logged in
  pause  lit in manual mode or a stalled cycle
  auto   lit in auto mode
  next   flashes when a reason is saved

Reset count and Change target light all of them for a moment. Refused commands light nothing.
The CM4 box drives 24 V lamps through the IO board's relays: cycle = DO1 (GPIO 19), bluetooth = DO2 (GPIO 26),
wifi = DO3 (GPIO 13). The Pi 3B+ box drives 5 mm LEDs (start, stop, pause, auto, next). Pins are BCM numbers from config.json; "led_active_high" is false if a lamp lights on a low pin.
"""
from __future__ import annotations

import time

FLASH_SECONDS = 1.5
BLINK = "blink"
BLINK_S = 0.5  # on and off time of a blinking lamp


class Leds:
    def __init__(self, config: dict, log=print):
        self.leds, self.flash_until, self.shown = {}, {}, {}
        try:
            from gpiozero import LED
            for name, pin in config.get("leds", {}).items():
                if pin is None:  # listed but not wired yet
                    continue
                self.leds[name] = LED(pin, active_high=config.get("led_active_high", True), initial_value=False)
            log("LEDs ready on GPIO", {n: config["leds"][n] for n in self.leds}) if self.leds else log("No LEDs configured")
        except Exception as error:  # the box still works without lamps
            self.close()
            log("LEDs off:", error)

    def pressed(self, cmd: str) -> None:
        """An accepted command that has no lasting state of its own."""
        names = ["next"] if cmd == "reason" else list(self.leds) if cmd in ("reset", "target") else []
        for name in names:
            self.flash_until[name] = time.monotonic() + FLASH_SECONDS

    def wanted(self, state: str, auto: bool, bluetooth: bool = False, wifi: bool = False) -> dict[str, bool | str]:
        """True, False or BLINK for each lamp."""
        now = time.monotonic()
        steady = {"start": state in ("RUNNING", "IDLE", "LOADING", "HELD_UP"), "stop": state in ("OFF", "READY"),
                  "pause": state in ("PAUSED", "IDLE"), "auto": auto, "bluetooth": bluetooth, "wifi": wifi,
                  "cycle": BLINK if state == "RUNNING" else False}
        return {name: True if now < self.flash_until.get(name, 0) else steady.get(name, False) for name in self.leds}

    def update(self, state: str, auto: bool, bluetooth: bool = False, wifi: bool = False) -> None:
        for name, want in self.wanted(state, auto, bluetooth, wifi).items():
            if self.shown.get(name) == want:
                continue
            self.shown[name] = want
            if want == BLINK:
                self.leds[name].blink(on_time=BLINK_S, off_time=BLINK_S)  # gpiozero keeps time in the background
            else:
                self.leds[name].value = want  # also ends a blink

    def close(self) -> None:
        for led in self.leds.values():
            led.off()  # first, because the kernel keeps the last level after the pin is released
            led.close()
        self.leds = {}
