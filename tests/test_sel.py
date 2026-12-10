"""AC-15 的 CPU 告警扣除（純函式）。"""
from __future__ import annotations

import json
import unittest

from bmclab.sel import broken_alerts, has_real_event, is_cpu_alert, match_cpu_alerts
from bmclab.types import JournalEntry, SelEntry

T = 1790082782
CPU = "/xyz/openbmc_project/metric/bmc/cpu/kernel"


def sel(rid, ts=T, sensor_type=0x12, num=0x01, event=0x6f, data=b"\x02\x00\x00"):
    return SelEntry(rid, ts, sensor_type, num, event, data)


def alert_text(metric=CPU, key="xyz.openbmc_project.Metric.Threshold.AboveUpperCritical"):
    return "health-monitor: OPENBMC_MESSAGE_ID=" + json.dumps({key: {"METRIC_NAME": metric}})


def entry(message, created=T):
    return JournalEntry(f"id-{created}-{len(message)}", created, message)


def alert(created=T, **kw):
    return entry(alert_text(**kw), created)


BROKEN = 'health-monitor: OPENBMC_MESSAGE_ID={"xyz.openbmc_project.Metric.Threshold.'


class CpuAlertTests(unittest.TestCase):
    def test_which_journal_entries_count(self):
        normal = "xyz.openbmc_project.Metric.Threshold.AssertReturnToNormal"
        for message, want in (
            (alert_text(), True),
            (alert_text(key=normal), True),
            ("x " + alert_text(), False),                               # 不是開頭
            (alert_text(key="xyz.openbmc_project.Other.Thing"), False),
            (alert_text(metric="/xyz/openbmc_project/metric/bmc/memory/available"), False),
            (alert_text(metric="/xyz/openbmc_project/metric/bmc/storage/rw"), False),
            ("ASSERT: Health Metric CPU crossed critical threshold", False),
            (BROKEN, False),
            ("health-monitor: OPENBMC_MESSAGE_ID=[1]", False),
            ('health-monitor: OPENBMC_MESSAGE_ID={"xyz.openbmc_project.Metric.Threshold.X": 1}', False),
            ('health-monitor: OPENBMC_MESSAGE_ID={"xyz.openbmc_project.Metric.Threshold.X": {}}', False),
        ):
            with self.subTest(message):
                self.assertIs(is_cpu_alert(entry(message)), want)

    def test_metric_name_must_be_under_threshold_key(self):
        body = {"xyz.openbmc_project.Metric.Threshold.X": {"METRIC_NAME": "/other"},
                "note": {"METRIC_NAME": CPU}}
        self.assertFalse(is_cpu_alert(entry("health-monitor: OPENBMC_MESSAGE_ID=" + json.dumps(body))))

    def test_broken_alerts(self):
        bad = entry(BROKEN)
        self.assertEqual(broken_alerts([alert(), entry("other {"), bad]), [bad])


class DeductTests(unittest.TestCase):
    def real(self, new, journal, baseline=()):
        return has_real_event(list(baseline), new, journal)

    def test_no_new_sel(self):
        self.assertFalse(self.real([], []))
        self.assertFalse(self.real([], [alert()]))   # 有告警但 SEL 還沒出現，不扣任何東西

    def test_new_sel_without_alert_is_real(self):
        self.assertTrue(self.real([sel(1)], []))

    def test_same_second_is_deducted(self):
        s, a = sel(1), alert(T + 0.9)
        self.assertEqual(match_cpu_alerts([], [s], [a]), [(s, a)])
        self.assertFalse(self.real([s], [a]))

    def test_two_sel_one_alert_keeps_one(self):
        new = [sel(1), sel(2)]
        self.assertEqual(len(match_cpu_alerts([], new, [alert()])), 1)
        self.assertTrue(self.real(new, [alert()]))

    def test_assert_line_is_not_a_second_alert(self):
        self.assertTrue(self.real([sel(1), sel(2)], [
            alert(), entry("ASSERT: Health Metric CPU crossed critical threshold")]))

    def test_time_difference(self):
        for diff, want in ((-2, True), (-1, False), (0, False), (1, False), (2, True)):
            with self.subTest(diff):
                self.assertIs(self.real([sel(1, T + diff)], [alert()]), want)

    def test_fraction_is_floored_before_compare(self):
        self.assertTrue(self.real([sel(1, T)], [alert(T + 2.0)]))
        self.assertFalse(self.real([sel(1, T)], [alert(T + 1.99)]))   # 取整秒後差 1 秒

    def test_same_second_first_then_one_second(self):
        near, same = sel(1, T - 1), sel(2, T)
        self.assertEqual([p[0] for p in match_cpu_alerts([], [near, same], [alert(T)])], [same])
        # 各配各的，不會互搶
        self.assertFalse(self.real([near, same], [alert(T), alert(T - 1)]))

    def test_old_alert_goes_to_its_own_old_sel(self):
        self.assertTrue(self.real([sel(2, T + 1)], [alert(T)], baseline=[sel(1, T)]))
        self.assertTrue(self.real([sel(2, T)], [alert(T)], baseline=[sel(1, T)]))

    def test_old_alert_whose_sel_appears_late(self):
        self.assertFalse(self.real([sel(2, T)], [alert(T)], baseline=[sel(1, T - 60)]))

    def test_other_content_is_never_deducted(self):
        for kw in (dict(sensor_type=0x01), dict(num=0x02), dict(event=0xef), dict(data=b"\x02\x00\x01")):
            with self.subTest(kw):
                self.assertTrue(self.real([sel(1, **kw)], [alert()]))

    def test_memory_and_broken_alert_do_not_deduct(self):
        self.assertTrue(self.real([sel(1)], [
            alert(metric="/xyz/openbmc_project/metric/bmc/memory/available"), entry(BROKEN)]))

    def test_order_does_not_matter(self):
        new = [sel(1, T + 2), sel(2, T)]              # 時間和編號順序相反
        alerts = [alert(T + 1), alert(T + 3)]
        for n in (new, new[::-1]):
            for j in (alerts, alerts[::-1]):
                self.assertEqual(len(match_cpu_alerts([], n, j)), 2)

    def test_inputs_are_not_modified(self):
        base, new, journal = [sel(1)], [sel(2)], [alert()]
        match_cpu_alerts(base, new, journal)
        self.assertEqual((len(base), len(new), len(journal)), (1, 1, 1))


if __name__ == "__main__":
    unittest.main()
