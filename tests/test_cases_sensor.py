"""溫度 sensor（AC-29）。"""
from __future__ import annotations

import math
import unittest

from bmclab.cases import sensor
from bmclab.types import Outcome, Status
from tests.test_framework import Lab, raiser

PASS, FAIL, BLOCKED = Status.PASS, Status.FAIL, Status.BLOCKED
NAMES = ["sensor_temperature_normal", "sensor_temperature_warning",
         "sensor_temperature_critical", "sensor_temperature_recover"]


class SensorLab(Lab):
    """假 sensor：溫度設定後經過 lag 秒才反映；初始值 0 度（Health 為 OK）。"""

    def __init__(self):
        super().__init__()
        self.lag = 0.7
        self.sets = [(-1e9, 0.0)]
        self.readable_at = 0.0
        self.health_of = lambda c: "Critical" if c >= 55 else ("Warning" if c >= 54 else "OK")
        self.reading_of = lambda c: float(math.floor(c))
        orig = self.board.set_temperature

        def set_temperature(c):
            self.sets.append((self.clock.now(), c))
            orig(c)
        self.board.set_temperature = set_temperature
        self.redfish.routes[sensor.SENSOR_PATH] = self._sensor

    def effective(self):
        now = self.clock.now()
        return [c for t, c in self.sets if t <= now - self.lag][-1]

    def _sensor(self, method, path, body, auth):
        if self.clock.now() - self.t0 < self.readable_at:
            return 404, {}
        c = self.effective()
        return 200, {"Reading": self.reading_of(c), "Status": {"Health": self.health_of(c)}}

    def go(self):
        return self.run(sensor.SCENARIO)


class SensorTests(unittest.TestCase):
    def test_declaration(self):
        self.assertEqual([t[0] for t in sensor.SCENARIO.tests], NAMES)
        self.assertEqual(sensor.SCENARIOS, [sensor.SCENARIO])
        self.assertIsNone(sensor.SCENARIO.start_state)
        self.assertTrue(all(t[2] == "AC-29" for t in sensor.SCENARIO.tests))

    def test_all_pass_and_restored(self):
        lab = SensorLab()
        res = lab.go()
        self.assertEqual([res[n].status for n in NAMES], [PASS] * 4, [r.reason for r in res.values()])
        self.assertEqual(lab.board.temperatures, [30.5, 54.5, 60.5, 30.5, 30.5])   # 最後一個是 defer 設回
        self.assertIn("Health=OK", res[NAMES[0]].evidence[0])

    def test_normal_compares_reading_not_just_health(self):
        lab = SensorLab()
        lab.reading_of = lambda c: 0.0       # 一直讀 0 度，Health 是 OK
        res = lab.go()
        self.assertEqual(res[NAMES[0]].status, FAIL)
        self.assertIn("Reading=0.0", res[NAMES[0]].actual)
        self.assertEqual([res[n].status for n in NAMES[1:]], [PASS] * 3)   # 其他段獨立判定

    def test_reading_tolerance_boundary(self):
        for off, want in ((2.0, PASS), (2.5, FAIL)):
            with self.subTest(off):
                lab = SensorLab()
                lab.reading_of = lambda c: 30.5 + off if c == 30.5 else c
                self.assertEqual(lab.go()[NAMES[0]].status, want)

    def test_each_segment_independent(self):
        lab = SensorLab()
        lab.health_of = lambda c: "OK" if c < 55 else "Critical"   # 沒有 Warning
        res = lab.go()
        self.assertEqual([res[n].status for n in NAMES], [PASS, FAIL, PASS, PASS])
        self.assertIn("Health=OK", res[NAMES[1]].actual)
        self.assertEqual(lab.board.temperatures[-1], 30.5)

    def test_critical_and_recover_failures(self):
        lab = SensorLab()
        lab.health_of = lambda c: "Warning" if c >= 54 else "OK"
        res = lab.go()
        self.assertEqual(res[NAMES[2]].status, FAIL)
        lab = SensorLab()
        lab.health_of = lambda c: "OK" if c == 0 else "Warning"   # 降溫後仍是 Warning
        res = lab.go()
        self.assertEqual(res[NAMES[3]].status, FAIL)
        self.assertIn("Warning", res[NAMES[3]].actual)

    def test_15_second_limit(self):
        for lag, want in ((14.0, PASS), (16.0, FAIL)):
            with self.subTest(lag):
                lab = SensorLab()
                lab.lag = lag
                res = lab.go()
                self.assertEqual(res[NAMES[1]].status, want)

    def test_not_readable_fails_normal_blocks_rest_and_restores(self):
        lab = SensorLab()
        lab.readable_at = 1e9
        res = lab.go()
        self.assertEqual([res[n].status for n in NAMES], [FAIL, BLOCKED, BLOCKED, BLOCKED])
        self.assertIn("讀不到", res[NAMES[0]].reason)
        self.assertEqual(lab.board.temperatures, [30.5])

    def test_readable_after_delay_still_passes(self):
        lab = SensorLab()
        lab.readable_at = 20.0
        res = lab.go()
        self.assertEqual([res[n].status for n in NAMES], [PASS] * 4)

    def test_bmc_lost_blocks_and_restores(self):
        lab = SensorLab()
        lab.lag = 12.0
        lab.na(0.5)
        res = lab.go()
        self.assertEqual(res[NAMES[3]].status, BLOCKED)
        self.assertEqual(lab.board.temperatures[-1], 30.5)

    def test_tool_error_restores(self):
        lab = SensorLab()
        lab.board.fail("set_temperature", RuntimeError("壞了"), times=1)
        res = lab.go()
        self.assertEqual(res[NAMES[0]].status, FAIL)
        self.assertIn("工具錯誤", res[NAMES[0]].reason)
        self.assertEqual(lab.board.temperatures[-1], 30.5)

    def test_ctrl_c_restores_temperature(self):
        lab = SensorLab()
        lab.lag = 12.0
        lab.clock.after(20, raiser(KeyboardInterrupt()))
        res = lab.go()
        self.assertEqual(lab.outcome, Outcome.INTERRUPTED)
        self.assertEqual(lab.board.temperatures[-1], 30.5)
        self.assertIn(54.5, lab.board.temperatures)   # 中斷時溫度確實被改過
        self.assertEqual(lab.board.temperature, 30.5)
        self.assertIn(res[NAMES[3]].status, (BLOCKED,))

    def test_board_lost_still_restores(self):
        lab = SensorLab()
        lab.lag = 12.0
        lab.clock.after(5, lab.board.die)
        res = lab.go()
        self.assertEqual(res[NAMES[3]].status, BLOCKED)
        self.assertEqual(lab.board.temperatures[-1], 30.5)


if __name__ == "__main__":
    unittest.main()
