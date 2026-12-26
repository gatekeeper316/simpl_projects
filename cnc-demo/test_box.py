"""Tests for the box's lamps, relays and Wi-Fi readout (shown in the app).

Run: python3 -m unittest -v   (in this folder; needs no Pi, no GPIO, no Bluetooth)
"""
import json
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

import netconfig
import temperature
import wifi
from leds import BLINK, Leds
from outputs import Outputs
from stopwatch import Stopwatch
from test_tracker import Rig

try:
    from ble_server import Server, encoded, fit  # needs dbus and gi, as on the box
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
        self.stopwatch = Stopwatch()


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

    def test_start_runs_the_stopwatch_and_stop_freezes_it(self):
        box = FakeServer(relays(latch=True))
        self.assertFalse(box.stopwatch.running)
        Server.start(box, 0.0)
        self.assertTrue(box.stopwatch.running)
        Server.stop(box)
        self.assertFalse(box.stopwatch.running)
        quiet = FakeServer(Outputs({"outputs": {"quiet_if_unset": True}}, log=lambda *a: None))
        Server.start(quiet, 0.0)
        self.assertTrue(quiet.stopwatch.running)  # a Start with no relay set up still times the run


class StopwatchTest(unittest.TestCase):
    def test_counts_from_start_and_keeps_the_last_run_after_stop(self):
        watch = Stopwatch()
        self.assertEqual((watch.running, watch.seconds(100.0)), (False, 0))
        watch.start(100.0)
        self.assertEqual((watch.running, watch.seconds(175.9)), (True, 75))
        watch.stop(190.0)
        self.assertEqual((watch.running, watch.seconds(5000.0)), (False, 90))  # frozen at the last run
        watch.stop(300.0)                                                      # a second Stop changes nothing
        self.assertEqual(watch.seconds(5000.0), 90)
        watch.start(400.0)                                                     # the next Start begins at zero
        self.assertEqual(watch.seconds(402.0), 2)

    def test_start_while_running_begins_again(self):
        watch = Stopwatch()
        watch.start(10.0)
        watch.start(50.0)
        self.assertEqual(watch.seconds(53.0), 3)


class FakeNmcli:
    """Stands in for nmcli: records each call and answers from a script of (start of the call, worked, output)."""

    def __init__(self, *answers):
        self.calls, self.answers = [], list(answers)

    def __call__(self, *args, timeout=60):
        self.calls.append(" ".join(args))
        for start, ok, out in self.answers:
            if self.calls[-1].startswith(start):
                return ok, out
        return True, ""


OFFICE = ("-g GENERAL.CONNECTION dev show wlan1", True, "office-fixed-ip\n")
OFFICE_SSID = ("-g 802-11-wireless.ssid con show office-fixed-ip", True, "Office\n")


