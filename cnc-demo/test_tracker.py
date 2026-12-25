"""Tests for the logic-reference rules (IOTDevice/cnc-iot-logic-reference.pdf), one or more per sheet.

Run: python3 -m unittest -v   (in this folder; needs no Pi, no GPIO, no Bluetooth)
"""
import json
import os
import tempfile
import unittest
from datetime import datetime

from inputs import CYCLE, LOAD_SECONDS, SimInputs
from store import Store
from tracker import HELD_UP, IDLE, LOADING, OFF, PAUSED, READY, RUNNING, Tracker

ROLES = ["pump", "auto", "clamp", "home", "cut", "punch", "stamp", "hole_a", "hole_b", "start"]
AT_REST = {"pump": True, "auto": True, "home": True}


class Rig:
    """A tracker with a fake clock. run() moves time on and ticks once a second."""

    def __init__(self, store=None, roles=ROLES, levels=AT_REST, boot="boot-1", wall=None, config=None, clock_ok=None):
        self.t = 1000.0
        self.w = wall if wall is not None else datetime(2026, 12, 22, 10, 0, 0).timestamp()
        self.store = store or Store(":memory:")
        self.tr = Tracker(config or {"target": 50}, self.store, roles, dict(levels), self.t,
                          wall=lambda: self.w, boot_id=boot, clock_ok=clock_ok or (lambda: True))

    def run(self, seconds):
        whole, rest = divmod(seconds, 1)
        for _ in range(int(whole)):
            self.t += 1
            self.w += 1
            self.tr.tick(self.t)
        self.t += rest
        self.w += rest
        self.tr.tick(self.t)

    def edge(self, role, active, after=0.0):
        self.run(after)
        self.tr.edge(role, active, self.t)

    def pulse(self, role, after=0.5):
        self.edge(role, True, after)
        self.edge(role, False, 0.2)

    def part(self, ops=("cut",), work=5.0, home_after=2.0):
        """Clamp, do the operations within `work` seconds, unclamp, reach home `home_after` later."""
        self.edge("clamp", True)
        self.edge("home", False, 0.2)
        for op in ops:
            self.pulse(op, after=(work - 0.2) / len(ops) - 0.2)
        self.edge("clamp", False, 0.0)
        if home_after is not None:
            self.edge("home", True, home_after)

    def rows(self, table):
        return self.store.db.execute(f"SELECT * FROM {table}").fetchall()


class CycleTest(unittest.TestCase):
    def test_sheet1_2_part_counts_and_cycle_includes_travel_home(self):
        r = Rig()
        r.part(ops=("hole_a", "stamp", "cut"), work=5.0, home_after=2.0)
        self.assertEqual((r.tr.pieces, r.tr.ops), (1, {"hole_a": 1, "stamp": 1, "cut": 1}))
        self.assertAlmostEqual(r.tr.last_cycle, 7.0, delta=0.3)

    def test_sheet2_part_too_small_for_home_adds_flat_10s(self):
        r = Rig()
        r.part(work=5.0, home_after=None)
        self.assertEqual(r.tr.cycles_timed, 0)  # still waiting for home
        r.edge("clamp", True, after=3)          # next part clamped before home
        self.assertAlmostEqual(r.tr.last_cycle, 15.0, delta=0.3)

    def test_sheet2_no_home_signal_wired_uses_flat_10s(self):
        r = Rig(roles=[x for x in ROLES if x != "home"], levels={"pump": True, "auto": True})
        r.edge("clamp", True)
        r.pulse("punch", after=2)
        r.edge("clamp", False, 2.8)
        self.assertAlmostEqual(r.tr.last_cycle, 15.0, delta=0.3)

    def test_sheet3_clamp_without_operation_is_not_counted(self):
        r = Rig()
        r.edge("clamp", True)
        r.edge("clamp", False, 4)
        self.assertEqual((r.tr.pieces, r.tr.interrupted), (0, 0))
        self.assertEqual(r.rows("cycles")[-1][5:], (0, "no operation"))

    def test_sheet5_load_gap_is_unclamp_to_next_clamp(self):
        r = Rig()
        r.part(home_after=2)
        r.edge("clamp", True, after=30)
        self.assertAlmostEqual(r.tr.last_load, 32, delta=0.5)


