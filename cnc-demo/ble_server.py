#!/usr/bin/env python3
"""Bluetooth LE service for the CNC demo. Runs the simulated machine and talks to the phone.

The phone must pair (the link is encrypted) and then log in before any command works.
Only one phone can be logged in at a time. The Pi's GUI reads STATUS_FILE.
"""
from __future__ import annotations

import hmac
import json
import os
import signal
import sys
import time
from pathlib import Path

import dbus
import dbus.exceptions
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib

from identity import box_id, qr_payload
from leds import Leds
from machine import Machine

HERE = Path(__file__).resolve().parent
STATUS_FILE = Path(os.environ.get("RUNTIME_DIRECTORY", "/tmp")) / "status.json"

SERVICE_UUID = "6d6d736b-0001-4c8e-9f3d-1a2b3c4d5e6f"
COMMAND_UUID = "6d6d736b-0002-4c8e-9f3d-1a2b3c4d5e6f"  # phone writes {"id":7,"cmd":"start"}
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


def to_bytes(obj) -> dbus.Array:
    return dbus.Array(json.dumps(obj, separators=(",", ":")).encode(), signature="y")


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


class Server:
    def __init__(self, bus, config):
        self.bus, self.config = bus, config
        self.machine = Machine(int(config["target"]))
        self.box_id, self.qr = box_id(), qr_payload(config)
        self.leds = Leds(config, log)
        self.owner = ""       # D-Bus path of the logged-in phone
        self.operator = ""
        self.last_id = 0
        self.last_tick = time.monotonic()
        self.sent_at, self.sent = 0.0, None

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
        ok, text = self.handle(msg_id, cmd, msg, device)
        if ok:
            self.leds.pressed(cmd)
        self.leds.update(self.machine.state, self.machine.auto)
        GLib.idle_add(self.reply.notify, {"id": msg_id, "ok": ok, "msg": text})
        self.push(force=True)

    def handle(self, msg_id, cmd, msg, device):
        if self.owner and device != self.owner:
            return False, f"Machine is in use by {self.operator}"
        if cmd == "login":
            user, password = str(msg.get("user", "")), str(msg.get("pass", ""))
            good = hmac.compare_digest(user.encode(), self.config["username"].encode())
            good &= hmac.compare_digest(password.encode(), self.config["password"].encode())
            if not good:
                self.machine.log("Login refused")
                return False, "Wrong username or password"
            self.owner, self.operator, self.last_id = device, user, msg_id
            self.machine.log(f"{user} logged in")
            return True, "Logged in"
        if not self.owner:
            return False, "Log in first"
        if msg_id <= self.last_id:
            return False, "Duplicate command ignored"
        self.last_id = msg_id
        if cmd == "logout":
            self.end_session("logged out")
            return True, "Logged out"
        return self.machine.command(cmd, msg.get("value"))

    def end_session(self, why):
        self.machine.log(f"{self.operator} {why}")
        self.machine.link_lost()
        self.owner = self.operator = ""

    def on_unsubscribed(self):
        """The app's link is gone, even if the phone itself still looks connected."""
        if self.owner:
            log("Status subscription ended")
            self.end_session("lost connection")

    def on_device_changed(self, _iface, changed, _invalidated, path=None):
        if "Connected" in changed and str(path).startswith(self.adapter_path + "/"):
            log(path, "connected" if changed["Connected"] else "disconnected")
            if changed["Connected"]:
                # The desktop's Bluetooth menu may have become the default agent since we started.
                self.agents.RequestDefaultAgent(self.agent.path, reply_handler=lambda: None,
                                                error_handler=lambda e: log("Agent:", e))
            elif path == self.owner:
                self.end_session("lost connection")

    # ── timer ────────────────────────────────────────────────────────────────
    def tick(self):
        now = time.monotonic()
        self.machine.tick(min(now - self.last_tick, 2.0))
        self.last_tick = now
        self.leds.update(self.machine.state, self.machine.auto)
        self.push()
        self.write_status_file()
        return True

    def push(self, force=False):
        """Notify the phone once a second, or at once when the state changes."""
        if not self.owner:
            return
        status = self.machine.status()
        key = (status["st"], status["ph"], status["pc"], status["tg"], status["au"], status["hd"])
        now = time.monotonic()
        if force or key != self.sent or now - self.sent_at >= 1.0:
            self.sent, self.sent_at = key, now
            self.status.notify(status)

    def write_status_file(self):
        data = self.machine.status() | {
            "name": self.config["machine_name"], "operator": self.operator, "qr": self.qr,
            "events": list(self.machine.events), "time": time.time(),
        }
        tmp = STATUS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(STATUS_FILE)


def main():
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    config = json.loads((HERE / "config.json").read_text())
    loop = GLib.MainLoop()
    server = Server(dbus.SystemBus(), config)
    for sig in (signal.SIGTERM, signal.SIGINT):
        GLib.unix_signal_add(GLib.PRIORITY_HIGH, sig, loop.quit)
    loop.run()
    server.leds.close()


if __name__ == "__main__":
    main()
