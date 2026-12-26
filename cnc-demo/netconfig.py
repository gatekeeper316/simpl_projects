"""Setting the box's Wi-Fi from the app, through NetworkManager (nmcli).

The new network is tried on the box's main Wi-Fi adapter. If it does not connect, its profile is removed and the
old network is brought back, so a wrong password does not leave the box offline. Bluetooth is not touched.
If the name is the network that adapter is already on, the new profile is a copy of the current one, so a fixed
IP address stays, with the new password. Any other network gets its address from that network's router (DHCP).

The service user needs the polkit rule cnc-demo-wifi.rules (install.sh) to change NetworkManager.
The password is passed to nmcli as an argument, so local users can see it in the process list for a few seconds.
"""
from __future__ import annotations

import socket
import subprocess
from pathlib import Path

import wifi

PROFILE = "cnc-app-wifi"   # the one NetworkManager profile the app manages
TRIAL = PROFILE + "-new"   # a new network, until it has connected
PRIORITY = "20"            # above the profiles made by hand (10), so the app's network wins after a restart
METRIC = "100"             # the main adapter's route metric: its link is used before the other adapter's (600)


def nmcli(*args: str, timeout: float = 60) -> tuple[bool, str]:
    """(worked, its output or its error text)."""
    try:
        done = subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, str(error)
    return done.returncode == 0, (done.stdout if done.returncode == 0 else done.stderr).strip()


def check(ssid, password) -> str:
    """What is wrong with a network name and password, or "" when they can be a Wi-Fi network's."""
    if not isinstance(ssid, str) or not isinstance(password, str):
        return "Network name and password must be text"
    if not ssid.strip() or len(ssid.encode()) > 32 or any(ord(c) < 32 for c in ssid):
        return "The network name must be 1 to 32 characters"
    if password and not 8 <= len(password) <= 64:
        return "A Wi-Fi password has 8 to 63 characters (leave it empty for an open network)"
    if any(ord(c) < 32 for c in password):
        return "The password has a character that cannot be typed"
    return ""


def adapter(wanted: str | None = None, run=nmcli, proc: Path = Path("/proc/net")) -> str | None:
    """The Wi-Fi adapter a new network goes on: config.json's wifi_adapter, else the one in use, else any."""
    ok, out = run("-t", "-f", "DEVICE,TYPE", "dev")
    names = [line.rsplit(":", 1)[0] for line in out.splitlines() if line.endswith(":wifi")] if ok else []
    if wanted in names:
        return wanted
    for name in wifi.default_routes(proc):
        if name in names:
            return name
    return names[0] if names else None


def address() -> str | None:
    """The box's IP address on the link that carries its default route, or None when it is on no network."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # UDP: only picks the route, nothing is sent
            return s.getsockname()[0]
    except OSError:
        return None


def scan(iface: str, run=nmcli) -> tuple[str, list[str]]:
    """(the network the adapter is on, or ""; the networks it can see, strongest first). No new scan: fast."""
    ok, out = run("-t", "-f", "ACTIVE,SIGNAL,SSID", "dev", "wifi", "list", "ifname", iface, "--rescan", "no")
    current, best = "", {}
    for line in out.splitlines() if ok else []:
        active, _, rest = line.partition(":")
        level, _, name = rest.partition(":")
        name = _plain(name)
        if not name or not level.isdigit():
            continue  # a hidden network has no name
        best[name] = max(best.get(name, 0), int(level))
        if active == "yes":
            current = name
    return current, sorted(best, key=lambda name: -best[name])


def rescan(iface: str, run=nmcli) -> None:
    """Looks for networks again (a few seconds); the next scan() has the fresh list."""
    run("dev", "wifi", "rescan", "ifname", iface, timeout=20)


def connect(ssid: str, password: str, iface: str, run=nmcli) -> tuple[bool, str]:
    """Puts the adapter on a new network. Takes up to a minute, so call it from a worker thread."""
    old = _plain(run("-g", "GENERAL.CONNECTION", "dev", "show", iface)[1])
    run("con", "delete", TRIAL)  # left over from a try that was cut short
    same = bool(old) and _plain(run("-g", "802-11-wireless.ssid", "con", "show", old)[1]) == ssid
    if same:  # the network it is on already: keep its settings (a fixed IP address), change the password
        ok, why = run("con", "clone", old, TRIAL)
    else:
        ok, why = run("con", "add", "type", "wifi", "ifname", iface, "con-name", TRIAL, "ssid", ssid,
                      "ipv4.route-metric", METRIC)
    if ok:
        settings = ["connection.autoconnect", "yes", "connection.autoconnect-priority", PRIORITY,
                    "connection.interface-name", iface]
        if password:
            settings += ["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password]
        ok, why = run("con", "mod", TRIAL, *settings)
    if ok and same and not password:
        ok, why = run("con", "mod", TRIAL, "remove", "802-11-wireless-security")
    if ok:
        ok, why = run("-w", "45", "con", "up", TRIAL, "ifname", iface, timeout=70)
    if ok:
        run("con", "delete", PROFILE)  # the network the app set before, if any
        run("con", "mod", TRIAL, "connection.id", PROFILE)
        return True, f"The box is on {ssid} now"
    run("con", "delete", TRIAL)
    back = bool(old) and run("-w", "30", "con", "up", old, "ifname", iface, timeout=50)[0]
    return False, (f"Could not connect to {ssid}{_reason(why, bool(password))}. "
                   + ("The box is back on its old Wi-Fi." if back else "The box has no Wi-Fi now."))


def _reason(error: str, with_password: bool) -> str:
    text = error.lower()
    if "secret" in text or "password" in text or "psk" in text:
        return " (wrong password?)"
    if "not be found" in text or "not found" in text or "no network" in text:
        # With no password NetworkManager looks for an open network of that name, and does not see a locked one
        return " (network not in range)" if with_password else " (not in range, or it needs a password)"
    return ""


def _plain(text: str) -> str:
    """nmcli's terse output escapes ":" and backslash with a backslash."""
    return text.strip().replace("\\:", ":").replace("\\\\", "\\")