class ReasonTest(unittest.TestCase):
    def logged_in(self, **kw):
        r = Rig(**kw)
        r.tr.login("ravi", r.t)
        return r

    def test_sheet4_idle_90s_mid_cycle_asks_for_reason(self):
        r = self.logged_in()
        r.edge("clamp", True)
        r.pulse("cut")
        r.run(89)
        self.assertEqual((r.tr.state(r.t), r.tr.request(r.t)), (RUNNING, None))
        r.run(5)
        self.assertEqual(r.tr.state(r.t), IDLE)
        self.assertEqual(r.tr.request(r.t)["k"], "pause")
        r.pulse("stamp", after=10)             # work goes on; the paused time is fixed
        self.assertEqual(r.tr.state(r.t), RUNNING)
        r.run(30)
        self.assertAlmostEqual(r.tr.request(r.t)["s"], 104, delta=1)
        self.assertEqual(r.tr.answer("pause", 0, r.t), (True, "Reason saved"))
        self.assertIsNone(r.tr.request(r.t))
        self.assertEqual(r.rows("reasons")[0][1:4], ("pause", "Tool change", 104))

    def test_sheet6_load_over_180s_is_held_up(self):
        r = self.logged_in()
        r.part()
        r.run(178)
        self.assertEqual(r.tr.state(r.t), LOADING)
        r.run(5)
        self.assertEqual((r.tr.state(r.t), r.tr.request(r.t)["k"]), (HELD_UP, "load"))
        r.edge("clamp", True, after=20)
        self.assertEqual(r.tr.state(r.t), RUNNING)
        self.assertTrue(r.tr.answer("load", 1, r.t)[0])
        r.edge("clamp", False, 5)               # clamp only, still the same rules
        self.assertIsNone(r.tr.request(r.t))

    def test_no_popups_without_an_operator(self):
        r = Rig()
        r.part()
        r.run(400)
        self.assertEqual((r.tr.state(r.t), r.tr.requests), (READY, {}))

    def test_sheet9_pump_off_is_off_and_asks_again_every_90s(self):
        r = self.logged_in()
        r.edge("clamp", True)
        r.pulse("cut")
        r.edge("pump", False, 2)
        self.assertEqual(r.tr.state(r.t), OFF)
        self.assertEqual((r.tr.interrupted, r.tr.ops["cut"]), (1, 1))  # sheet 10: ops kept
        self.assertEqual(r.tr.request(r.t)["n"], 1)
        r.run(91)
        self.assertEqual(r.tr.request(r.t)["n"], 2)
        r.edge("pump", True, 30)
        self.assertIsNotNone(r.tr.cycle)        # sheet 10: still clamped, a fresh cycle begins
        r.edge("clamp", False, 3)
        self.assertEqual(r.tr.pieces, 0)        # the fresh cycle had no operation
        self.assertEqual(r.tr.request(r.t)["k"], "pump")  # still owed, until answered
        self.assertTrue(r.tr.answer("pump", 2, r.t)[0])

    def test_latched_stop_from_the_app_asks_no_pump_reason(self):
        r = Rig(levels=dict(AT_REST, pump=False))
        r.tr.pump_quiet = True                 # latched relays: off until the app's Start
        r.tr.login("ravi", r.t)
        r.run(200)
        self.assertEqual((r.tr.state(r.t), r.tr.request(r.t)), (OFF, None))
        self.assertTrue(r.tr.can_start(need_pump=False)[0])
        self.assertIn("pump", r.tr.can_start()[1])
        r.edge("pump", True, 0.1)              # Start pressed: DO4 on, the pump input follows
        self.assertFalse(r.tr.pump_quiet)
        r.tr.pump_quiet = True                 # Stop pressed
        r.edge("pump", False, 5)
        r.run(200)
        self.assertEqual(r.tr.request(r.t), None)

    def test_pump_dropping_out_while_latched_on_still_asks(self):
        r = Rig(levels=dict(AT_REST, pump=False))
        r.tr.pump_quiet = True
        r.tr.login("ravi", r.t)
        r.edge("pump", True, 1)                # on, from Start or by hand: the quiet flag is cleared
        r.edge("pump", False, 5)               # not from the app's Stop
        self.assertEqual(r.tr.request(r.t)["k"], "pump")

    def test_sheet11_manual_mode_is_paused_and_not_tracked(self):
        r = self.logged_in()
        r.edge("clamp", True)
        r.pulse("cut")
        r.edge("auto", False, 1)
        self.assertEqual((r.tr.state(r.t), r.tr.interrupted), (PAUSED, 1))
        r.pulse("cut", after=1)                 # jogging in manual is not counted
        r.run(400)
        self.assertEqual((r.tr.ops["cut"], r.tr.requests), (1, {}))
        r.edge("auto", True, 1)
        self.assertEqual(r.tr.state(r.t), RUNNING)

    def test_sheet10_logout_mid_cycle_interrupts_and_starts_fresh(self):
        r = self.logged_in()
        r.edge("clamp", True)
        r.pulse("cut")
        r.tr.logout("logged out", r.t)
        self.assertEqual((r.tr.interrupted, r.tr.ops["cut"]), (1, 1))
        self.assertIsNotNone(r.tr.cycle)
        r.pulse("stamp")
        r.edge("clamp", False, 1)
        self.assertEqual(r.tr.pieces, 1)

    def test_bad_answers_are_refused(self):
        r = self.logged_in()
        self.assertFalse(r.tr.answer("pause", 0, r.t)[0])
        r.edge("pump", False)
        r.run(1)
        for kind, choice in [("pump", 99), ("pump", -1), ("pump", True), ("pump", "1"), (None, 0), ("nope", 0)]:
            self.assertFalse(r.tr.answer(kind, choice, r.t)[0], (kind, choice))
        self.assertTrue(r.tr.answer("pump", 0, r.t)[0])


