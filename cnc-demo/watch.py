#!/usr/bin/env python3
"""Live view of the box, for bench tests: each input as the tracker sees it, plus what it made of them.

    python3 watch.py          (on the box, while cnc-demo runs; Ctrl+C to stop)

Prints one line whenever something changes. Touch +24 V to a DI terminal and its dot should fill.
"""
import json
import sys
import time
from pathlib import Path

STATUS = Path("/run/cnc-demo/status.json")
HERE = Path(__file__).resolve().parent
DI_OF_GPIO = {21: 1, 20: 2, 16: 3, 12: 4, 7: 5, 8: 6, 25: 7, 24: 8, 23: 9, 18: 10}  # IO board DI number


def main():
    config = json.loads((HERE / "config.json").read_text())
    pins = {role: pin for role, pin in config.get("inputs", {}).items() if pin is not None}
    if config.get("source") == "sim":
        print("Note: the box is in simulator mode, so the real inputs are not read.")
    order = sorted(pins, key=lambda r: DI_OF_GPIO.get(pins[r], 99))
    print("  ".join(f"DI{DI_OF_GPIO.get(pins[r], '?')}={r}" for r in order))
    last = None
    while True:
        try:
            d = json.loads(STATUS.read_text())
        except (OSError, ValueError):
            time.sleep(0.2)
            continue
        levels = d.get("inputs", {})
        dots = " ".join(f"{DI_OF_GPIO.get(pins[r], '?'):>2}{'●' if levels.get(r) else '○'}" for r in order)
        ops = " ".join(f"{k}:{v}" for k, v in sorted(d.get("oc", {}).items())) or "-"
        rq = d.get("rq")
        line = (f"{dots} | {d.get('st', '?'):8} pieces {d.get('pc')}/{d.get('tg')}  ops {ops}  "
                f"cycle {d.get('ct')}s last {d.get('lc')}s  interrupted {d.get('ir')}"
                + (f"  ASKS: {rq['k']} ({rq['s']} s)" if rq else "") + (f"  operator {d['on']}" if d.get("on") else ""))
        key = line.replace(f"cycle {d.get('ct')}s", "")  # do not print every second while a part is clamped
        if key != last:
            print(time.strftime("%H:%M:%S"), line, flush=True)
            last = key
        time.sleep(0.1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
