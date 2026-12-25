"""Turns the machine's input signals into cycles, counts and reason requests.

The rules are IOTDevice/cnc-iot-logic-reference.pdf; "sheet N" below points at them.
Time comes in from outside so the rules can be tested: `t` is time.monotonic() seconds for
durations, `wall()` is the clock for records and shift ends. `clock_ok()` says whether the clock
has been set from the network yet: without a battery clock, a box starts with the time it was
switched off at, so how long it was off is only known once the clock is set.

Input roles the tracker understands (config.json "inputs" maps them to GPIO pins):
  clamp            pincer clamped. A cycle runs from clamp to unclamp (sheet 1)
  cut punch stamp drill hole_a hole_b   operations, counted on each rising edge
  home             machine back at its home position (sheet 2)
  pump             pump running. Off means status "Off" (sheet 9). Missing = always on
  auto             auto mode. Off means manual, status "Paused" (sheet 11). Missing = always auto
Any other role (start, stop, spare ...) only counts as activity.
"""
from __future__ import annotations

import time
from collections import deque
from datetime import datetime, timedelta

OPERATIONS = ("cut", "punch", "stamp", "drill", "hole_a", "hole_b")
MAX_TARGET = 9999

OFF, PAUSED, RUNNING, IDLE, LOADING, HELD_UP, READY = "OFF", "PAUSED", "RUNNING", "IDLE", "LOADING", "HELD_UP", "READY"

# The app shows one reason request at a time, in this order.
KINDS = ("device_off", "pump", "pause", "load")
KIND_NAMES = {"device_off": "device off", "pump": "pump off", "pause": "pause in cycle", "load": "machine held up"}

RULES = {
    "pause_s": 90,      # sheet 4: idle this long mid-cycle asks for a reason
    "load_s": 180,      # sheet 6: load/unload longer than this is "held up"
    "pump_nag_s": 90,   # sheet 9: ask again while the pump stays off with no reason
    "no_home_s": 10,    # sheet 2: flat time added when the part cannot reach home
    "shift_ends": ["07:00", "14:30", "22:00"],  # sheet 7
}

REASONS = {
    "device_off": ["Power cut", "Switched off for maintenance", "Switched off at shift end", "Breakdown", "Other"],
    "pump": ["Break", "Tool change", "Maintenance", "No material", "Breakdown", "Shift change", "Other"],
    "pause": ["Tool change", "Quality check", "Material problem", "Program change", "Breakdown", "Break", "Other"],
    "load": ["Waiting for material", "Crane busy", "Waiting for job sheet", "No helper", "Break", "Other"],
}


def next_shift_end(after: float, ends) -> float:
    """Clock time of the first shift end strictly after `after`."""
    times = sorted(datetime.strptime(e, "%H:%M").time() for e in ends)
    now = datetime.fromtimestamp(after)
    for day in (0, 1):
        for at in times:
            moment = datetime.combine(now.date() + timedelta(days=day), at)
            if moment > now:
                return moment.timestamp()
    return float("inf")


