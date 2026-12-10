"""輪詢、時間窗、失聯、真的 RoundSource（AC-13、14、17、23）。"""
from __future__ import annotations

import threading
import time
import unittest

from bmclab.poller import (
    LiveRoundSource, Poller, PollThread, bmc_na, classify_round, compute_windows, next_delay,
)
from bmclab.types import Round, State, TransportError, WindowKind
from tests.fakes import FakeBoard, FakeClock, FakeIpmi, FakeRedfish, FakeRoundSource, RoundSpec

On, Off, Tr, NA = State.On, State.Off, State.Transition, State.NA
SYS = "/redfish/v1/Systems/system"


def rnd(t, ipmi=On, redfish=On, power=On):
    return Round(int(t * 2), t, t + 0.3, ipmi, redfish, power, power)


class WindowTests(unittest.TestCase):
    def test_classify_round(self):
        for values, want in [
            ((On, On, On), None), ((Off, Off, Off), None),
            ((On, Off, On), WindowKind.MISMATCH), ((Tr, Tr, NA), WindowKind.MISMATCH),
            ((NA, On, Off), WindowKind.MISMATCH), ((NA, On, On), WindowKind.NO_DATA),
            ((NA, NA, Off), WindowKind.NO_DATA),
        ]:
            with self.subTest(values):
                self.assertIs(classify_round(rnd(0, *values)), want)

    def test_pwrok_pin_is_not_one_of_three(self):
        self.assertIsNone(classify_round(Round(0, 0, 1, On, On, On, Off)))

    def test_mismatch_window_spans_na_rounds(self):
        rs = [rnd(0), rnd(0.5, On, Off, Off), rnd(1, NA, Off, Off), rnd(1.5, On, Off, Off),
              rnd(2, Off, Off, Off), rnd(2.5, Off, Off, Off)]
        [w] = compute_windows(rs)
        self.assertEqual((w.kind, w.start, w.end, len(w.samples)), (WindowKind.MISMATCH, 0.5, 2, 3))

    def test_na_only_window_is_no_data(self):
        [w] = compute_windows([rnd(0), rnd(0.5, NA), rnd(1, On, NA), rnd(1.5)])
        self.assertEqual((w.kind, w.start, w.end), (WindowKind.NO_DATA, 0.5, 1.5))

    def test_unfinished_window(self):
        rs = [rnd(0), rnd(0.5, Tr)]
        self.assertEqual(compute_windows(rs)[0].end, 0.8)
        self.assertEqual(compute_windows(rs, 3.0)[0].end, 3.0)

    def test_poller_windows_are_cut_by_time(self):
        clock = FakeClock(0)
        src = FakeRoundSource(clock, lambda seq, now: RoundSpec(
            On, Off if now in (1.0, 1.5) else NA if now == 2.0 else On))
        poller = Poller(src, clock)
        clock.every(0.5, poller.step)
        clock.sleep(4)
        self.assertEqual([(w.start, w.end) for w in poller.windows()], [(1.0, 2.5)])
        a, b = poller.windows(0, 1.5), poller.windows(1.5, 4)
        self.assertEqual([(w.start, w.end) for w in a + b], [(1.0, 1.5), (1.5, 2.5)])
        [c] = poller.windows(2.0, 4)
        self.assertIs(c.kind, WindowKind.NO_DATA)


class LostTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock(0)
        self.spec = RoundSpec()
        self.poller = Poller(FakeRoundSource(self.clock, lambda seq, now: self.spec), self.clock)
        self.clock.every(0.5, self.poller.step)

    def test_lost_after_ten_seconds_of_either_source(self):
        for spec, name in [(RoundSpec(ipmi=NA), "IPMI"), (RoundSpec(redfish=NA), "Redfish")]:
            with self.subTest(name):
                self.spec = RoundSpec()
                self.clock.sleep(1)
                self.spec = spec
                self.clock.sleep(10)          # 第一輪 NA 在 0.5 秒後，才過了 9.5 秒
                self.assertFalse(self.poller.lost())
                self.clock.sleep(0.5)
                self.assertTrue(self.poller.lost())
                self.assertEqual(self.poller.lost_sources(), [name])
                self.spec = RoundSpec()
                self.clock.sleep(0.5)
                self.assertFalse(self.poller.lost())

    def test_one_good_round_restarts_the_count(self):
        self.spec = RoundSpec(ipmi=NA)
        self.clock.sleep(8)
        self.spec = RoundSpec()
        self.clock.sleep(0.5)
        self.spec = RoundSpec(ipmi=NA)
        self.clock.sleep(8)
        self.assertFalse(self.poller.lost())

    def test_alternating_sources_are_not_lost(self):
        for _ in range(20):
            self.spec = RoundSpec(ipmi=NA)
            self.clock.sleep(1)
            self.spec = RoundSpec(redfish=NA)
            self.clock.sleep(1)
        self.assertFalse(self.poller.lost())

    def test_expected_outage_disables_lost_and_restarts_count(self):
        self.spec = RoundSpec(ipmi=NA, redfish=NA)
        self.clock.sleep(11)
        self.assertTrue(self.poller.lost())
        with self.poller.expected_outage():
            self.assertTrue(self.poller.outage_expected)
            self.assertFalse(self.poller.lost())
            self.clock.sleep(60)
            self.assertFalse(self.poller.lost())
        self.assertFalse(self.poller.outage_expected)
        self.assertFalse(self.poller.lost())
        self.clock.sleep(10)
        self.assertFalse(self.poller.lost())
        self.clock.sleep(0.5)
        self.assertTrue(self.poller.lost())

    def test_round_in_flight_when_outage_ends_is_not_counted(self):
        clock = FakeClock(100)
        outer = self

        class Source:
            def read(self, seq):
                if seq == 0:
                    outer.cm.__exit__(None, None, None)
                    return rnd(99.0, NA, NA)   # 在離開前就開始的輪次
                return rnd(99.5 + seq, NA, NA)
        poller = Poller(Source(), clock)
        self.cm = poller.expected_outage()
        self.cm.__enter__()
        for _ in range(11):
            poller.step()       # seq 1～10：100.5～109.5，只有 9 秒
        self.assertFalse(poller.lost())
        poller.step()           # 110.5，滿 10 秒
        self.assertTrue(poller.lost())

    def test_expected_outage_reenabled_after_exception_and_ctrl_c(self):
        for exc in (RuntimeError, KeyboardInterrupt):
            with self.assertRaises(exc):
                with self.poller.expected_outage():
                    raise exc()
            self.assertFalse(self.poller.outage_expected)

    def test_step_error_clears_pending(self):
        class Bad:
            def read(self, seq):
                raise ValueError("x")
        poller = Poller(Bad(), FakeClock())
        with self.assertRaises(ValueError):
            poller.step()
        self.assertIsNone(poller.pending_start())

    def test_rounds_since_is_exclusive(self):
        self.clock.sleep(2)
        self.assertEqual([r.start for r in self.poller.rounds_since(1.0)], [1.5, 2.0])


