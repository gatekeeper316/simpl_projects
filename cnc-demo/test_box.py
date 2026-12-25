"""Tests for the box's lamps, relays and Wi-Fi readout (shown in the app).

Run: python3 -m unittest -v   (in this folder; needs no Pi, no GPIO, no Bluetooth)
"""
import tempfile
import unittest
from pathlib import Path

import wifi
from leds import BLINK, Leds
from outputs import Outputs

try:
    from ble_server import Server  # needs dbus and gi, as on the box
except ImportError:
    Server = None


class FakeLamp:
    def __init__(self):
        self.value, self.blinking = False, False

    def blink(self, on_time, off_time):
        self.blinking = True

    def __setattr__(self, name, value):
        if name == "value":
            super().__setattr__("blinking", False)
        super().__setattr__(name, value)


def lamps(*names):
    box = Leds({}, log=lambda *a: None)
    box.leds = {name: FakeLamp() for name in names}
    return box


class LampTest(unittest.TestCase):
    def test_cm4_lamps_follow_the_cycle_bluetooth_and_wifi(self):
        box = lamps("cycle", "bluetooth", "wifi")
        self.assertEqual(box.wanted("OFF", True), {"cycle": False, "bluetooth": False, "wifi": False})
        self.assertEqual(box.wanted("LOADING", True, bluetooth=True, wifi=True), {"cycle": False, "bluetooth": True, "wifi": True})
        self.assertEqual(box.wanted("RUNNING", True, wifi=True), {"cycle": BLINK, "bluetooth": False, "wifi": True})
        self.assertEqual(box.wanted("IDLE", True, bluetooth=True), {"cycle": False, "bluetooth": True, "wifi": False})

    def test_cycle_lamp_stops_blinking_when_the_part_stalls_or_ends(self):
        box = lamps("cycle")
        box.update("RUNNING", True)
        self.assertTrue(box.leds["cycle"].blinking)
        box.update("RUNNING", True)  # no restart of the blink on every tick
        box.update("IDLE", True)     # paused in a cycle: steady off
        self.assertFalse(box.leds["cycle"].blinking)
        self.assertFalse(box.leds["cycle"].value)

    def test_unwired_lamps_are_skipped(self):
        box = Leds({"leds": {"cycle": None, "bluetooth": None}}, log=lambda *a: None)
        self.assertEqual(box.leds, {})
        box.update("RUNNING", True, bluetooth=True, wifi=True)  # nothing to drive, no error

    def test_reset_flashes_every_lamp(self):
        box = lamps("cycle", "wifi")
        box.pressed("reset")
        self.assertEqual(box.wanted("OFF", True), {"cycle": True, "wifi": True})


class RelayTest(unittest.TestCase):
    def test_relays_not_set_up_are_not_ready(self):
        said = []
        out = Outputs({"outputs": {"start": None, "stop": None}}, log=lambda *a: said.append(" ".join(map(str, a))))
        self.assertFalse(out.ready("start"))
        self.assertFalse(out.ready("stop"))
        self.assertEqual(said, ["Start relay not set up (outputs.start in config.json)",
                                "Stop relay not set up (outputs.stop in config.json)"])

    def test_latched_start_and_stop_hold_one_relay_each(self):
        out = relays(latch=True)
        out.press("start")
        self.assertEqual((out.is_on("start"), out.is_on("stop")), (True, False))
        out.press("stop")
        self.assertEqual((out.is_on("start"), out.is_on("stop")), (False, True))
        out.press("start")
        self.assertEqual((out.is_on("start"), out.is_on("stop")), (True, False))
        self.assertEqual(out.relays["start"].pulses, 0)

    def test_without_latch_a_press_is_a_pulse(self):
        out = relays(latch=False)
        out.press("start")
        out.press("stop")
        self.assertEqual((out.relays["start"].pulses, out.relays["stop"].pulses), (1, 1))
        self.assertFalse(out.is_on("start"))

    def test_old_config_without_a_stop_entry_still_loads(self):
        self.assertFalse(Outputs({"outputs": {"do1": None}}, log=lambda *a: None).ready("stop"))


class FakeTracker:
    operator = "admin"

    def __init__(self):
        self.said = []

    pump_quiet = False

    def can_start(self, need_pump=True):
        self.need_pump = need_pump
        return True, ""

    def log(self, text):
        self.said.append(text)


