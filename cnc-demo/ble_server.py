#!/usr/bin/env python3
"""Bluetooth LE service for the CNC box. Tracks the machine and talks to the operator's phone.

The machine's signals come from the IO board (or the simulator, config "source": "sim");
tracker.py turns them into cycles, counts and reason requests, store.py keeps them.
The phone must pair (the link is encrypted) and then log in before any command works.
Only one phone can be connected at a time. Losing the phone does not log the operator out:
the shift goes on and the same operator can reconnect. STATUS_FILE mirrors the live status.
"""
from __future__ import annotations

import hmac
import json
import os
import signal
import socket
import sys
import threading
import time
from pathlib import Path

import dbus
import dbus.exceptions
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib

from identity import box_id, qr_payload
from inputs import GpioInputs, SimInputs
from leds import Leds
import netconfig
from outputs import Outputs
from stopwatch import Stopwatch
from store import Store
from tracker import Tracker
import temperature
import wifi

HERE = Path(__file__).resolve().parent
STATUS_FILE = Path(os.environ.get("RUNTIME_DIRECTORY", "/tmp")) / "status.json"
STATE_DIR = Path(os.environ.get("STATE_DIRECTORY", HERE / "state"))
START_GAP_S = 3.0  # ignore a second Start press within this time

SERVICE_UUID = "6d6d736b-0001-4c8e-9f3d-1a2b3c4d5e6f"
COMMAND_UUID = "6d6d736b-0002-4c8e-9f3d-1a2b3c4d5e6f"  # phone writes {"id":7,"cmd":"start"} (or "stop")
REPLY_UUID = "6d6d736b-0003-4c8e-9f3d-1a2b3c4d5e6f"    # Pi answers {"id":7,"ok":true,"msg":"..."}
STATUS_UUID = "6d6d736b-0004-4c8e-9f3d-1a2b3c4d5e6f"   # read: who am I; notify: live status

BLUEZ = "org.bluez"
PROPS = "org.freedesktop.DBus.Properties"
OBJMGR = "org.freedesktop.DBus.ObjectManager"
GATT_SERVICE = "org.bluez.GattService1"
GATT_CHAR = "org.bluez.GattCharacteristic1"
ADVERT = "org.bluez.LEAdvertisement1"
AGENT = "org.bluez.Agent1"
ROOT = "/mmsk/cnc"
TICK_MS = 200


def log(*args):
    print(*args, flush=True)


