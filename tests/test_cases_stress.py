"""壓力回歸（AC-21）。"""
from __future__ import annotations

import unittest

from bmclab.cases import stress
from bmclab.framework import RESET_PATH, Params
from bmclab.types import Outcome, State, Status, TransportError
from tests.test_cases_power import CaseLab
from tests.test_framework import raiser

On, Off = State.On, State.Off
NAME = "stress_power_cycle"


def run(lab, cycles=5):
    res = lab.run(stress.SCENARIO, params=Params(cycles=cycles))[NAME]
    return res, lab.runner.data.cycles


class StressTests(unittest.TestCase):
    def test_declaration(self):
        [s] = stress.SCENARIOS
        self.assertEqual([t[0] for t in s.tests], [NAME])
        self.assertEqual(s.tests[0][2], "AC-21")
        self.assertEqual(s.start_state, On)

    def test_default_5_cycles_pass_with_stats(self):
        lab = CaseLab(On)
        r, cycles = run(lab)
        self.assertEqual(r.status, Status.PASS, r.reason)
        self.assertEqual([c.index for c in cycles], [1, 2, 3, 4, 5])
        self.assertTrue(all(c.ok and c.total_s > 0 for c in cycles))
        self.assertEqual(r.extra["ok"], 5)
        self.assertTrue(any("成功 5/5" in e and "最短" in e and "平均" in e and "最長" in e for e in r.evidence))

    def test_cycles_param_controls_count(self):
        for n in (1, 3):
            with self.subTest(n):
                lab = CaseLab(On)
                r, cycles = run(lab, n)
                self.assertEqual((r.status, len(cycles)), (Status.PASS, n))
                self.assertEqual(len(lab.redfish.calls_of("post")), n)

    def test_sends_redfish_power_cycle_only(self):
        lab = CaseLab(On)
        run(lab, 2)
        self.assertEqual([c[1:3] for c in lab.redfish.calls], [(RESET_PATH, {"ResetType": "PowerCycle"})] * 2)
        self.assertEqual(lab.ipmi.calls_of("chassis"), [])

    def test_cycle_spans_for_every_cycle_including_failed(self):
        lab = CaseLab(On)
        lab.cycle_modes = ["ok", "stuck", "ok"]
        r, cycles = run(lab, 3)
        spans = r.extra["cycle_spans"]
        self.assertEqual(sorted(spans), [1, 2, 3])
        prev_end = None
        for i, (s, e) in spans.items():
            self.assertGreater(e, s)
            if prev_end is not None:
                self.assertGreaterEqual(s, prev_end)
            prev_end = e
        self.assertAlmostEqual(spans[2][1] - spans[2][0], cycles[1].total_s, delta=0.5)   # 失敗那次也有
        self.assertFalse(cycles[1].ok)
        self.assertTrue(lab.t0 < spans[1][0])

    def test_failure_then_back_to_on_and_continue(self):
        for mode in ("stuck", "off_only", "on_after:35"):
            with self.subTest(mode):
                lab = CaseLab(On)
                lab.cycle_modes = ["ok", mode]
                r, cycles = run(lab, 4)
                self.assertEqual(r.status, Status.FAIL)
                self.assertEqual([c.ok for c in cycles], [True, False, True, True])
                self.assertEqual(len(cycles), 4)    # 失敗後仍做完指定次數
                self.assertIn("第 2 次", r.reason)
                self.assertIn("成功 3 次", r.reason)
                self.assertEqual(r.actual, "成功 3/4 次")
                self.assertEqual(lab.board._power, On)

    def test_failed_cycle_reason_names_segment(self):
        lab = CaseLab(On)
        lab.cycle_modes = ["stuck"]
        r, cycles = run(lab, 2)
        self.assertIn("第 1 段", cycles[0].reason)
        self.assertIn("第 1 段", r.reason)

    def test_cannot_return_to_on_stops_and_reports(self):
        lab = CaseLab(On)
        lab.cycle_modes = ["off_only"]
        lab.actions["On"] = lambda: None   # 帶不回 On
        r, cycles = run(lab, 4)
        self.assertEqual(r.status, Status.FAIL)
        self.assertEqual(len(cycles), 1)
        self.assertIn("帶不回 On", r.reason)
        self.assertIn("剩下 3 次", r.reason)

    def test_every_cycle_rejected(self):
        lab = CaseLab(On)
        lab.reset_code = 403
        r, cycles = run(lab, 3)
        self.assertEqual(r.status, Status.FAIL)
        self.assertEqual([c.ok for c in cycles], [False] * 3)
        self.assertIn("HTTP 403", r.reason)

    def test_no_reply_with_healthy_polling_is_failed_cycle(self):
        lab = CaseLab(On)
        lab.redfish.fail("post", TransportError("逾時"), times=1)
        r, cycles = run(lab, 2)
        self.assertEqual([c.ok for c in cycles], [False, True])
        self.assertIn("沒有回應", cycles[0].reason)

    def test_bmc_lost_blocks_and_keeps_partial_cycles(self):
        lab = CaseLab(On)
        lab.na(40.0)
        r, cycles = run(lab, 10)
        self.assertEqual(r.status, Status.BLOCKED)
        self.assertGreaterEqual(len(cycles), 1)
        self.assertTrue(cycles[0].ok)

    def test_ctrl_c_keeps_partial_cycles(self):
        lab = CaseLab(On)
        lab.clock.after(30, raiser(KeyboardInterrupt()))
        r, cycles = run(lab, 10)
        self.assertEqual(lab.outcome, Outcome.INTERRUPTED)
        self.assertEqual(r.status, Status.BLOCKED)
        self.assertTrue(0 < len(cycles) < 10)


if __name__ == "__main__":
    unittest.main()
