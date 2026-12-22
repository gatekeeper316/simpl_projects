#!/usr/bin/env python3
"""Status screen for the CNC demo. Display only: the machine is controlled from the phone.

Designed for 800x480 and scales up. F11 toggles fullscreen, Esc leaves it.
"""
import json
import sys
import time
import tkinter as tk
from pathlib import Path

try:
    import qrcode
except ImportError:  # sudo apt install python3-qrcode
    qrcode = None

STATUS_FILE = Path(sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("-") else "/run/cnc-demo/status.json")
BG, CARD, LINE, TEXT, MUTED = "#12181F", "#1C252F", "#2E3A47", "#F2F5F8", "#9AA8B6"
GREEN, AMBER, RED, BLUE, GREY = "#35C46A", "#F2A93B", "#EF5B5B", "#4C9FFF", "#6B7A89"
STATES = {
    "RUNNING": ("Running", GREEN), "LOADING": ("Loading", BLUE), "PAUSED": ("Paused", AMBER),
    "STOPPED": ("Stopped", RED), "OFFLINE": ("Service offline", GREY),
}
STEPS = [("CLAMP", "Clamp"), ("PUNCH", "Punch"), ("DRILL", "Drill"), ("STAMP", "Stamp"), ("UNCLAMP", "Unclamp"), ("HOME", "Home")]


def hms(seconds):
    return f"{seconds // 3600}:{seconds // 60 % 60:02}:{seconds % 60:02}"