def sd_notify(message: str) -> None:
    """Tell systemd we are alive (Type=notify, WatchdogSec in cnc-demo.service)."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.connect(address)
        sock.sendall(message.encode())


def boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def clock_set() -> bool:
    """True once systemd-timesyncd has set the clock from the network since this boot."""
    return Path("/run/systemd/timesync/synchronized").exists()


def to_bytes(obj) -> dbus.Array:
    return dbus.Array(encoded(obj), signature="y")


def encoded(obj) -> bytes:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode()


def fit(status: dict, limit: int = 500) -> dict:
    """Shortens the Wi-Fi message when the status would not fit one Bluetooth notification (512 bytes)."""
    over, job = len(encoded(status)) - limit, status.get("ws")
    if over <= 0 or not job:
        return status
    return status | {"ws": job | {"m": job["m"][:max(0, len(job["m"]) - over - 3)] + "…"}}


class Failed(dbus.exceptions.DBusException):
    _dbus_error_name = "org.bluez.Error.Failed"


class Rejected(dbus.exceptions.DBusException):
    _dbus_error_name = "org.bluez.Error.Rejected"


class PropertyObject(dbus.service.Object):
    """D-Bus object whose properties are served from self.props."""
    iface = ""
    props: dict = {}

    @dbus.service.method(PROPS, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface):
        return self.props if interface == self.iface else {}

    @dbus.service.method(PROPS, in_signature="ss", out_signature="v")
    def Get(self, interface, name):
        return self.props[name]

    @dbus.service.signal(PROPS, signature="sa{sv}as")
    def PropertiesChanged(self, interface, changed, invalidated):
        pass


class Service(PropertyObject):
    iface = GATT_SERVICE

    def __init__(self, bus):
        self.path = ROOT + "/service0"
        self.props = {"UUID": SERVICE_UUID, "Primary": dbus.Boolean(True)}
        super().__init__(bus, self.path)


class Characteristic(PropertyObject):
    iface = GATT_CHAR

    def __init__(self, bus, service, index, uuid, flags, on_read=None, on_write=None, on_stop=None):
        self.path = f"{service.path}/char{index}"
        self.on_read, self.on_write, self.on_stop, self.notifying = on_read, on_write, on_stop, False
        self.props = {
            "UUID": uuid,
            "Service": dbus.ObjectPath(service.path),
            "Flags": dbus.Array(flags, signature="s"),
        }
        super().__init__(bus, self.path)

    @dbus.service.method(GATT_CHAR, in_signature="a{sv}", out_signature="ay")
    def ReadValue(self, options):
        if not self.on_read:
            raise Failed("not readable")
        return to_bytes(self.on_read(options))[int(options.get("offset", 0)):]

    @dbus.service.method(GATT_CHAR, in_signature="aya{sv}")
    def WriteValue(self, value, options):
        if not self.on_write:
            raise Failed("not writable")
        self.on_write(bytes(value), str(options.get("device", "")))

    @dbus.service.method(GATT_CHAR)
    def StartNotify(self):
        self.notifying = True

    @dbus.service.method(GATT_CHAR)
    def StopNotify(self):
        self.notifying = False
        if self.on_stop:
            self.on_stop()

    def notify(self, obj):
        if self.notifying:
            self.PropertiesChanged(GATT_CHAR, {"Value": to_bytes(obj)}, [])
        return False


class Application(dbus.service.Object):
    def __init__(self, bus, objects):
        self.objects = objects
        super().__init__(bus, ROOT)

    @dbus.service.method(OBJMGR, out_signature="a{oa{sa{sv}}}")
    def GetManagedObjects(self):
        return {dbus.ObjectPath(o.path): {o.iface: o.props} for o in self.objects}


class Advertisement(PropertyObject):
    iface = ADVERT

    def __init__(self, bus, name):
        self.path = ROOT + "/advert0"
        self.props = {
            "Type": "peripheral",
            "ServiceUUIDs": dbus.Array([SERVICE_UUID], signature="s"),
            "LocalName": name,
            "Discoverable": dbus.Boolean(True),
        }
        super().__init__(bus, self.path)

    @dbus.service.method(ADVERT)
    def Release(self):
        log("Advertisement released by bluetoothd")


class Agent(dbus.service.Object):
    """Accepts 'just works' pairing on the demo adapter only. The login is the real gate."""

    def __init__(self, bus, adapter_path):
        self.path, self.adapter_path = ROOT + "/agent", adapter_path
        super().__init__(bus, self.path)

    def _check(self, device):
        if not str(device).startswith(self.adapter_path + "/"):
            raise Rejected("not the demo adapter")
        log("Pairing accepted for", device)

    @dbus.service.method(AGENT, in_signature="o")
    def RequestAuthorization(self, device):
        self._check(device)

    @dbus.service.method(AGENT, in_signature="ou")
    def RequestConfirmation(self, device, passkey):
        self._check(device)

    @dbus.service.method(AGENT, in_signature="os")
    def AuthorizeService(self, device, uuid):
        self._check(device)

    @dbus.service.method(AGENT)
    def Cancel(self):
        pass

    @dbus.service.method(AGENT)
    def Release(self):
        pass


ADMIN = "admin"  # the only login that is told the box's IP address


class Server:
    def __init__(self, bus, config):
        self.bus, self.config = bus, config
        self.box_id, self.qr = box_id(), qr_payload(config)
        self.leds = Leds(config, log)
        self.owner = ""       # D-Bus path of the connected, logged-in phone
        self.last_id = 0
        self.started_at = -START_GAP_S
        self.sent_at, self.sent = 0.0, None
        self.alive_at = 0.0
        self.wifi = wifi.signal()  # dBm of the box's Wi-Fi, None when it is not on Wi-Fi
        self.temp = temperature.cpu()  # degrees C of the Pi's chip, None when there is no reading
        self.stopwatch = Stopwatch()   # time since the app's Start, frozen at Stop
        self.ip = netconfig.address()  # sent to the admin login only
        self.net_job = None            # the last Wi-Fi change asked from the app: {"s": busy/ok/fail, "m": text, "t"}

        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.store = Store(STATE_DIR / "cnc.db")
        self.outputs = Outputs(config, log)
        self.tracker = None
        source = config.get("source", "gpio")
        self.inputs = (SimInputs if source == "sim" else GpioInputs)(config, self.on_edge, log)
        now = time.monotonic()
        self.tracker = Tracker(config, self.store, self.inputs.roles(), self.inputs.levels(), now,
                               boot_id=boot_id(), clock_ok=clock_set)
        # outputs.latch: Start holds DO4 on, and DO4 is wired to the pump input, so the machine is off until Start
        self.latched = self.outputs.latch and self.outputs.ready("start") and not self.inputs.sim
        self.tracker.pump_quiet = self.latched
        self.last_tick = now

        self.adapter_path = self._find_adapter(config["adapter_address"])
        obj = bus.get_object(BLUEZ, self.adapter_path)
        props = dbus.Interface(obj, PROPS)
        props.Set("org.bluez.Adapter1", "Powered", dbus.Boolean(True))
        props.Set("org.bluez.Adapter1", "Alias", config["machine_name"])
        props.Set("org.bluez.Adapter1", "Pairable", dbus.Boolean(True))

        service = Service(bus)
        self.command = Characteristic(bus, service, 0, COMMAND_UUID, ["encrypt-write"], on_write=self.on_command)
        self.reply = Characteristic(bus, service, 1, REPLY_UUID, ["notify"])
        self.status = Characteristic(bus, service, 2, STATUS_UUID, ["encrypt-read", "notify"],
                                     on_read=self.on_identify, on_stop=self.on_unsubscribed)
        self.app = Application(bus, [service, self.command, self.reply, self.status])
        self.advert = Advertisement(bus, config["machine_name"])
        self.agent = Agent(bus, self.adapter_path)

        self.agents = dbus.Interface(bus.get_object(BLUEZ, "/org/bluez"), "org.bluez.AgentManager1")
        self.agents.RegisterAgent(self.agent.path, "NoInputNoOutput")
        self.agents.RequestDefaultAgent(self.agent.path)
        dbus.Interface(obj, "org.bluez.GattManager1").RegisterApplication(
            ROOT, {}, reply_handler=lambda: log("GATT service registered"), error_handler=self.fatal)
        dbus.Interface(obj, "org.bluez.LEAdvertisingManager1").RegisterAdvertisement(
            self.advert.path, {}, reply_handler=lambda: log(f"Advertising as {config['machine_name']!r}"),
            error_handler=self.fatal)

        bus.add_signal_receiver(self.on_device_changed, "PropertiesChanged", PROPS, BLUEZ,
                                arg0="org.bluez.Device1", path_keyword="path")
        bus.watch_name_owner(BLUEZ, lambda owner: owner or self.fatal("bluetoothd stopped"))
        GLib.timeout_add(TICK_MS, self.tick)

    def _find_adapter(self, address):
        objects = dbus.Interface(self.bus.get_object(BLUEZ, "/"), OBJMGR).GetManagedObjects()
        for path, ifaces in objects.items():
            if ifaces.get("org.bluez.Adapter1", {}).get("Address") == address:
                return str(path)
        sys.exit(f"Bluetooth adapter {address} not found. Is the UB500 plugged in?")

    def fatal(self, error):
        log("Fatal:", error)
        os._exit(1)  # systemd restarts the service with a clean registration

    # ── machine side ─────────────────────────────────────────────────────────
    def on_edge(self, role, active, t):
        if self.tracker:
            self.tracker.edge(role, active, t)
            self.push()

    # ── phone side ───────────────────────────────────────────────────────────
    def on_identify(self, options):
        owner_elsewhere = bool(self.owner) and self.owner != str(options.get("device", ""))
        return {"nm": self.config["machine_name"], "box": self.box_id, "busy": owner_elsewhere}

    def on_command(self, raw, device):
        try:
            msg = json.loads(raw)
            msg_id, cmd = int(msg["id"]), msg["cmd"]
        except (ValueError, KeyError, TypeError):
            raise Failed("bad command")
        ok, text, *data = self.handle(msg_id, cmd, msg, device)
        if ok:
            self.leds.pressed(cmd)
        self.update_leds(time.monotonic())
        reply = {"id": msg_id, "ok": ok, "msg": text} | ({"data": data[0]} if data else {})
        GLib.idle_add(self.reply.notify, reply)
        self.push(force=True)

    def handle(self, msg_id, cmd, msg, device):
        now, tracker = time.monotonic(), self.tracker
        if self.owner and device != self.owner:
            return False, f"Machine is in use by {tracker.operator}"
        if cmd == "login":
            user, password = str(msg.get("user", "")), str(msg.get("pass", ""))
            good = hmac.compare_digest(user.encode(), self.config["username"].encode())
            good &= hmac.compare_digest(password.encode(), self.config["password"].encode())
            if not good:
                tracker.log("Login refused")
                return False, "Wrong username or password"
            self.owner, self.last_id = device, msg_id
            return True, tracker.login(user, now)
        if not self.owner:
            return False, "Log in first"
        if msg_id <= self.last_id:
            return False, "Duplicate command ignored"
        self.last_id = msg_id
        if cmd == "logout":
            tracker.logout("logged out", now)
            self.owner = ""
            return True, "Logged out"
        if cmd == "start":
            return self.start(now)
        if cmd == "stop":
            return self.stop()
        if cmd == "reasons":
            return True, "", tracker.reasons(msg.get("value"))
        if cmd == "reason":
            return tracker.answer(msg.get("kind"), msg.get("value"), now)
        if cmd == "target":
            return tracker.set_target(msg.get("value"))
        if cmd == "reset":
            return tracker.reset()
        if cmd == "wifi_info":
            return self.wifi_info()
        if cmd == "wifi_set":
            return self.wifi_set(msg.get("ssid"), msg.get("pass", ""))
        if cmd == "sim":
            if not self.inputs.sim:
                return False, "Only in simulator mode"
            return self.inputs.toggle(msg.get("value"), now)
        return False, "Unknown command"

    def start(self, now):
        if self.latched and self.outputs.is_on("start"):
            return False, "The machine is already started"
        ok, why = self.tracker.can_start(need_pump=not self.latched)
        if not ok:
            return False, why
        if now - self.started_at < START_GAP_S:
            return False, "Start was just sent"
        if self.inputs.sim:
            self.inputs.start(now)
        elif self.outputs.ready("start"):
            self.outputs.press("start")  # the pump input coming on clears tracker.pump_quiet
        elif self.outputs.quiet_if_unset:
            self.started_at = now
            self.stopwatch.start(now)
            self.tracker.log(f"{self.tracker.operator} pressed Start (no start relay set up)")
            return True, ""  # an empty message: the app shows nothing
        else:
            return False, "Start relay is not set up on this box"
        self.started_at = now
        self.stopwatch.start(now)
        self.tracker.log(f"{self.tracker.operator} pressed Start")
        return True, "Machine started" if self.latched else "Start signal sent"

    def stop(self):
        """Always allowed while logged in: a stop is never refused for the machine's state."""
        if self.inputs.sim:
            self.inputs.stop()
        elif self.outputs.ready("stop") or self.latched:
            if self.latched:
                self.tracker.pump_quiet = True  # the pump input going off now is this Stop: no reason popup
            if self.outputs.ready("stop"):
                self.outputs.press("stop")
            else:
                self.outputs.relays["start"].off()
        elif self.outputs.quiet_if_unset:
            self.stopwatch.stop(time.monotonic())
            self.tracker.log(f"{self.tracker.operator} pressed Stop (no stop relay set up)")
            return True, ""
        else:
            return False, "Stop relay is not set up on this box. Use the machine's stop button"
        self.stopwatch.stop(time.monotonic())
        self.tracker.log(f"{self.tracker.operator} pressed Stop")
        return True, "Machine stopped" if self.latched else "Stop signal sent"

    # ── the box's Wi-Fi, set from the app ────────────────────────────────────
    def wifi_info(self):
        """The network the box is on and the ones it can see, for the app's Wi-Fi dialog."""
        iface = netconfig.adapter(self.config.get("wifi_adapter"))
        if not iface:
            return False, "This box has no Wi-Fi adapter"
        current, nets = netconfig.scan(iface)
        threading.Thread(target=netconfig.rescan, args=(iface,), daemon=True).start()  # fresh for the next look
        data = {"ssid": current, "nets": nets[:8]}
        while data["nets"] and len(json.dumps(data)) > 400:  # the reply is one Bluetooth notification
            data["nets"].pop()
        return True, "", data

    def wifi_set(self, ssid, password):
        problem = netconfig.check(ssid, password)
        if problem:
            return False, problem
        if self.net_job and self.net_job["s"] == "busy":
            return False, "The box is still connecting. Wait a moment"
        iface = netconfig.adapter(self.config.get("wifi_adapter"))
        if not iface:
            return False, "This box has no Wi-Fi adapter"
        self.net_job = {"s": "busy", "m": f"Connecting the box to {ssid}"}
        self.tracker.log(f"{self.tracker.operator} set the box's Wi-Fi to {ssid}")  # never the password
        threading.Thread(target=self.wifi_work, args=(ssid, password, iface), daemon=True).start()
        return True, f"Connecting the box to {ssid}…"

    def wifi_work(self, ssid, password, iface):
        """Worker thread: NetworkManager can take most of a minute, and the main loop must keep ticking."""
        try:
            ok, text = netconfig.connect(ssid, password, iface)
        except Exception as error:
            ok, text = False, f"Could not change the Wi-Fi: {error}"
        GLib.idle_add(self.wifi_done, ok, text)

    def wifi_done(self, ok, text):
        self.net_job = {"s": "ok" if ok else "fail", "m": text[:110], "t": time.monotonic()}
        self.tracker.log(text)
        self.push(force=True)
        return False

    def end_link(self, why):
        """The phone is gone. The operator stays logged in; the shift goes on."""
        self.tracker.log(f"{self.tracker.operator or 'Phone'} {why}")
        self.owner = ""

    def on_unsubscribed(self):
        """The app's link is gone, even if the phone itself still looks connected."""
        if self.owner:
            log("Status subscription ended")
            self.end_link("lost connection")

    def on_device_changed(self, _iface, changed, _invalidated, path=None):
        if "Connected" in changed and str(path).startswith(self.adapter_path + "/"):
            log(path, "connected" if changed["Connected"] else "disconnected")
            if changed["Connected"]:
                # The desktop's Bluetooth menu may have become the default agent since we started.
                self.agents.RequestDefaultAgent(self.agent.path, reply_handler=lambda: None,
                                                error_handler=lambda e: log("Agent:", e))
            elif path == self.owner:
                self.end_link("lost connection")

    # ── timer ────────────────────────────────────────────────────────────────
    def tick(self):
        now = time.monotonic()
        self.inputs.tick(now)
        self.tracker.tick(now)
        self.last_tick = now
        if self.inputs.sim and self.inputs.running and self.tracker.pieces >= self.tracker.target:
            self.inputs.stop()
            self.stopwatch.stop(now)
        if now - self.alive_at >= 1.0:
            self.alive_at = now
            self.resync(now)
            self.wifi = wifi.signal()
            self.temp = temperature.cpu()
            self.ip = netconfig.address()
            sd_notify("WATCHDOG=1")
        self.update_leds(now)
        if self.owner and not self.tracker.operator:  # logged out at shift end
            self.push(force=True)
            self.owner = ""
        self.push()
        self.write_status_file(now)
        return True

    def update_leds(self, now):
        self.leds.update(self.tracker.state(now), self.tracker.auto_on,
                         bluetooth=bool(self.owner), wifi=self.wifi is not None)

    def resync(self, now):
        """Catch an edge the GPIO callbacks missed: compare with the pins once a second."""
        for role, active in self.inputs.levels().items():
            if self.tracker.level.get(role) != active:
                log(f"Input {role} resynced to {'on' if active else 'off'}")
                self.tracker.edge(role, active, now)

    def push(self, force=False):
        """Notify the phone once a second, or at once when something the operator sees changes."""
        if not self.owner:
            return
        now = time.monotonic()
        status = self.tracker.status(now) | self.extras(now)
        if self.latched:
            status["lt"] = 1 if self.outputs.is_on("start") else 2 if self.outputs.is_on("stop") else 0
        if self.inputs.sim:
            status["sim"] = {"h": self.inputs.held}  # the app shows its test switches
        rq = status["rq"] or {}
        key = (status["st"], status["on"], status["cl"], status["pc"], status["tg"], status["op"],
               rq.get("k"), rq.get("n"), status["sh"], str(status.get("sim")), status.get("lt"), status["sr"],
               (status.get("ws") or {}).get("s"))
        if force or key != self.sent or now - self.sent_at >= 1.0:
            self.sent, self.sent_at = key, now
            self.status.notify(fit(status))

    def extras(self, now):
        """What the box adds to the tracker's status: Wi-Fi dBm, chip temperature, the Start stopwatch."""
        data = {"wf": self.wifi, "tp": self.temp, "sw": self.stopwatch.seconds(now), "sr": self.stopwatch.running}
        if self.tracker.operator == ADMIN:
            data["ip"] = self.ip
        job = self.net_job
        if job and (job["s"] == "busy" or now - job["t"] < 120):  # the result is shown for two minutes
            data["ws"] = {"s": job["s"], "m": job["m"]}
        return data

    def write_status_file(self, now):
        data = self.tracker.status(now) | {
            **self.extras(now), "name": self.config["machine_name"], "qr": self.qr, "inputs": self.tracker.level,
            "events": list(self.tracker.events), "time": time.time(),
        }
        tmp = STATUS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(STATUS_FILE)

    def close(self):
        self.outputs.close()
        self.inputs.close()
        self.leds.close()
        self.store.put("heartbeat", time.time())
        self.store.close()


def main():
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    config = json.loads((HERE / "config.json").read_text())
    loop = GLib.MainLoop()
    server = Server(dbus.SystemBus(), config)
    for sig in (signal.SIGTERM, signal.SIGINT):
        GLib.unix_signal_add(GLib.PRIORITY_HIGH, sig, loop.quit)
    sd_notify("READY=1")
    loop.run()
    server.close()


if __name__ == "__main__":
    main()