class ShiftTest(unittest.TestCase):
    def rig(self):
        r = Rig(wall=datetime(2026, 12, 22, 14, 29, 50).timestamp())
        r.tr.login("ravi", r.t)
        return r

    def test_sheet7_auto_logout_at_shift_end(self):
        r = self.rig()
        r.run(15)
        self.assertEqual(r.tr.operator, "")
        self.assertEqual(r.rows("sessions")[0][4], "logged out at shift end")

    def test_sheet7_no_auto_logout_while_a_cycle_runs(self):
        r = self.rig()
        r.edge("clamp", True)
        r.run(15)
        self.assertEqual((r.tr.operator, r.tr.shift_due), ("ravi", True))
        r.run(3600)
        self.assertEqual(r.tr.operator, "ravi")  # the operator logs out by hand


class RestartTest(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "cnc.db")

    def test_sheet8_10_power_cut_asks_why_and_keeps_counts(self):
        r = Rig(store=Store(self.path))
        r.tr.login("ravi", r.t)
        r.part()
        r.edge("clamp", True, after=5)
        r.pulse("cut")
        r.run(12)                                  # a heartbeat is saved
        off_at = r.w
        r.store.close()

        r2 = Rig(store=Store(self.path), boot="boot-2", wall=off_at + 600, levels=AT_REST)
        r2.run(1)
        self.assertEqual((r2.tr.pieces, r2.tr.interrupted, r2.tr.ops["cut"]), (1, 1, 2))
        self.assertEqual(r2.tr.operator, "")       # the login screen comes first
        self.assertEqual(r2.tr.request(r2.t)["k"], "device_off")
        self.assertAlmostEqual(r2.tr.request(r2.t)["s"], 600, delta=12)
        self.assertEqual(r2.rows("sessions")[0][4], "device off")
        r2.tr.login("ravi", r2.t)
        self.assertTrue(r2.tr.answer("device_off", 0, r2.t)[0])
        r2.store.close()

        r3 = Rig(store=Store(self.path), boot="boot-2")   # service restart, same boot
        self.assertIsNone(r3.tr.request(r3.t))

    def test_off_time_is_measured_once_the_clock_is_set(self):
        r = Rig(store=Store(self.path))
        r.run(12)
        off_at = r.w
        r.store.close()
        synced = [False]
        # Without a battery clock the box starts with the time it was switched off at.
        r2 = Rig(store=Store(self.path), boot="boot-2", wall=off_at + 5, clock_ok=lambda: synced[0])
        r2.run(30)
        self.assertEqual(r2.tr.request(r2.t)["s"], -1)       # not known yet
        r2.w += 3600                                          # network time arrives: it was off for an hour
        synced[0] = True
        r2.run(1)
        self.assertAlmostEqual(r2.tr.request(r2.t)["s"], 3600 + 5, delta=3)
        self.assertEqual(r2.tr.operator, "")

    def test_clock_jump_does_not_fire_a_shift_end(self):
        r = Rig(wall=datetime(2026, 12, 22, 21, 0, 0).timestamp())
        r.tr.login("ravi", r.t)
        r.w = datetime(2026, 12, 23, 8, 0, 0).timestamp()     # clock set after boot, past 22:00
        r.run(1)
        self.assertEqual(r.tr.operator, "ravi")

    def test_device_off_question_waits_for_an_answer_across_restarts(self):
        Rig(store=Store(self.path), boot="a").store.close()
        Rig(store=Store(self.path), boot="b").store.close()
        r = Rig(store=Store(self.path), boot="b")
        self.assertEqual(r.tr.request(r.t)["k"], "device_off")