class WifiSetupTest(unittest.TestCase):
    def test_a_new_network_gets_its_own_profile_and_replaces_the_apps_last_one(self):
        nm = FakeNmcli(OFFICE, OFFICE_SSID)
        self.assertEqual(netconfig.connect("Workshop", "secret123", "wlan1", nm), (True, "The box is on Workshop now"))
        self.assertEqual(nm.calls[1], "con delete cnc-app-wifi-new")  # a leftover from a try that was cut short
        self.assertEqual(nm.calls[3:], [
            "con add type wifi ifname wlan1 con-name cnc-app-wifi-new ssid Workshop ipv4.route-metric 100",
            "con mod cnc-app-wifi-new connection.autoconnect yes connection.autoconnect-priority 20 "
            "connection.interface-name wlan1 wifi-sec.key-mgmt wpa-psk wifi-sec.psk secret123",
            "-w 45 con up cnc-app-wifi-new ifname wlan1",
            "con delete cnc-app-wifi",
            "con mod cnc-app-wifi-new connection.id cnc-app-wifi",
        ])

    def test_a_wrong_password_removes_the_new_profile_and_brings_the_old_network_back(self):
        nm = FakeNmcli(OFFICE, OFFICE_SSID, ("-w 45 con up", False, "Error: Secrets were required, but not provided."))
        ok, text = netconfig.connect("Workshop", "wrong-one", "wlan1", nm)
        self.assertEqual((ok, text), (False, "Could not connect to Workshop (wrong password?). "
                                             "The box is back on its old Wi-Fi."))
        self.assertEqual(nm.calls[-2:], ["con delete cnc-app-wifi-new", "-w 30 con up office-fixed-ip ifname wlan1"])
        self.assertNotIn("con delete cnc-app-wifi", nm.calls[3:])  # the app's earlier network is kept

    def test_a_network_out_of_range_says_so_and_no_wifi_left_is_reported(self):
        nm = FakeNmcli(OFFICE, OFFICE_SSID, ("-w 45 con up", False, "Error: The Wi-Fi network could not be found."),
                       ("-w 30 con up", False, "Error: timeout"))
        self.assertEqual(netconfig.connect("Far", "secret123", "wlan1", nm),
                         (False, "Could not connect to Far (network not in range). The box has no Wi-Fi now."))
        self.assertEqual(netconfig.connect("Locked", "", "wlan1", nm),  # no password given for a locked network
                         (False, "Could not connect to Locked (not in range, or it needs a password). "
                                 "The box has no Wi-Fi now."))

    def test_the_same_network_is_copied_so_its_fixed_address_stays(self):
        nm = FakeNmcli(OFFICE, OFFICE_SSID)
        self.assertTrue(netconfig.connect("Office", "new-secret", "wlan1", nm)[0])
        self.assertIn("con clone office-fixed-ip cnc-app-wifi-new", nm.calls)
        self.assertFalse([call for call in nm.calls if call.startswith("con add")])

    def test_an_open_network_has_no_password_settings(self):
        nm = FakeNmcli(("-g GENERAL.CONNECTION", True, ""))  # the adapter is on no network
        self.assertTrue(netconfig.connect("Cafe", "", "wlan1", nm)[0])
        self.assertFalse([call for call in nm.calls if "psk" in call or "clone" in call])

    def test_names_and_passwords_are_checked(self):
        self.assertEqual(netconfig.check("Office", "secret123"), "")
        self.assertEqual(netconfig.check("Open one", ""), "")
        for ssid, password in (("", "secret123"), ("x" * 33, "secret123"), ("Office", "short"), ("Office", "x" * 65),
                               (None, "secret123"), ("Office", 12345678), ("Of\nfice", "secret123")):
            self.assertNotEqual(netconfig.check(ssid, password), "", (ssid, password))

    def test_scan_lists_networks_strongest_first_and_names_the_current_one(self):
        nm = FakeNmcli(("-t -f ACTIVE,SIGNAL,SSID", True,
                        "no:40:Guest\nyes:72:Office\nno:90:Lab\\:2\nno:55:\nno:30:Office\n"))
        self.assertEqual(netconfig.scan("wlan1", nm), ("Office", ["Lab:2", "Office", "Guest"]))

    def test_the_adapter_is_the_configured_one_else_the_one_in_use(self):
        nm = FakeNmcli(("-t -f DEVICE,TYPE dev", True, "wlan1:wifi\nwlan0:wifi\nlo:loopback\neth0:ethernet\n"))
        proc = Path(tempfile.mkdtemp())
        (proc / "route").write_text(ROUTE)
        self.assertEqual(netconfig.adapter("wlan0", nm, proc), "wlan0")
        self.assertEqual(netconfig.adapter(None, nm, proc), "wlan1")      # metric 100: the link in use
        self.assertEqual(netconfig.adapter("wlan7", nm, proc), "wlan1")   # a wrong name in config.json
        self.assertIsNone(netconfig.adapter(None, FakeNmcli(("-t", True, "lo:loopback\n")), proc))