class Gui:
    def __init__(self):
        self.qr_text, self.qr_rows = None, []
        self.root = tk.Tk()
        self.root.title("CNC demo")
        self.root.configure(bg=BG)
        self.root.geometry("800x480")
        self.root.minsize(640, 384)
        self.root.bind("<F11>", lambda _: self.fullscreen(not self.root.attributes("-fullscreen")))
        self.root.bind("<Escape>", lambda _: self.fullscreen(False))
        if "--fullscreen" in sys.argv:
            self.fullscreen(True)
        self.canvas = tk.Canvas(self.root, bg=BG, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.refresh()

    def fullscreen(self, on):
        self.root.attributes("-fullscreen", on)

    def read(self):
        try:
            data = json.loads(STATUS_FILE.read_text())
            if abs(time.time() - data["time"]) < 5:
                return data
        except (OSError, ValueError, KeyError):
            pass
        return None

    def refresh(self):
        self.draw(self.read())
        self.root.after(250, self.refresh)

    # Coordinates below are on an 800x480 page; k scales them to the window.
    def text(self, x, y, s, size, color=TEXT, bold=False, anchor="w"):
        font = ("DejaVu Sans", -round(size * self.k), "bold" if bold else "normal")
        return self.canvas.create_text(self.ox + x * self.k, self.oy + y * self.k, text=s, font=font, fill=color, anchor=anchor)

    def box(self, x, y, w, h, fill=CARD):
        k = self.k
        if w > 0:
            self.canvas.create_rectangle(self.ox + x * k, self.oy + y * k, self.ox + (x + w) * k, self.oy + (y + h) * k, fill=fill, width=0)

    def draw(self, d):
        c = self.canvas
        c.delete("all")
        w, h = max(c.winfo_width(), 2), max(c.winfo_height(), 2)
        if w < 50:
            w, h = 800, 480
        self.k = min(w / 800, h / 480)
        self.ox, self.oy = (w - 800 * self.k) / 2, (h - 480 * self.k) / 2
        online = d is not None
        d = d or {"st": "OFFLINE", "ph": "", "pr": 0, "pc": 0, "tg": 0, "op": 0, "ir": 0, "lc": 0, "ac": 0, "rt": 0,
                  "it": 0, "ut": 0, "au": False, "hd": False, "name": "CNC", "operator": "", "events": []}
        label, color = STATES[d["st"]]

        # Header: machine, phone, state
        self.text(20, 32, d["name"], 26, bold=True)
        who = f"Phone connected, operator: {d['operator']}" if d["operator"] else "Waiting for a phone to log in"
        self.text(130, 33, who if online else "Start the cnc-demo service", 14, GREEN if d["operator"] else MUTED)
        self.box(600, 12, 180, 40, color)
        self.text(690, 32, label, 18, BG, True, "center")

        if online and not d["operator"]:
            self.draw_waiting(d)
            return

        # Pieces
        self.box(20, 66, 370, 190)
        self.text(38, 90, "Pieces done", 15, MUTED)
        self.text(36, 158, str(d["pc"]), 84, bold=True)
        self.text(372, 178, f"of {d['tg']}", 24, MUTED, anchor="e")
        done = min(d["pc"] / d["tg"], 1) if d["tg"] else 0
        self.box(38, 222, 334, 14, LINE)
        self.box(38, 222, 334 * done, 14, GREEN)

        # Current cycle
        self.box(410, 66, 370, 190)
        self.text(428, 90, "Current cycle", 15, MUTED)
        self.text(762, 90, f"{min(d['pr'], 100)}%", 15, TEXT, True, "e")
        names = [s[0] for s in STEPS]
        at = names.index(d["ph"]) if d["ph"] in names else -1
        for i, (_, title) in enumerate(STEPS):
            x, y = 428 + (i % 3) * 113, 110 + (i // 3) * 50
            on = i == at
            self.box(x, y, 106, 42, color if on else LINE)
            self.text(x + 53, y + 21, title, 15, BG if on else (TEXT if i < at else MUTED), on, "center")
        self.box(428, 222, 334, 14, LINE)
        self.box(428, 222, 334 * min(d["pr"], 100) / 100, 14, color)

        # Stats
        stats = [("Last cycle", f"{d['lc']:.1f} s"), ("Average cycle", f"{d['ac']:.1f} s"), ("Operations", str(d["op"])),
                 ("Running time", hms(d["rt"])), ("Idle time", hms(d["it"])), ("Utilisation", f"{d['ut']}%")]
        for i, (title, value) in enumerate(stats):
            x, y = 20 + (i % 3) * 126, 270 + (i // 3) * 98
            self.box(x, y, 118, 90)
            self.text(x + 10, y + 22, title, 12, MUTED)
            self.text(x + 10, y + 58, value, 21, bold=True)

        # Activity
        self.box(410, 270, 370, 188)
        self.text(428, 292, "Activity", 15, MUTED)
        mode = "Held: press Next cycle on the phone" if d["hd"] and d["st"] == "LOADING" else f"Auto repeat {'on' if d['au'] else 'off'}"
        self.text(762, 292, mode if online else "", 12, AMBER if d["hd"] and d["st"] == "LOADING" else MUTED, anchor="e")
        for i, (at_time, event) in enumerate(d["events"][:6]):
            self.text(428, 320 + i * 23, at_time, 13, MUTED)
            self.text(500, 320 + i * 23, event if len(event) <= 36 else event[:35] + "…", 13, TEXT if i == 0 else MUTED)
        if online and not d["events"]:
            self.text(428, 320, "Nothing yet. Log in from the phone app.", 13, MUTED)
        self.text(20, 471, "Simulated machine. Emergency stop must stay hardwired.", 11, MUTED)

    def draw_waiting(self, d):
        """No phone logged in: show the QR code the app scans, next to the count."""
        self.box(20, 66, 390, 392, "#FFFFFF")  # white margin, needed by the scanner
        if d["qr"] != self.qr_text and qrcode:
            code = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=0)
            code.add_data(d["qr"])
            code.make(fit=True)
            self.qr_text, self.qr_rows = d["qr"], code.get_matrix()
        if self.qr_rows:
            n = len(self.qr_rows)
            cell = max(int(330 * self.k / n), 1)  # whole pixels keep the modules sharp
            x0 = round(self.ox + 215 * self.k - cell * n / 2)
            y0 = round(self.oy + 262 * self.k - cell * n / 2)
            for r, row in enumerate(self.qr_rows):
                for c, dark in enumerate(row):
                    if dark:
                        x, y = x0 + c * cell, y0 + r * cell
                        self.canvas.create_rectangle(x, y, x + cell, y + cell, fill="#000000", width=0)
        else:
            self.text(215, 262, "Install python3-qrcode", 18, "#000000", anchor="center")
        self.text(430, 92, "Scan to connect", 26, bold=True)
        for i, step in enumerate(["1. Open CNC Remote and log in", "2. Tap Scan QR code", "3. Point the camera at this code"]):
            self.text(430, 136 + i * 30, step, 16, MUTED)
        self.box(430, 236, 350, 222)
        self.text(448, 262, "Pieces done", 15, MUTED)
        self.text(446, 332, str(d["pc"]), 84, bold=True)
        self.text(762, 352, f"of {d['tg']}", 24, MUTED, anchor="e")
        done = min(d["pc"] / d["tg"], 1) if d["tg"] else 0
        self.box(448, 396, 314, 14, LINE)
        self.box(448, 396, 314 * done, 14, GREEN)
        self.text(448, 434, "Waiting for a phone before the next piece" if d["hd"] and d["st"] == "LOADING" else "", 13, AMBER)
        self.text(20, 471, "Simulated machine. Emergency stop must stay hardwired.", 11, MUTED)


if __name__ == "__main__":
    Gui().root.mainloop()