class Tracker:
    def __init__(self, config: dict, store, roles, levels: dict, t: float, wall=time.time, boot_id: str = "",
                 clock_ok=lambda: True):
        self.store, self.wall, self.clock_ok = store, wall, clock_ok
        self.start_t, self.off_since = t, None
        self.rules = RULES | config.get("rules", {})
        self.reason_lists = REASONS | config.get("reasons", {})
        self.has = set(roles)
        self.level = {role: False for role in self.has} | {r: bool(v) for r, v in levels.items() if r in self.has}
        self.events: deque[tuple[str, str]] = deque(maxlen=20)

        self.operator, self.session_id, self.shift_pieces, self.shift_due = "", None, 0, False
        self.cycle = None        # {"t", "wall", "ops"} while a part is clamped
        self.home_wait = None    # piece counted, waiting for the home signal (sheet 2)
        self.gap_t = None        # unclamp time, for the load/unload gap (sheet 5)
        self.wait_t = t          # start of the current wait between cycles, for "held up" (sheet 6)
        self.activity_t = t      # last input edge, for the pause rule (sheet 4)
        self.pump_off_t = t
        self.pump_quiet = False  # the pump is off because the app's Stop let it go (latched relays): no reason asked
        self.requests: dict[str, dict] = {}
        self.answered: dict[str, object] = {}
        self.last_t, self.saved_t, self.last_wall = t, t, wall()
        self.next_shift = next_shift_end(wall(), self.rules["shift_ends"])

        saved = store.get("counters") or {}
        self.target = int(saved.get("target", config.get("target", 50)))
        self._zero()
        for key in ("pieces", "interrupted", "total_cycle", "cycles_timed", "last_cycle", "last_load", "run_s", "idle_s"):
            setattr(self, key, saved.get(key, getattr(self, key)))
        self.ops = dict(saved.get("ops", {}))
        self._after_restart(boot_id, t)
        if self.tracking and self.clamped:
            self._begin(t)  # sheet 10: back on with a part clamped, a fresh cycle begins

    def _zero(self) -> None:
        self.pieces = self.interrupted = self.cycles_timed = self.shift_pieces = 0
        self.total_cycle = self.last_cycle = self.last_load = self.run_s = self.idle_s = 0.0
        self.ops = {}

    def _after_restart(self, boot_id: str, t: float) -> None:
        """Sheet 8 (device off) and sheet 10 (cycle cut by a power cut)."""
        last_seen = self.store.get("heartbeat")
        now = self.wall()
        previous_boot = self.store.get("boot")
        self.store.put("boot", boot_id)
        if boot_id and previous_boot and previous_boot != boot_id:
            self.store.put("pending_off", {"s": -1, "at": last_seen})
            self.off_since = last_seen  # measured in tick() once the clock can be trusted
            self.log("Device was off")
        pending = self.store.get("pending_off")
        if pending:
            self.requests["device_off"] = {"ref": pending["at"], "since": t, "end": t, "n": 1, "nag_t": t, "s": pending["s"]}
        open_cycle = self.store.get("open_cycle")
        if open_cycle:
            self.interrupted += 1
            self.store.add_cycle(open_cycle["wall"], last_seen or now, None, {}, open_cycle.get("op", ""), False, "restart")
            self.store.put("open_cycle", None)
            self.log("Cycle cut by a restart, not counted")
        if self.store.get("session"):
            self.store.session_close(self.store.get("session"), last_seen or now, "device off")
            self.store.put("session", None)
        self._save()

    # ── helpers ──────────────────────────────────────────────────────────────
    @property
    def pump_on(self) -> bool:
        return self.level["pump"] if "pump" in self.has else True

    @property
    def auto_on(self) -> bool:
        return self.level["auto"] if "auto" in self.has else True

    @property
    def clamped(self) -> bool:
        return self.level.get("clamp", False)

    @property
    def tracking(self) -> bool:
        return self.pump_on and self.auto_on

    def log(self, text: str) -> None:
        self.events.appendleft((time.strftime("%H:%M:%S", time.localtime(self.wall())), text))
        self.store.add_event(self.wall(), text)

    def _save(self) -> None:
        self.store.put("counters", {
            "target": self.target, "pieces": self.pieces, "interrupted": self.interrupted, "ops": self.ops,
            "total_cycle": self.total_cycle, "cycles_timed": self.cycles_timed, "last_cycle": self.last_cycle,
            "last_load": self.last_load, "run_s": self.run_s, "idle_s": self.idle_s,
        })

    # ── input edges ──────────────────────────────────────────────────────────
    def edge(self, role: str, active: bool, t: float) -> None:
        if role not in self.level or self.level[role] == active:
            return
        self.level[role] = active
        if role == "pump":
            self._pump(active, t)
            return
        if role == "auto":
            self._mode(active, t)
            return
        self.activity_t = t
        pause = self.requests.get("pause")
        if pause and pause["end"] is None:
            pause["end"] = t
        if not self.tracking:
            return  # pump off or manual mode: nothing is tracked (sheets 9, 11)
        if role == "clamp":
            self._clamp(t) if active else self._unclamp(t)
        elif role in OPERATIONS and active:
            self.ops[role] = self.ops.get(role, 0) + 1
            if self.cycle:
                self.cycle["ops"][role] = self.cycle["ops"].get(role, 0) + 1
            self._save()
        elif role == "home" and active and self.home_wait:
            self._complete(t - self.home_wait["t0"])

    def _pump(self, on: bool, t: float) -> None:
        if on:
            self.log("Pump on")
            self.pump_quiet = False  # on again: a later stop that the app did not send gets its reason popup
            pump = self.requests.get("pump")
            if pump:
                pump["end"] = t
            if self.auto_on:
                self._resume(t)
        else:
            self.log("Pump off")
            self.pump_off_t = t
            self._interrupt("pump off")
            if self.operator and not self.pump_quiet:
                self._ask("pump", t, t, t)  # sheet 9: right away

    def _mode(self, auto: bool, t: float) -> None:
        if auto:
            self.log("Auto mode, tracking resumed")
            if self.pump_on:
                self._resume(t)
        else:
            self.log("Manual mode, status Paused")
            self._interrupt("manual mode")

    def _resume(self, t: float) -> None:
        self.activity_t = self.wait_t = t
        if self.clamped and not self.cycle:
            self._begin(t)  # sheet 10: a fresh cycle begins

    def _begin(self, t: float) -> None:
        self.cycle = {"t": t, "wall": self.wall(), "ops": {}}
        self.store.put("open_cycle", {"wall": self.cycle["wall"], "op": self.operator})

    def _clamp(self, t: float) -> None:
        if self.home_wait:  # sheet 2: next cycle started before reaching home
            self._complete(self.home_wait["t1"] - self.home_wait["t0"] + self.rules["no_home_s"])
        if self.gap_t is not None:
            self.last_load = t - self.gap_t
        self.gap_t = None
        load = self.requests.get("load")
        if load and load["end"] is None:
            load["end"] = t
        self._begin(t)

    def _unclamp(self, t: float) -> None:
        cycle, self.cycle = self.cycle, None
        self.gap_t = self.wait_t = t
        if cycle is None:
            return
        self.store.put("open_cycle", None)
        if not cycle["ops"]:  # sheet 3: clamp alone is not a cycle
            self.store.add_cycle(cycle["wall"], self.wall(), t - cycle["t"], {}, self.operator, False, "no operation")
            self.log("Clamp without an operation, not counted")
            return
        self.pieces += 1
        self.shift_pieces += 1
        self.log(f"Piece {self.pieces} finished")
        if self.pieces == self.target:
            self.log(f"Target of {self.target} reached")
        self.home_wait = {"t0": cycle["t"], "t1": t, "cycle": cycle}
        if "home" not in self.has:
            self._complete(t - cycle["t"] + self.rules["no_home_s"])
        elif self.level["home"]:
            self._complete(t - cycle["t"])
        self._save()

    def _complete(self, seconds: float) -> None:
        """Sheet 2: cycle time complete = operations + travel home (or the flat time)."""
        wait, self.home_wait = self.home_wait, None
        self.last_cycle = seconds
        self.total_cycle += seconds
        self.cycles_timed += 1
        cycle = wait["cycle"]
        self.store.add_cycle(cycle["wall"], self.wall(), seconds, cycle["ops"], self.operator, True, "")
        self._save()

    def _interrupt(self, why: str) -> None:
        """Sheet 10: the cycle is not counted, its operations stay counted."""
        if self.home_wait:
            self._complete(self.home_wait["t1"] - self.home_wait["t0"] + self.rules["no_home_s"])
        cycle, self.cycle = self.cycle, None
        if cycle is None:
            return
        self.interrupted += 1
        self.store.put("open_cycle", None)
        self.store.add_cycle(cycle["wall"], self.wall(), None, cycle["ops"], self.operator, False, why)
        self.log(f"Cycle interrupted ({why}), not counted")
        self._save()

    # ── operator session ─────────────────────────────────────────────────────
    def login(self, user: str, t: float) -> str:
        if self.operator == user:
            self.log(f"{user} reconnected")
            return "Welcome back"
        if self.operator:
            self.logout(f"replaced by {user}", t)
        self.operator, self.shift_pieces, self.shift_due = user, 0, False
        self.session_id = self.store.session_open(self.wall(), user)
        self.store.put("session", self.session_id)
        self.wait_t = t
        self.log(f"{user} logged in")
        return "Logged in"

    def logout(self, why: str, t: float) -> None:
        if not self.operator:
            return
        self._interrupt("logout")
        for kind in ("pump", "pause", "load"):
            self.requests.pop(kind, None)  # they belonged to the operator who left
        self.store.session_close(self.session_id, self.wall(), why)
        self.store.put("session", None)
        self.log(f"{self.operator} {why}")
        self.operator, self.session_id, self.shift_due = "", None, False
        if self.tracking and self.clamped:
            self._begin(t)  # sheet 10: a fresh cycle begins

    # ── reasons ──────────────────────────────────────────────────────────────
    def _ask(self, kind: str, ref, since: float, t: float) -> None:
        if kind in self.requests or self.answered.get(kind) == ref:
            return
        self.requests[kind] = {"ref": ref, "since": since, "end": None, "n": 1, "nag_t": t, "s": None}
        self.log(f"Reason needed: {KIND_NAMES[kind]}")

    def reasons(self, kind) -> list[str]:
        return list(self.reason_lists.get(kind, [])) if kind in KINDS else []

    def answer(self, kind, choice, t: float) -> tuple[bool, str]:
        request = self.requests.get(kind) if isinstance(kind, str) else None
        if not request:
            return False, "No reason is needed for that"
        labels = self.reasons(kind)
        if isinstance(choice, bool) or not isinstance(choice, int) or not 0 <= choice < len(labels):
            return False, "Pick a reason from the list"
        seconds = self._seconds(request, t)
        self.store.add_reason(self.wall(), kind, labels[choice], seconds, self.operator)
        self.answered[kind] = request["ref"]
        del self.requests[kind]
        if kind == "device_off":
            self.store.put("pending_off", None)
        self.log(f"Reason for {KIND_NAMES[kind]}: {labels[choice]}")
        return True, "Reason saved"

    @staticmethod
    def _seconds(request: dict, t: float) -> int:
        if request["s"] is not None:
            return request["s"]
        return round((request["end"] if request["end"] is not None else t) - request["since"])

    # ── timer ────────────────────────────────────────────────────────────────
    def tick(self, t: float) -> None:
        dt = max(0.0, min(t - self.last_t, 2.0))
        self.last_t = t
        state = self.state(t)
        if state == RUNNING:
            self.run_s += dt
        elif self.operator and state in (IDLE, LOADING, HELD_UP, PAUSED, OFF):
            self.idle_s += dt
        if self.operator:
            if self.tracking and self.cycle and t - self.activity_t >= self.rules["pause_s"]:
                self._ask("pause", self.activity_t, self.activity_t, t)
            if self.tracking and not self.cycle and t - self.wait_t > self.rules["load_s"]:
                self._ask("load", self.wait_t, self.wait_t, t)
            if not self.pump_on and not self.pump_quiet:
                self._ask("pump", self.pump_off_t, self.pump_off_t, t)
                pump = self.requests.get("pump")
                if pump and t - pump["nag_t"] >= self.rules["pump_nag_s"]:
                    pump["n"] += 1  # sheet 9: the popup appears again
                    pump["nag_t"] = t
        now = self.wall()
        if abs((now - self.last_wall) - dt) > 60:  # the clock was set: re-plan, do not fire a missed shift end
            self.next_shift = next_shift_end(now, self.rules["shift_ends"])
        self.last_wall = now
        if now >= self.next_shift:
            self.next_shift = next_shift_end(now, self.rules["shift_ends"])
            if self.operator and self.cycle:
                self.shift_due = True
                self.log("Shift ended during a cycle: log out by hand")
            elif self.operator:
                self.logout("logged out at shift end", t)
        if self.off_since is not None:
            self._measure_off(t, now)
        if t - self.saved_t >= 10 and (self.off_since is None or self.clock_ok()):
            self.saved_t = t
            self.store.put("heartbeat", now)
            self._save()

    def _measure_off(self, t: float, now: float) -> None:
        """Sheet 8: how long the device was off = clock at start - last heartbeat before it went off."""
        if self.clock_ok():
            started = now - (t - self.start_t)
            seconds = round(started - self.off_since) if self.off_since and started > self.off_since else -1
        elif t - self.start_t > 600:
            seconds = -1  # no network time after 10 minutes: say "unknown"
        else:
            return
        self.off_since = None
        self.store.put("pending_off", {"s": seconds, "at": self.store.get("pending_off", {}).get("at")})
        if "device_off" in self.requests:
            self.requests["device_off"]["s"] = seconds
        self.log("Device was off for " + (f"{seconds // 60} min {seconds % 60} s" if seconds >= 0 else "an unknown time"))

    # ── commands from the phone ──────────────────────────────────────────────
    def can_start(self, need_pump: bool = True) -> tuple[bool, str]:
        """need_pump=False when the latched Start relay is what turns the machine (pump input) on."""
        if need_pump and not self.pump_on:
            return False, "The pump is off"
        if not self.auto_on:
            return False, "The machine is in manual mode"
        if self.clamped:
            return False, "A part is clamped: the machine is already in a cycle"
        if self.pieces >= self.target:
            return False, "Target reached. Reset the count or raise the target"
        return True, ""

    def set_target(self, value) -> tuple[bool, str]:
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_TARGET:
            return False, f"Target must be 1 to {MAX_TARGET}"
        self.target = value
        self._save()
        self.log(f"Target set to {value}")
        return True, f"Target set to {value}"

    def reset(self) -> tuple[bool, str]:
        if self.cycle:
            return False, "Wait until the part is unclamped"
        self._zero()
        self.home_wait = None
        self._save()
        self.log("Count reset")
        return True, "Count reset"

    # ── status (short keys: one Bluetooth notification, under 512 bytes) ────
    def state(self, t: float) -> str:
        if not self.pump_on:
            return OFF
        if not self.auto_on:
            return PAUSED
        if self.cycle:
            return IDLE if t - self.activity_t >= self.rules["pause_s"] else RUNNING
        if not self.operator:
            return READY
        return HELD_UP if t - self.wait_t > self.rules["load_s"] else LOADING

    def request(self, t: float):
        for kind in KINDS:
            if kind in self.requests:
                r = self.requests[kind]
                return {"k": kind, "s": self._seconds(r, t), "n": r["n"]}
        return None

    def status(self, t: float) -> dict:
        active = self.run_s + self.idle_s
        return {
            "st": self.state(t), "on": self.operator,
            "cl": self.clamped, "pu": self.pump_on, "md": "A" if self.auto_on else "M",
            "pc": self.pieces, "sp": self.shift_pieces, "tg": self.target,
            "op": sum(self.ops.values()), "oc": self.ops, "ir": self.interrupted,
            "ct": round(t - self.cycle["t"]) if self.cycle else 0,
            "cg": round(t - self.gap_t) if self.gap_t is not None and not self.cycle else 0,
            "lc": round(self.last_cycle, 1),
            "ac": round(self.total_cycle / self.cycles_timed, 1) if self.cycles_timed else 0,
            "lg": round(self.last_load),
            "rt": int(self.run_s), "it": int(self.idle_s),
            "ut": round(100 * self.run_s / active) if active else 0,
            "rq": self.request(t), "rn": len(self.requests), "sh": self.shift_due,
        }