class ThreadTests(unittest.TestCase):
    def test_next_delay_keeps_at_least_one_round_per_second(self):
        self.assertAlmostEqual(next_delay(10.0, 10.3), 0.2)
        self.assertEqual(next_delay(10.0, 10.9), 0.0)

    def test_defaults_give_at_least_one_round_per_second(self):
        """AC-13：每 0.5 秒開始一輪、單輪上限 0.9 秒。兩輪的間隔最多是兩者中較大的，要小於 1 秒。"""
        idle = Poller(FakeRoundSource(FakeClock()))
        ipmi, redfish = FakeIpmi(power=On), FakeRedfish({SYS: (200, {"PowerState": "On"})})
        source = LiveRoundSource(ipmi, redfish, FakeBoard(FakeClock(), power=On))
        self.assertEqual((PollThread(idle)._interval, source.limit), (0.5, 0.9))
        for took in (0.0, 0.3, source.limit):
            self.assertLess(took + next_delay(0.0, took), 1.0)
        source.read(0)   # 預設上限真的用在請求上
        self.assertEqual(ipmi.calls_of("power_status"), [("power_status", 0.9)])
        self.assertEqual(redfish.calls_of("get"), [("get", SYS, 0.9, None)])

    def test_thread_runs_and_stops(self):
        done = threading.Event()

        class Source:
            def read(self, seq):
                if seq >= 3:
                    done.set()
                return rnd(float(seq))
        poller = Poller(Source())
        thread = PollThread(poller, interval=0.001)
        self.assertTrue(thread._thread.daemon)
        thread.start()
        while not done.wait(0):            # 主執行緒同時一直讀
            poller.rounds(), poller.latest(), poller.lost(), poller.windows()
        self.assertTrue(thread.stop())
        seqs = [r.seq for r in poller.rounds()]
        self.assertGreaterEqual(len(seqs), 4)

    def test_stop_interrupts_waiting_and_gives_up_on_stuck_round(self):
        stepped = threading.Event()
        poller = Poller(FakeRoundSource(FakeClock()))
        thread = PollThread(poller, interval=3600)
        poller.step = stepped.set
        thread.start()
        stepped.wait(2)
        self.assertTrue(thread.stop())

        release, entered = threading.Event(), threading.Event()
        stuck = Poller(FakeRoundSource(FakeClock()))
        stuck.step = lambda: (entered.set(), release.wait(5))
        thread = PollThread(stuck)
        thread.start()
        entered.wait(2)
        self.assertFalse(thread.stop(timeout=0.01))
        release.set()
        self.assertTrue(thread.stop())

    def test_stop_without_start(self):
        self.assertTrue(PollThread(Poller(FakeRoundSource(FakeClock()))).stop())

    def test_step_exception_is_reported(self):
        class Bad:
            def read(self, seq):
                raise ValueError("boom")
        poller = Poller(Bad())
        thread = PollThread(poller)
        thread.start()
        thread._thread.join(2)
        self.assertIn("boom", poller.error)


class Gate:
    """可以卡住的假 IPMI。"""

    def __init__(self):
        self.calls = 0
        self.release = threading.Event()
        self.value = On

    def power_status(self, timeout):
        self.calls += 1
        self.release.wait(5)
        return self.value


