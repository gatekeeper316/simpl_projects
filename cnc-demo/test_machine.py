import unittest
from machine import LOAD_SECONDS, LOADING, PAUSED, PHASES, RUNNING, STOPPED, Machine

CYCLE = sum(s for _, s in PHASES)


def run(m, seconds, dt=0.2):
    for _ in range(round(seconds / dt)):
        m.tick(dt)


class MachineTest(unittest.TestCase):
    def setUp(self):
        self.m = Machine(target=3)

    def test_full_cycle_counts_one_piece(self):
        self.assertTrue(self.m.command("start")[0])
        run(self.m, CYCLE + 0.4)
        self.assertEqual((self.m.state, self.m.pieces, self.m.ops), (LOADING, 1, 3))
        self.assertAlmostEqual(self.m.last_cycle, CYCLE, delta=0.3)

    def test_stop_mid_cycle_keeps_ops_but_not_piece(self):
        self.m.command("start")
        run(self.m, 5)  # past CLAMP and PUNCH
        self.assertTrue(self.m.command("stop")[0])
        self.assertEqual((self.m.pieces, self.m.ops, self.m.interrupted), (0, 1, 1))

    def test_stop_while_travelling_home_keeps_piece(self):
        self.m.command("start")
        run(self.m, CYCLE - 1)
        self.m.command("stop")
        self.assertEqual((self.m.pieces, self.m.interrupted), (1, 0))

    def test_auto_repeats_until_target(self):
        self.m.command("start")
        run(self.m, 3 * (CYCLE + LOAD_SECONDS) + 5)
        self.assertEqual((self.m.state, self.m.pieces), (STOPPED, 3))
        self.assertFalse(self.m.command("start")[0])
        self.assertTrue(self.m.command("reset")[0])
        self.assertTrue(self.m.command("start")[0])

    def test_manual_waits_for_next(self):
        self.m.command("auto", False)
        self.m.command("start")
        self.assertFalse(self.m.command("next")[0])
        run(self.m, CYCLE + 60)
        self.assertEqual((self.m.state, self.m.pieces), (LOADING, 1))
        self.assertTrue(self.m.command("next")[0])
        self.assertEqual(self.m.state, RUNNING)

    def test_pause_freezes_cycle(self):
        self.m.command("start")
        run(self.m, 3)
        self.m.command("pause")
        before = self.m.cycle_t
        run(self.m, 30)
        self.assertEqual((self.m.state, self.m.cycle_t), (PAUSED, before))
        self.assertFalse(self.m.command("reset")[0])
        self.assertTrue(self.m.command("resume")[0])

    def test_link_lost_finishes_cycle_then_holds(self):
        self.m.command("start")
        run(self.m, 3)
        self.m.link_lost()
        run(self.m, 120)
        self.assertEqual((self.m.state, self.m.pieces), (LOADING, 1))
        self.assertTrue(self.m.command("next")[0])

    def test_bad_input_is_refused(self):
        for cmd, value in [("nope", None), (None, None), (5, None), ("target", 0), ("target", "9"), ("target", True), ("auto", 1)]:
            self.assertFalse(self.m.command(cmd, value)[0], (cmd, value))


if __name__ == "__main__":
    unittest.main()