@unittest.skipIf(Server is None, "needs dbus and gi (runs on the box)")
class WifiCommandTest(unittest.TestCase):
    def box(self):
        box = FakeServer(relays(latch=False))
        box.config, box.net_job, box.wifi, box.temp, box.tried = {"wifi_adapter": "wlan1"}, None, -50, 44.0, []
        box.ip = "192.168.0.188"
        box.wifi_work = lambda *args: box.tried.append(args)  # the worker thread's job, without NetworkManager
        box.push = lambda force=False: None
        return box

    def test_a_bad_password_is_refused_before_anything_is_changed(self):
        box = self.box()
        self.assertFalse(Server.wifi_set(box, "Workshop", "short")[0])
        self.assertEqual((box.net_job, box.tried), (None, []))

    def test_a_change_runs_in_the_background_one_at_a_time_and_never_logs_the_password(self):
        box = self.box()
        with mock.patch.object(netconfig, "adapter", return_value="wlan1"):
            self.assertEqual(Server.wifi_set(box, "Workshop", "secret123"), (True, "Connecting the box to Workshop…"))
            self.assertEqual(Server.wifi_set(box, "Other", "secret123"), (False, "The box is still connecting. Wait a moment"))
        for _ in range(50):  # the worker thread
            if box.tried:
                break
            time.sleep(0.01)
        self.assertEqual(box.tried, [("Workshop", "secret123", "wlan1")])
        self.assertEqual(Server.extras(box, 5.0)["ws"], {"s": "busy", "m": "Connecting the box to Workshop"})
        Server.wifi_done(box, False, "Could not connect to Workshop (wrong password?). The box is back on its old Wi-Fi.")
        self.assertEqual(box.net_job["s"], "fail")
        self.assertNotIn("secret123", " ".join(box.tracker.said))
        now = box.net_job["t"]
        self.assertEqual(Server.extras(box, now + 60)["ws"]["s"], "fail")
        self.assertNotIn("ws", Server.extras(box, now + 121))  # the result is shown for two minutes

    def test_only_the_admin_login_is_told_the_ip_address(self):
        box = self.box()
        self.assertEqual(Server.extras(box, 5.0)["ip"], "192.168.0.188")
        for other in ("ravi", "Admin", ""):
            box.tracker.operator = other
            self.assertNotIn("ip", Server.extras(box, 5.0))

    def test_the_fullest_status_fits_one_notification(self):
        rig = Rig()
        rig.tr.login("admin", rig.t)
        rig.tr.ops = {op: 9999 for op in ("cut", "stamp", "hole_a", "hole_b")}
        rig.edge("pump", False)
        rig.run(100)
        for name in ("é" * 16, '"' * 32, "x" * 32):
            box = self.box()
            box.ip = "192.168.100.188"
            Server.wifi_done(box, False, f"Could not connect to {name} (not in range, or it needs a password). "
                                         "The box is back on its old Wi-Fi.")
            status = fit(rig.tr.status(rig.t) | Server.extras(box, box.net_job["t"]) | {"lt": 1})
            self.assertLessEqual(len(encoded(status)), 500)
            self.assertTrue(status["ws"]["m"].startswith("Could not connect to"))
        self.assertEqual(fit({"st": "OFF"}), {"st": "OFF"})  # short ones are left alone

    def test_no_wifi_adapter_is_reported(self):
        with mock.patch.object(netconfig, "adapter", return_value=None):
            self.assertEqual(Server.wifi_set(self.box(), "Workshop", "secret123"), (False, "This box has no Wi-Fi adapter"))
            self.assertEqual(Server.wifi_info(self.box()), (False, "This box has no Wi-Fi adapter"))

    def test_the_network_list_fits_one_bluetooth_reply(self):
        names = [f"A network with a very long name {i:02d}" for i in range(30)]
        with mock.patch.object(netconfig, "adapter", return_value="wlan1"), \
                mock.patch.object(netconfig, "scan", return_value=("Office", names)), \
                mock.patch.object(netconfig, "rescan"):
            ok, text, data = Server.wifi_info(self.box())
        self.assertEqual((ok, text, data["ssid"], data["nets"][0]), (True, "", "Office", names[0]))
        self.assertLessEqual(len(json.dumps(data)), 400)
        self.assertGreaterEqual(len(data["nets"]), 5)


class TemperatureTest(unittest.TestCase):
    def test_reads_thousandths_of_a_degree(self):
        zone = Path(tempfile.mkdtemp()) / "temp"
        zone.write_text("43816\n")
        self.assertEqual(temperature.cpu(zone), 43.8)

    def test_no_reading_is_none(self):
        missing = Path(tempfile.mkdtemp()) / "temp"
        self.assertIsNone(temperature.cpu(missing))
        missing.write_text("n/a\n")
        self.assertIsNone(temperature.cpu(missing))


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