class FakeServer:
    def __init__(self, outputs):
        self.outputs, self.tracker, self.started_at = outputs, FakeTracker(), -10.0
        self.inputs = type("Inputs", (), {"sim": False})()
        self.latched = outputs.latch and outputs.ready("start")


class FakeRelay:
    def __init__(self):
        self.value, self.pulses = False, 0

    def on(self):
        self.value = True

    def off(self):
        self.value = False

    def blink(self, **kw):
        self.pulses += 1


def relays(latch):
    out = Outputs({"outputs": {"latch": latch}}, log=lambda *a: None)
    out.relays = {"start": FakeRelay(), "stop": FakeRelay()}
    return out


@unittest.skipIf(Server is None, "needs dbus and gi (runs on the box)")
class ButtonTest(unittest.TestCase):
    def test_unset_relays_answer_not_set_up(self):
        box = FakeServer(Outputs({"outputs": {}}, log=lambda *a: None))
        self.assertEqual(Server.stop(box), (False, "Stop relay is not set up on this box. Use the machine's stop button"))
        self.assertEqual(Server.start(box, 0.0), (False, "Start relay is not set up on this box"))

    def test_quiet_if_unset_accepts_both_buttons_with_no_message(self):
        box = FakeServer(Outputs({"outputs": {"quiet_if_unset": True}}, log=lambda *a: None))
        self.assertEqual(Server.stop(box), (True, ""))
        self.assertEqual(Server.start(box, 0.0), (True, ""))
        self.assertEqual(box.tracker.said, ["admin pressed Stop (no stop relay set up)",
                                            "admin pressed Start (no start relay set up)"])

    def test_latched_start_skips_the_pump_check_and_stop_silences_the_pump_reason(self):
        box = FakeServer(relays(latch=True))
        self.assertEqual(Server.start(box, 0.0), (True, "Machine started"))
        self.assertFalse(box.tracker.need_pump)
        self.assertEqual(Server.start(box, 10.0), (False, "The machine is already started"))
        self.assertEqual(Server.stop(box), (True, "Machine stopped"))
        self.assertTrue(box.tracker.pump_quiet)
        self.assertEqual((box.outputs.is_on("start"), box.outputs.is_on("stop")), (False, True))
        self.assertEqual(Server.start(box, 20.0), (True, "Machine started"))
        self.assertEqual((box.outputs.is_on("start"), box.outputs.is_on("stop")), (True, False))


WIRELESS = """Inter-| sta-|   Quality        |   Discarded packets               | Missed | WE
 face | tus | link level noise |  nwid  crypt   frag  retry   misc | beacon | 22
 wlan0: 0000   61.  -49.  -256        0      0      0      0      0        0
 wlan1: 0000   62.  -58.  -256        0      0      0      0     37        0
"""
ROUTE = """Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT
wlan0\t00000000\t6401A8C0\t0003\t0\t0\t600\t00000000\t0\t0\t0
wlan1\t00000000\t6401A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0
wlan1\t0000A8C0\t00000000\t0001\t0\t0\t100\t00FFFFFF\t0\t0\t0
"""


class WifiTest(unittest.TestCase):
    def rig(self, wireless=WIRELESS, route=ROUTE, up=("wlan0", "wlan1")):
        root = Path(tempfile.mkdtemp())
        (root / "proc").mkdir()
        if wireless is not None:
            (root / "proc" / "wireless").write_text(wireless)
        (root / "proc" / "route").write_text(route)
        for name in ("wlan0", "wlan1"):
            (root / "net" / name).mkdir(parents=True)
            (root / "net" / name / "operstate").write_text("up\n" if name in up else "down\n")
        return wifi.signal(root / "proc", root / "net")

    def test_reports_the_link_that_carries_the_default_route(self):
        self.assertEqual(self.rig(), -58)  # wlan1 has metric 100, even though wlan0 is stronger

    def test_falls_back_to_the_strongest_link_without_a_route(self):
        self.assertEqual(self.rig(route="Iface\tDestination\n"), -49)

    def test_a_link_that_is_down_does_not_count(self):
        self.assertEqual(self.rig(up=("wlan0",)), -49)

    def test_no_wifi_is_none(self):
        self.assertIsNone(self.rig(up=()))
        self.assertIsNone(self.rig(wireless=None))
        self.assertIsNone(self.rig(wireless=WIRELESS.replace("-49.", "0.").replace("-58.", "0.")))


if __name__ == "__main__":
    unittest.main()