class CommandTest(unittest.TestCase):
    def test_start_is_refused_when_unsafe(self):
        r = Rig(config={"target": 1})
        self.assertTrue(r.tr.can_start()[0])
        r.edge("pump", False)
        self.assertIn("pump", r.tr.can_start()[1])
        r.edge("pump", True)
        r.edge("auto", False)
        self.assertIn("manual", r.tr.can_start()[1])
        r.edge("auto", True)
        r.edge("clamp", True)
        self.assertIn("clamped", r.tr.can_start()[1])
        r.pulse("cut")
        r.edge("clamp", False)
        self.assertIn("Target", r.tr.can_start()[1])

    def test_target_and_reset(self):
        r = Rig()
        for value in (0, 10000, "5", True, None):
            self.assertFalse(r.tr.set_target(value)[0], value)
        self.assertTrue(r.tr.set_target(5)[0])
        r.edge("clamp", True)
        self.assertFalse(r.tr.reset()[0])
        r.pulse("cut")
        r.edge("clamp", False)
        self.assertTrue(r.tr.reset()[0])
        self.assertEqual((r.tr.pieces, r.tr.ops, r.tr.target), (0, {}, 5))

    def test_status_fits_one_notification(self):
        r = Rig()
        r.tr.login("a-long-operator-name", r.t)
        for op in ("cut", "punch", "stamp", "hole_a", "hole_b"):
            for _ in range(3):
                r.pulse(op)
        r.edge("pump", False)
        r.run(100000)
        size = len(json.dumps(r.tr.status(r.t), separators=(",", ":")))
        self.assertLess(size, 450)


class SimTest(unittest.TestCase):
    def test_simulator_makes_parts_until_stopped(self):
        rig = Rig(levels={})
        sim = SimInputs({}, lambda role, on, t: rig.tr.edge(role, on, t), log=lambda *a: None)
        rig.tr = Tracker({"target": 50}, rig.store, sim.roles(), sim.levels(), rig.t, wall=lambda: rig.w)
        rig.tr.login("ravi", rig.t)
        sim.start(rig.t)
        cycle_s = sum(d for d, _, _ in CYCLE)
        for _ in range(int(3 * (cycle_s + LOAD_SECONDS)) * 10 + 5):
            rig.t += 0.1
            sim.tick(rig.t)
            rig.tr.tick(rig.t)
        sim.stop()
        for _ in range(200):
            rig.t += 0.1
            sim.tick(rig.t)
        self.assertEqual(rig.tr.pieces, 3)
        self.assertEqual(rig.tr.ops, {"hole_a": 3, "hole_b": 3, "stamp": 3, "cut": 3})
        self.assertAlmostEqual(rig.tr.last_cycle, cycle_s, delta=0.3)
        self.assertTrue(sim.toggle("pump", rig.t)[0])
        self.assertEqual(rig.tr.state(rig.t), OFF)

    def test_simulator_hold_gives_the_pause_popup(self):
        rig = Rig(levels={})
        sim = SimInputs({}, lambda role, on, t: rig.tr.edge(role, on, t), log=lambda *a: None)
        rig.tr = Tracker({"target": 50}, rig.store, sim.roles(), sim.levels(), rig.t, wall=lambda: rig.w)
        rig.tr.login("ravi", rig.t)
        sim.start(rig.t)

        def run(seconds):
            for _ in range(int(seconds * 10)):
                rig.t += 0.1
                sim.tick(rig.t)
                rig.tr.tick(rig.t)
        run(2)
        sim.toggle("hold", rig.t)
        run(95)
        self.assertEqual((rig.tr.state(rig.t), rig.tr.request(rig.t)["k"]), (IDLE, "pause"))
        sim.toggle("hold", rig.t)
        run(12)
        self.assertEqual(rig.tr.pieces, 1)


if __name__ == "__main__":
    unittest.main()
