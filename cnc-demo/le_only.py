#!/usr/bin/env python3
"""Gets the demo adapter ready: clears a software block (rfkill), then turns classic Bluetooth off
so phones connect by LE only.

Runs as root before the service starts. Uses the kernel's Bluetooth management socket,
because btmgmt hangs when it has no terminal.
Usage: le_only.py /path/to/config.json
"""
import ctypes
import json
from pathlib import Path
import socket
import struct
import sys
import time

READ_INDEX_LIST, READ_INFO, SET_POWERED, SET_BREDR = 0x0003, 0x0004, 0x0005, 0x002A
NO_INDEX, CONTROL_CHANNEL = 0xFFFF, 3
POWERED, BREDR = 1 << 0, 1 << 7


class Management:
    def __init__(self):
        self.sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI)
        self.sock.settimeout(5)
        address = struct.pack("<HHH", socket.AF_BLUETOOTH, NO_INDEX, CONTROL_CHANNEL)
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.bind(self.sock.fileno(), address, len(address)) != 0:
            raise OSError(ctypes.get_errno(), "cannot open the Bluetooth management channel (run as root)")

    def call(self, opcode, index=NO_INDEX, data=b""):
        self.sock.send(struct.pack("<HHH", opcode, index, len(data)) + data)
        while True:
            packet = self.sock.recv(1024)
            event, _, _ = struct.unpack_from("<HHH", packet)
            if event in (0x0001, 0x0002) and struct.unpack_from("<H", packet, 6)[0] == opcode:
                if packet[8]:
                    raise RuntimeError(f"command 0x{opcode:04x} failed with status 0x{packet[8]:02x}")
                return packet[9:]


def find(mgmt, wanted):
    reply = mgmt.call(READ_INDEX_LIST)
    for (index,) in struct.iter_unpack("<H", reply[2:2 + 2 * struct.unpack_from("<H", reply)[0]]):
        info = mgmt.call(READ_INFO, index)
        if ":".join(f"{b:02X}" for b in reversed(info[:6])) == wanted:
            return index, struct.unpack_from("<I", info, 13)[0]
    return None


def unblock(index):
    """A fresh Raspberry Pi OS often starts with Bluetooth soft-blocked; a blocked adapter cannot power on."""
    for switch in Path("/sys/class/rfkill").glob("rfkill*"):
        if (switch / "name").read_text().strip() == f"hci{index}" and (switch / "soft").read_text().strip() == "1":
            (switch / "soft").write_text("0")
            print(f"hci{index} was blocked, now unblocked")


def main():
    with open(sys.argv[1]) as f:
        wanted = json.load(f)["adapter_address"].upper()
    mgmt = Management()
    for _ in range(20):  # at boot the USB adapter can take a few seconds to appear
        adapter = find(mgmt, wanted)
        if adapter:
            break
        time.sleep(1)
    else:
        sys.exit(f"Bluetooth adapter {wanted} not found")
    index, settings = adapter
    unblock(index)
    for attempt in range(20):
        if not settings & BREDR:
            break
        try:  # only allowed while off, and bluetoothd may switch the adapter on in between at boot
            mgmt.call(SET_POWERED, index, b"\x00")
            mgmt.call(SET_BREDR, index, b"\x00")
        except RuntimeError as error:
            print(f"try {attempt + 1}: {error}")
            time.sleep(0.5)
        _, settings = find(mgmt, wanted) or sys.exit(f"Bluetooth adapter {wanted} disappeared")
    else:
        sys.exit(f"Could not make hci{index} LE only")
    for attempt in range(20):  # bluetoothd may be switching it on at the same moment ("busy")
        if settings & POWERED:
            break
        try:
            mgmt.call(SET_POWERED, index, b"\x01")
        except RuntimeError as error:
            print(f"power on, try {attempt + 1}: {error}")
            time.sleep(0.5)
        _, settings = find(mgmt, wanted) or sys.exit(f"Bluetooth adapter {wanted} disappeared")
    else:
        sys.exit(f"Could not switch hci{index} on")
    print(f"hci{index} is LE only")


if __name__ == "__main__":
    main()