class LiveSourceTests(unittest.TestCase):
    def make(self, ipmi, redfish=None, *, limit=5.0, board=None):
        redfish = redfish or FakeRedfish({SYS: (200, {"PowerState": "On"})})
        return LiveRoundSource(ipmi, redfish, board or FakeBoard(FakeClock(), power=On), limit=limit)

    def test_normal_round(self):
        r = self.make(FakeIpmi(power=On)).read(7)
        self.assertEqual((r.seq, r.ipmi, r.redfish, r.power, r.pwrok), (7, On, On, On, On))
        self.assertEqual(r.raw, {"ipmi": "On", "redfish": "On", "power": "On", "pwrok": "On"})
        self.assertGreaterEqual(r.end, r.start)

    def test_each_value_comes_from_its_own_source(self):
        """四個值輪流只有一個是 On，拿錯來源就會對不上。"""
        for side in ("ipmi", "redfish", "power", "pwrok"):
            with self.subTest(side):
                want = {k: On if k == side else Off for k in ("ipmi", "redfish", "power", "pwrok")}
                board = FakeBoard(FakeClock(), power=want["power"])
                board._pwrok = want["pwrok"] is On
                redfish = FakeRedfish({SYS: (200, {"PowerState": str(want["redfish"])})})
                r = self.make(FakeIpmi(power=want["ipmi"]), redfish, board=board).read(0)
                self.assertEqual({k: getattr(r, k) for k in want}, want)
                self.assertEqual(r.raw, {k: str(v) for k, v in want.items()})

    def test_sources_are_queried_in_parallel(self):
        barrier = threading.Barrier(2, timeout=3)
        ipmi = FakeIpmi(power=lambda: (barrier.wait(), On)[1])
        redfish = FakeRedfish({SYS: lambda *a: (barrier.wait(), (200, {"PowerState": "On"}))[1]})
        r = self.make(ipmi, redfish).read(0)
        self.assertFalse(bmc_na(r))

    def test_redfish_values(self):
        for route, want in [
            ((200, {"PowerState": "Off"}), Off), ((200, {"PowerState": "PoweringOn"}), Tr),
            ((200, {"PowerState": "PoweringOff"}), Tr), ((200, {"PowerState": "Weird"}), NA),
            ((200, {}), NA), ((200, None), NA), ((503, {"PowerState": "On"}), NA),
        ]:
            with self.subTest(route):
                r = self.make(FakeIpmi(power=On), FakeRedfish({SYS: route})).read(0)
                self.assertIs(r.redfish, want)
                self.assertEqual(r.raw["redfish"], "" if want is NA else route[1]["PowerState"])

    def test_errors_become_na_with_reason(self):
        for exc in (TransportError("連不上"), ValueError("壞掉")):
            ipmi = FakeIpmi(power=On)
            ipmi.fail("power_status", exc)
            src = self.make(ipmi)
            self.assertIs(src.read(0).ipmi, NA)
            self.assertIn(str(exc), src.last_errors["ipmi"])
            self.assertIs(src.read(1).ipmi, On)

    def test_dead_board_is_na(self):
        board = FakeBoard(FakeClock(), power=On, alive=False)
        r = self.make(FakeIpmi(power=On), board=board).read(0)
        self.assertEqual((r.ipmi, r.power, r.pwrok), (On, NA, NA))

    def test_request_timeout_is_the_round_limit(self):
        ipmi, redfish = FakeIpmi(power=On), FakeRedfish({SYS: (200, {"PowerState": "On"})})
        self.make(ipmi, redfish, limit=0.9).read(0)
        self.assertEqual(ipmi.calls_of("power_status"), [("power_status", 0.9)])
        self.assertEqual(redfish.calls_of("get"), [("get", SYS, 0.9, None)])

    def test_stuck_source_does_not_delay_rounds_or_resend(self):
        ipmi = Gate()
        self.addCleanup(ipmi.release.set)
        src = self.make(ipmi, limit=0.05)
        t = time.monotonic()
        r = src.read(0)
        self.assertIs(r.ipmi, NA)
        self.assertLess(time.monotonic() - t, 1.0)
        src.limit = 5.0   # 前一個請求沒回來：只等 Redfish，不送新的，不會等到上限
        t = time.monotonic()
        for seq in (1, 2, 3):
            r = src.read(seq)
            self.assertEqual((r.ipmi, r.redfish), (NA, On))
        self.assertLess(time.monotonic() - t, 2.0)
        self.assertEqual(ipmi.calls, 1)

    def test_late_value_is_dropped(self):
        ipmi = Gate()
        self.addCleanup(ipmi.release.set)
        ipmi.value = Off
        src = None

        def redfish_get(*a):
            if len(redfish.calls_of("get")) == 2:    # 第二輪進行中，第一輪的 IPMI 才回來
                ipmi.release.set()
                end = time.monotonic() + 3
                while src.busy("ipmi") and time.monotonic() < end:
                    time.sleep(0.001)
            return 200, {"PowerState": "On"}
        redfish = FakeRedfish({SYS: redfish_get})
        src = self.make(ipmi, redfish, limit=0.05)
        self.assertIs(src.read(0).ipmi, NA)
        src.limit = 5.0
        r = src.read(1)
        self.assertEqual((r.ipmi, r.redfish), (NA, On))   # 遲到的 Off 不可以算進第二輪
        self.assertFalse(src.busy("ipmi"))
        ipmi.value = On
        self.assertIs(src.read(2).ipmi, On)

    def test_workers_are_daemon_and_no_thread_pool(self):
        before = set(threading.enumerate())
        self.make(FakeIpmi(power=On))
        new = set(threading.enumerate()) - before
        self.assertEqual(len(new), 2)
        self.assertTrue(all(t.daemon for t in new))


if __name__ == "__main__":
    unittest.main()
