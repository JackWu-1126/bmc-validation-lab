"""情境執行器、等待判定、已知發現（AC-14、22、23、27）。不開執行緒，用 FakeClock。"""
from __future__ import annotations

import unittest

from bmclab.framework import (
    RESET_PATH, Params, Progress, Runner, Scenario, ScenarioError, WaitTimeout,
)
from bmclab.poller import Poller
from bmclab.types import (
    BmcLost, CheckBlocked, CheckFailed, JournalRotated, KnownFinding, Outcome, ReadError,
    State, Status, TransportError, WindowKind, exit_code,
)
from tests.fakes import (
    FakeBoard, FakeClock, FakeIpmi, FakeJournalReader, FakeRedactor, FakeRedfish,
    FakeRoundSource, RoundSpec,
)

On, Off, Tr, NA = State.On, State.Off, State.Transition, State.NA
PASS, FAIL, KNOWN, BLOCKED, OBSERVE = (
    Status.PASS, Status.FAIL, Status.KNOWN, Status.BLOCKED, Status.OBSERVE)
KF = KnownFinding("KF-1", "t1", "found")


class ExactClock(FakeClock):
    """每次 sleep 都停在整齊的小數上，不累積浮點誤差，時間才能精確比對。"""

    def sleep(self, s):
        super().sleep(round(self._now + s, 6) - self._now)


class Lab:
    """假 BMC。輪詢預設跟著模擬器的實際電源；na(start, end) 讓一段時間拿不到值。"""

    def __init__(self, power=On):
        self.clock = ExactClock(1000.0)
        self.t0 = self.clock.now()
        self.board = FakeBoard(self.clock, power=power)
        self.ipmi = FakeIpmi()
        self.redfish = FakeRedfish({RESET_PATH: self._reset})
        self.reset_code = 204
        self.override = None          # fn(現在是第幾秒) -> dict，覆寫這一輪的值
        self.na_spans = []
        self.poller = Poller(FakeRoundSource(self.clock, self._round), self.clock)
        self.clock.every(0.5, self.poller.step)
        self.runner = None
        self.log = []

    @property
    def t(self):
        return round(self.clock.now() - self.t0, 3)

    def _reset(self, method, path, body, auth):
        if body["ResetType"] == "On":
            self.board.simulate_power_on()
        else:
            self.board.simulate_power_off("forced")
        return self.reset_code, {}

    def _round(self, seq, now):
        p = self.board._power
        spec = dict(ipmi=p, redfish=p, power=p, pwrok=p)
        t = now - self.t0
        if self.override:
            spec.update(self.override(t) or {})
        for start, end, sources in self.na_spans:
            if start <= t < end:
                spec.update({s: NA for s in sources})
        return RoundSpec(**spec)

    def na(self, start, end=float("inf"), sources=("ipmi", "redfish")):
        self.na_spans.append((start, end, sources))

    def run(self, *scenarios, **kw):
        lab = self

        class Log(Progress):
            def test_started(self, name, title): lab.log.append(("start", name, title))
            def test_finished(self, r): lab.log.append(("end", r.name, r.status))
            def log(self, text): lab.log.append(("log", text))
        kw.setdefault("progress", Log())
        self.runner = Runner(scenarios, board=self.board, ipmi=self.ipmi, redfish=self.redfish,
                             journal=FakeJournalReader(), poller=self.poller, clock=self.clock, **kw)
        self.outcome = self.runner.run()
        return {r.name: r for r in self.runner.results}

    def statuses(self):
        return [r.status for r in self.runner.results]

    def exit(self):
        return exit_code(self.outcome, self.runner.results)


def sc(run, *names, start=None):
    names = names or ("t1",)
    return Scenario("s_" + names[0], [(n, f"說明 {n}", "AC-0") for n in names], start, run)


def check(name, body):
    def run(ctx):
        with ctx.check(name):
            body(ctx)
    return run


def ok(name):
    return sc(check(name, lambda ctx: None), name)


def raiser(exc):
    def fn(*_):
        raise exc
    return fn


class ConvergeTests(unittest.TestCase):
    """AC-14：等待判定。"""

    def wait_off(self, lab):
        return lab.run(sc(check("t1", lambda ctx: ctx.wait_power(Off))))["t1"]

    def test_converged_in_time_passes_with_window(self):
        lab = Lab()
        lab.override = lambda t: dict(ipmi=Off if t >= 4 else On, redfish=Off, power=Off)
        r = self.wait_off(lab)
        self.assertEqual((r.status, r.duration), (PASS, 4.0))
        [w] = lab.poller.windows(r.start, r.end)
        self.assertEqual((w.kind, w.length), (WindowKind.MISMATCH, 3.5))

    def test_timeout_fails_naming_side_and_value(self):
        lab = Lab()
        lab.override = lambda t: dict(ipmi=On, redfish=Off, power=Off)
        r = self.wait_off(lab)
        self.assertEqual((r.status, r.duration), (FAIL, 15.0))
        self.assertIn("IPMI=On", r.reason)
        self.assertIn("Redfish=Off", r.reason)
        self.assertIn("IPMI=On", r.actual)
        self.assertEqual(r.expected, "三方都是 Off")
        self.assertIsNone(r.finding)

    def test_ipmi_alone_not_reached_fails(self):
        self.assert_one_side_fails("ipmi", "IPMI=On、Redfish=Off、實際電源=Off")

    def test_redfish_alone_not_reached_fails(self):
        self.assert_one_side_fails("redfish", "IPMI=Off、Redfish=On、實際電源=Off")

    def test_actual_power_alone_not_reached_fails(self):
        """IPMI 和 Redfish 都說 Off，但主機其實還開著。"""
        self.assert_one_side_fails("power", "IPMI=Off、Redfish=Off、實際電源=On")

    def assert_one_side_fails(self, side, text):
        lab = Lab()
        lab.override = lambda t: {**dict(ipmi=Off, redfish=Off, power=Off), side: On}
        r = self.wait_off(lab)
        self.assertEqual((r.status, r.duration), (FAIL, 15.0))
        self.assertIn(text, r.reason)
        self.assertEqual(r.actual, text)

    def test_transition_and_na_are_not_converged(self):
        for value in (Tr, NA):
            with self.subTest(value):
                lab = Lab(Off)
                lab.override = lambda t: dict(redfish=value) if t < 5 else None
                self.assertEqual(self.wait_off(lab).duration, 5.0)

    def test_stays_in_transition_fails(self):
        lab = Lab(Off)
        lab.override = lambda t: dict(redfish=Tr)
        r = self.wait_off(lab)
        self.assertIs(r.status, FAIL)
        self.assertIn("Redfish=Transition", r.reason)

    def test_round_at_deadline_counts_and_after_does_not(self):
        for at, want in ((15.0, PASS), (15.5, FAIL)):
            with self.subTest(at):
                lab = Lab()
                lab.override = lambda t: dict(ipmi=Off, redfish=Off, power=Off) if t >= at else None
                self.assertIs(self.wait_off(lab).status, want)

    def test_only_rounds_after_since_count(self):
        lab = Lab()   # 一開始就三方 On，要等到送出之後的新輪次

        def run(ctx):
            ctx.clock.sleep(2)          # 2.0 秒時剛查過一輪
            with ctx.check("t1"):
                r = ctx.wait_power(On)
                ctx._seen = r.start - lab.t0
                self.assertEqual(ctx._seen, 2.5)
        self.assertIs(lab.run(sc(run))["t1"].status, PASS)

    def test_no_round_at_all_fails(self):
        lab = Lab()
        lab.poller.step = lambda: None
        for task in lab.clock._tasks:
            task.cancel()
        r = self.wait_off(lab)
        self.assertIs(r.status, FAIL)
        self.assertIn("沒有任何一輪", r.reason)

    def test_wait_until_events_window(self):
        lab = Lab()
        lab.clock.after(1, lab.board.simulate_reset)     # 1 秒 reset，4 秒 POST 完成

        def run(ctx):
            t = ctx.clock.now()
            ctx.clock.sleep(2)                            # 模擬指令花 2 秒
            with ctx.check("t1"):
                kinds = ctx.wait_until(
                    lambda v: len(v.events) == 2 and [str(e.kind) for e in v.events], 15, events_from=t)
                self.assertEqual(kinds, ["reset_pulse", "post_complete"])
            with ctx.check("t2"):
                ctx.clock.sleep(1)
                ctx.wait_until(lambda v: v.events, 5)     # 沒有新的事件
        lab.run(sc(run, "t1", "t2"))
        self.assertEqual(lab.statuses(), [PASS, FAIL])

    def test_deadline_can_be_absolute(self):
        lab = Lab()

        def run(ctx):
            with ctx.check("t1"):
                ctx.wait_power(Off, deadline=ctx.clock.now() + 3)
            with ctx.check("t2"):
                ctx.wait_until(lambda v: False)
        r = lab.run(sc(run, "t1", "t2"))
        self.assertEqual(r["t1"].duration, 3.0)
        self.assertIn("工具錯誤", r["t2"].reason)

    def test_round_in_flight_at_deadline_is_awaited(self):
        # 14.8 秒開始、15.6 秒才回來的一輪，是期限前開始的，要算
        lab = Lab()
        real = lab.poller.latest

        def after_start():
            lab.poller._pending = lab.clock.now()

        def finish():
            start = lab.poller._pending
            lab.poller._pending = None
            lab.poller._rounds.append(
                type(real())(999, start, lab.clock.now(), Off, Off, Off, Off))
        for task in lab.clock._tasks:
            task.cancel()
        lab.clock.after(14.0, lab.poller.step)
        lab.clock.after(14.8, after_start)
        lab.clock.after(15.6, finish)
        r = self.wait_off(lab)
        self.assertIs(r.status, PASS)
        self.assertAlmostEqual(r.duration, 15.6, places=1)

    def test_round_returning_between_check_and_expiry_is_seen(self):
        # 看完條件之後、判逾時之前，最後一輪剛好回來
        lab = Lab()
        original = lab.poller.pending_start
        done = []

        def pending():
            if lab.t >= 15 and not done:
                done.append(1)
                last = lab.poller._rounds.pop()
                lab.poller._rounds.append(
                    type(last)(last.seq, last.start, last.end, Off, Off, Off, Off))
            return original()
        lab.poller.pending_start = pending
        self.assertIs(self.wait_off(lab).status, PASS)

    def test_wait_read(self):
        lab = Lab()
        times = []

        def read():
            times.append(lab.t)
            if lab.t < 1:
                raise TransportError("x")
            return "值" if lab.t >= 2 else None
        seen = []
        lab.run(sc(check("t1", lambda ctx: seen.append(ctx.wait_read(read, 15)))))
        self.assertEqual((lab.statuses(), seen), ([PASS], ["值"]))
        self.assertEqual(times, [0, 0.5, 1.0, 1.5, 2.0])

    def test_wait_read_timeout_and_late_read(self):
        for exc in (None, TransportError("連不上")):
            lab = Lab()
            times = []

            def read():
                times.append(lab.t)
                if exc:
                    raise exc
            r = lab.run(sc(check("t1", lambda ctx: ctx.wait_read(read, 3, expected="POST 完成"))))["t1"]
            self.assertEqual((r.status, times[-1]), (FAIL, 3.0))
            self.assertIn("POST 完成", r.reason)
            self.assertEqual("指令沒有回應" in r.reason, exc is not None)

    def test_wait_read_not_called_after_deadline(self):
        lab = Lab()
        lab.na(2, 6)
        times = []
        r = lab.run(sc(check("t1", lambda ctx: ctx.wait_read(lambda: times.append(lab.t), 3))))["t1"]
        self.assertEqual((r.status, times[-1], r.duration), (FAIL, 3.0, 6.0))

    def test_wait_read_read_error_fails_at_once(self):
        lab = Lab()
        r = lab.run(sc(check("t1", lambda ctx: ctx.wait_read(raiser(ReadError("壞")), 15))))["t1"]
        self.assertEqual((r.status, r.duration), (FAIL, 0.0))


class LostTests(unittest.TestCase):
    """AC-23：失聯、逾時、恢復。"""

    def wait_off(self, lab, *more):
        return lab.run(sc(check("t1", lambda ctx: ctx.wait_power(Off)), "t1", "t1b"), *more)

    def test_outage_from_second_2_or_8_is_blocked(self):
        for start in (2, 8):
            for sources in (("ipmi",), ("redfish",), ("ipmi", "redfish")):
                with self.subTest(start=start, sources=sources):
                    lab = Lab()
                    lab.na(start, sources=sources)
                    r = self.wait_off(lab)
                    self.assertEqual(lab.statuses(), [BLOCKED, BLOCKED])
                    self.assertIn("失聯", r["t1"].reason)
                    self.assertEqual(r["t1"].end - lab.t0, start + 10)
                    self.assertEqual(lab.exit(), 1)

    def test_short_na_then_not_reached_is_fail(self):
        lab = Lab()
        lab.na(13, 18)
        r = self.wait_off(lab)["t1"]
        self.assertEqual((r.status, r.duration), (FAIL, 18.0))

    def test_value_reached_after_deadline_during_deferral_is_still_fail(self):
        lab = Lab()
        lab.na(13, 18)
        lab.override = lambda t: dict(ipmi=Off, redfish=Off, power=Off) if t >= 16 else None
        self.assertIs(self.wait_off(lab)["t1"].status, FAIL)

    def test_board_state_after_deadline_does_not_count(self):
        lab = Lab()
        lab.na(13, 18)
        lab.clock.after(16, lab.board.simulate_power_off)
        lab.run(sc(check("t1", lambda ctx: ctx.wait_until(
            lambda v: v.board.power is Off or v.events, 15))))
        self.assertEqual(lab.statuses(), [FAIL])

    def test_alternating_na_does_not_hang(self):
        lab = Lab()
        lab.override = lambda t: dict(ipmi=NA) if int(t) % 2 else dict(redfish=NA)
        r = self.wait_off(lab)["t1"]
        self.assertIs(r.status, BLOCKED)
        self.assertLess(r.duration, 30)

    def test_command_timeout_with_healthy_polling_is_fail(self):
        lab = Lab()
        lab.run(sc(check("t1", raiser(TransportError("12 秒逾時")))), ok("t2"))
        r = lab.runner.results[0]
        self.assertEqual(lab.statuses(), [FAIL, PASS])
        self.assertIn("指令沒有回應", r.reason)
        self.assertIsNone(r.finding)

    def test_command_error_at_outage_start_is_blocked(self):
        # 斷線瞬間的指令錯誤：最近一輪還是正常的，不可以馬上判失敗
        lab = Lab()
        lab.na(2)

        def body(ctx):
            ctx.clock.sleep(1.8)
            raise TransportError("連線被拒")
        lab.run(sc(check("t1", body)))
        self.assertEqual(lab.statuses(), [BLOCKED])

    def test_command_timeout_then_short_na_is_fail(self):
        lab = Lab()
        lab.na(0, 5)
        r = lab.run(sc(check("t1", raiser(TransportError("x")))))["t1"]
        self.assertEqual((r.status, r.duration), (FAIL, 5.0))

    def test_settle_with_alternating_na_does_not_hang(self):
        lab = Lab()
        lab.override = lambda t: dict(ipmi=NA) if int(t) % 2 else dict(redfish=NA)
        lab.run(sc(check("t1", raiser(TransportError("x")))))
        self.assertEqual(lab.statuses(), [BLOCKED])

    def test_transport_error_outside_check(self):
        for lost, want in ((False, [FAIL, BLOCKED, PASS]), (True, [BLOCKED] * 3)):
            lab = Lab()
            if lost:
                lab.na(0)
            lab.run(sc(raiser(TransportError("x")), "t1", "t2"), ok("t3"))
            self.assertEqual(lab.statuses(), want)

    def test_recovery_within_180_seconds_continues(self):
        lab = Lab()
        lab.na(1, 180)
        self.wait_off(lab, ok("t2"))
        self.assertEqual(lab.statuses(), [BLOCKED, BLOCKED, PASS])
        self.assertEqual(lab.t, 180.0)
        self.assertTrue(any("恢復" in x[1] for x in lab.log if x[0] == "log"))

    def test_no_recovery_blocks_everything(self):
        ran = []
        lab = Lab()
        lab.na(1)
        r = self.wait_off(lab, sc(ran.append, "t2"), ok("t3"))
        self.assertEqual((lab.statuses(), ran), ([BLOCKED] * 4, []))
        self.assertIn("180", r["t3"].reason)
        self.assertEqual(lab.t, 11 + 180)
        self.assertEqual((lab.outcome, lab.exit()), (Outcome.COMPLETED, 1))

    def test_recovery_needs_both_sources_in_the_same_round(self):
        lab = Lab()
        lab.override = lambda t: dict(ipmi=NA) if t < 60 else None
        lab.na(1, 90, ("redfish",))
        self.wait_off(lab, ok("t2"))
        self.assertEqual(lab.t, 90.0)

    def test_results_before_loss_are_kept(self):
        lab = Lab()
        lab.na(1)

        def run(ctx):
            with ctx.check("t1"):
                pass
            with ctx.check("t2"):
                ctx.sleep(60)
            with ctx.check("t3"):
                pass
        lab.run(sc(run, "t1", "t2", "t3"))
        self.assertEqual(lab.statuses(), [PASS, BLOCKED, BLOCKED])

    def test_lost_but_scenario_returned_normally_still_waits(self):
        lab = Lab()
        lab.na(1, 50)
        lab.run(sc(check("t1", lambda ctx: ctx.clock.sleep(20))), ok("t2"))
        self.assertEqual((lab.statuses(), lab.t), ([PASS, PASS], 50.0))

    def test_board_lost_midway_blocks_everything(self):
        lab = Lab()
        lab.clock.after(3, lambda: lab.board.die("QMP 斷線"))
        r = self.wait_off(lab, ok("t2"))
        self.assertEqual(lab.statuses(), [BLOCKED] * 3)
        for x in r.values():
            self.assertIn("QMP 斷線", x.reason)
        self.assertEqual((lab.t, lab.exit()), (3.0, 1))

    def test_board_lost_while_waiting_for_recovery(self):
        lab = Lab()
        lab.na(0)
        lab.clock.after(30, lambda: lab.board.die("沒了"))
        r = self.wait_off(lab, ok("t2"))
        self.assertIn("沒了", r["t2"].reason)
        self.assertEqual(lab.t, 30.0)

    def test_board_lost_wins_over_bmc_lost(self):
        lab = Lab()
        lab.na(0)

        def run(ctx):
            ctx.clock.sleep(20)
            lab.board.die("沒了")
            ctx.wait_power(Off)
        self.assertIn("沒了", lab.run(sc(run))["t1"].reason)

    def test_poller_thread_error_is_tool_error(self):
        lab = Lab()
        lab.poller.error = "輪詢執行緒出錯：boom"
        r = self.wait_off(lab)["t1"]
        self.assertIs(r.status, FAIL)
        self.assertIn("boom", r.reason)

    def test_expected_outage_deadline_is_final(self):
        # AC-17：停用失聯時，到期限就失敗，不管是不是 NA
        lab = Lab()
        lab.na(1)

        def run(ctx):
            with ctx.poller.expected_outage():
                with ctx.check("t1"):
                    ctx.wait_until(lambda v: False, 300)
            with ctx.check("t2"):
                ctx.wait_power(On)
        r = lab.run(sc(run, "t1", "t2"))
        self.assertEqual((r["t1"].status, r["t1"].duration), (FAIL, 300.0))
        self.assertIs(r["t2"].status, BLOCKED)
        self.assertAlmostEqual(r["t2"].end - lab.t0, 310.5, places=2)

    def test_expected_outage_command_timeout_is_immediate(self):
        lab = Lab()
        lab.na(0)

        def run(ctx):
            with ctx.poller.expected_outage(), ctx.check("t1"):
                raise TransportError("x")
        r = lab.run(sc(run))["t1"]
        self.assertEqual((r.status, r.duration), (FAIL, 0.0))

    def test_expected_outage_still_detects_board_lost(self):
        lab = Lab()
        lab.clock.after(5, lambda: lab.board.die("沒了"))

        def run(ctx):
            with ctx.poller.expected_outage(), ctx.check("t1"):
                ctx.wait_until(lambda v: False, 300)
        lab.run(sc(run))
        self.assertEqual((lab.statuses(), lab.t), ([BLOCKED], 5.0))

    def test_expected_outage_reenabled_after_bmclost_and_ctrl_c(self):
        for exc in (RuntimeError("x"), KeyboardInterrupt()):
            lab = Lab()

            def run(ctx):
                with ctx.poller.expected_outage():
                    raise exc
            lab.run(sc(run))
            self.assertFalse(lab.poller.outage_expected)


class StartStateTests(unittest.TestCase):
    def run_one(self, lab, state):
        seen = []

        def run(ctx):
            seen.append(lab.t)
            with ctx.check("t1"):
                pass
        return lab.run(sc(run, start=state))["t1"], seen

    def test_already_there_sends_nothing(self):
        lab = Lab(On)
        r, seen = self.run_one(lab, On)
        self.assertEqual((r.status, seen), (PASS, [0.5]))
        self.assertEqual(lab.redfish.calls, [])

    def test_powers_on_and_waits_for_post(self):
        lab = Lab(Off)
        _, seen = self.run_one(lab, On)
        self.assertEqual(seen, [3.0])     # POST 3 秒完成
        self.assertEqual(lab.redfish.calls, [("post", RESET_PATH, {"ResetType": "On"}, 8.0, None)])

    def test_powers_off_with_force_off(self):
        lab = Lab(On)
        _, seen = self.run_one(lab, Off)
        self.assertEqual(seen, [0.5])
        self.assertEqual(lab.redfish.calls[0][2], {"ResetType": "ForceOff"})

    def test_not_reached_in_30_seconds_is_blocked(self):
        lab = Lab(Off)
        lab.board.hold_post()
        r, seen = self.run_one(lab, On)
        self.assertEqual((r.status, seen, lab.t), (BLOCKED, [], 30.0))
        self.assertIn("起始狀態 On 帶不到", r.reason)
        self.assertIn("POST=未完成", r.reason)

    def test_pins_pressed_or_guard_is_not_ready(self):
        from dataclasses import replace
        for field in (dict(psout=False), dict(reset=False), dict(guard=True)):
            with self.subTest(field):
                lab = Lab(On)
                snap = lab.board.snapshot
                lab.board.snapshot = lambda: replace(snap(), **field)
                self.assertIs(self.run_one(lab, On)[0].status, BLOCKED)

    def test_three_sides_must_agree(self):
        lab = Lab(Off)
        lab.override = lambda t: dict(ipmi=On)
        r, _ = self.run_one(lab, Off)
        self.assertIs(r.status, BLOCKED)
        self.assertIn("IPMI=On", r.reason)

    def test_start_state_ipmi_alone_differs(self):
        self.assert_one_side_blocks("ipmi", "IPMI=On、Redfish=Off、實際電源=Off")

    def test_start_state_redfish_alone_differs(self):
        self.assert_one_side_blocks("redfish", "IPMI=Off、Redfish=On、實際電源=Off")

    def test_start_state_actual_power_alone_differs(self):
        self.assert_one_side_blocks("power", "IPMI=Off、Redfish=Off、實際電源=On")

    def assert_one_side_blocks(self, side, text):
        lab = Lab(Off)
        lab.override = lambda t: {side: On}
        r, seen = self.run_one(lab, Off)
        self.assertEqual((r.status, seen, lab.t), (BLOCKED, [], 30.0))
        self.assertIn(text, r.reason)

    def test_http_error_or_no_response_is_blocked(self):
        lab = Lab(Off)
        lab.reset_code = 500
        r, _ = self.run_one(lab, On)
        self.assertIn("500", r.reason)
        self.assertIs(r.status, BLOCKED)
        lab = Lab(Off)
        lab.redfish.fail("post", TransportError("逾時"))
        r, _ = self.run_one(lab, On)
        self.assertIs(r.status, BLOCKED)
        self.assertIn("沒有回應", r.reason)

    def test_bmc_lost_during_start_state(self):
        lab = Lab(Off)
        lab.na(0, 40)
        lab.run(sc(lambda ctx: None, "t1", start=On), ok("t2"))
        self.assertEqual((lab.statuses(), lab.t), ([BLOCKED, PASS], 40.0))
        self.assertIn("失聯", lab.runner.results[0].reason)

    def test_other_scenarios_continue(self):
        lab = Lab(Off)
        lab.board.hold_post()
        lab.run(sc(lambda ctx: None, "t1", "t2", start=On), ok("t3"))
        self.assertEqual(lab.statuses(), [BLOCKED, BLOCKED, PASS])


class LabelTests(unittest.TestCase):
    """check 之外送的指令要歸到哪個測項。"""

    def test_label_outside_check_then_restored(self):
        lab, seen = Lab(), []

        def run(ctx):
            def note():
                seen.append(lab.runner.current_test)
            note()
            with ctx.label("t2"):
                note()
                with ctx.check("t1"):   # check 優先
                    note()
                note()
            note()
            try:
                with ctx.label("t2"):
                    raise ValueError
            except ValueError:
                note()
            with ctx.check("t2"):
                pass
        lab.run(sc(run, "t1", "t2"))
        self.assertEqual(seen, ["", "t2", "t1", "t2", "", ""])

    def test_undeclared_name_is_tool_error(self):
        lab = Lab()

        def run(ctx):
            with ctx.label("other"):
                pass
        self.assertIn("工具錯誤", lab.run(sc(run))["t1"].reason)


class ResultTests(unittest.TestCase):
    """AC-22：每個測項剛好一個結果，失敗後繼續。"""

    def test_failure_continues_in_scenario_and_next(self):
        lab = Lab()

        def run(ctx):
            with ctx.check("t1") as c:
                c.evidence("證據")
                c.extra["k"] = 1
                raise CheckFailed("不對", finding="f", expected="甲", actual="乙")
            with ctx.check("t2"):
                pass
        r = lab.run(sc(run, "t1", "t2"), ok("t3"))
        self.assertEqual(lab.statuses(), [FAIL, PASS, PASS])
        x = r["t1"]
        self.assertEqual((x.reason, x.finding, x.expected, x.actual, x.evidence, x.extra, x.title, x.ac),
                         ("不對", "f", "甲", "乙", ("證據",), {"k": 1}, "說明 t1", "AC-0"))
        self.assertEqual((lab.outcome, lab.exit()), (Outcome.COMPLETED, 1))

    def test_all_pass_is_exit_0_and_observe_does_not_matter(self):
        lab = Lab()

        def run(ctx):
            ctx.sleep(10)
            ctx.observe("t2", "回 204，維持 Off", evidence=["a"])
        r = lab.run(ok("t1"), sc(run, "t2"))
        self.assertEqual((lab.statuses(), lab.exit()), ([PASS, OBSERVE], 0))
        self.assertEqual((r["t2"].reason, r["t2"].duration), ("回 204，維持 Off", 10.0))

    def test_block_and_passed(self):
        lab = Lab()
        seen = []

        def run(ctx):
            seen.append(ctx.passed("t1"))
            with ctx.check("t1"):
                raise CheckFailed("x")
            seen.append(ctx.passed("t1"))
            ctx.block("t2", "前一步失敗")
            with ctx.check("t3"):
                raise CheckBlocked("無法判斷")
            with ctx.check("t4"):
                pass
            seen.append(ctx.passed("t4"))
        r = lab.run(sc(run, "t1", "t2", "t3", "t4"))
        self.assertEqual(lab.statuses(), [FAIL, BLOCKED, BLOCKED, PASS])
        self.assertEqual((r["t2"].reason, r["t3"].reason, seen),
                         ("前一步失敗", "無法判斷", [False, False, True]))

    def test_program_error_fails_current_and_blocks_rest(self):
        lab = Lab()

        def run(ctx):
            with ctx.check("t1"):
                pass
            with ctx.check("t2") as c:
                c.evidence("先記的")
                ctx.clock.sleep(2)
                {}["沒有"]
        r = lab.run(sc(run, "t1", "t2", "t3"), ok("t4"))
        self.assertEqual(lab.statuses(), [PASS, FAIL, BLOCKED, PASS])
        self.assertIn("工具錯誤", r["t2"].reason)
        self.assertIsNone(r["t2"].finding)
        self.assertEqual(r["t2"].evidence[0], "先記的")
        self.assertIn("KeyError", r["t2"].evidence[-1])
        self.assertEqual(r["t2"].duration, 2.0)

    def test_program_error_outside_check_fails_first_missing(self):
        lab = Lab()
        lab.run(sc(raiser(ValueError("x")), "t1", "t2"))
        self.assertEqual(lab.statuses(), [FAIL, BLOCKED])

    def test_check_errors_outside_check(self):
        lab = Lab()
        r = lab.run(sc(raiser(CheckFailed("甲", finding="found")), "t1", "t2"),
                    sc(raiser(CheckBlocked("乙")), "t3"),
                    sc(raiser(ReadError("丙")), "t4"),
                    known_findings=[KF], sha_ok=True)
        self.assertEqual(lab.statuses(), [FAIL, BLOCKED, BLOCKED, FAIL])
        self.assertEqual([r["t1"].finding, r["t4"].finding], [None, None])

    def test_error_after_all_results_is_not_hidden(self):
        lab = Lab()

        def run(ctx):
            with ctx.check("t1"):
                pass
            raise ValueError("最後才錯")
        r = lab.run(sc(run))
        self.assertIs(r["t1"].status, FAIL)
        self.assertEqual(lab.exit(), 1)

    def test_missing_result_is_tool_error(self):
        lab = Lab()
        r = lab.run(sc(lambda ctx: None, "t1", "t2"))
        self.assertEqual(lab.statuses(), [FAIL, BLOCKED])
        self.assertIn("沒有記錄結果", r["t1"].reason)

    def test_duplicate_undeclared_and_nested_are_tool_errors(self):
        def dup(ctx):
            with ctx.check("t1"):
                pass
            with ctx.check("t1"):
                pass

        def dup_block(ctx):
            with ctx.check("t1"):
                ctx.block("t1", "x")

        def undeclared(ctx):
            with ctx.check("別的"):
                pass

        def nested(ctx):
            with ctx.check("t1"):
                with ctx.check("t2"):
                    pass
        for run in (dup, dup_block, undeclared, nested):
            with self.subTest(run.__name__):
                lab = Lab()
                r = lab.run(sc(run, "t1", "t2"))
                self.assertEqual(len(r), 2)
                self.assertEqual(lab.exit(), 1)
                self.assertTrue(any("ScenarioError" in x.reason for x in r.values()))

    def test_duplicate_declaration_rejected(self):
        with self.assertRaises(ScenarioError):
            Lab().run(ok("t1"), ok("t1"))

    def test_read_error_fails_without_finding(self):
        for exc in (ReadError("少 2 位元組"), JournalRotated("輪替")):
            lab = Lab()
            r = lab.run(sc(check("t1", raiser(exc))), known_findings=[KF], sha_ok=True)["t1"]
            self.assertEqual((r.status, r.finding), (FAIL, None))

    def test_every_test_has_exactly_one_result(self):
        # 各種結局混在一起
        lab = Lab()
        lab.na(40, 70)
        lab.run(ok("a"), sc(raiser(ValueError()), "b", "c"), sc(check("d", raiser(CheckFailed("x"))), "d"),
                sc(lambda ctx: ctx.sleep(60), "e", "f"), ok("g"))
        self.assertEqual([r.name for r in lab.runner.results], list("abcdefg"))
        ends = [x[1] for x in lab.log if x[0] == "end"]
        self.assertEqual(sorted(ends), list("abcdefg"))

    def test_check_start_override(self):
        lab = Lab()

        def run(ctx):
            t = ctx.clock.now()
            ctx.sleep(5)
            with ctx.check("t1", start=t):
                pass
        self.assertEqual(lab.run(sc(run))["t1"].duration, 5.0)

    def test_progress_start_and_result_for_every_test(self):
        lab = Lab()

        def run(ctx):
            with ctx.check("t1"):
                self.assertEqual(lab.runner.current_test, "t1")
                self.assertEqual(lab.log, [("start", "t1", "說明 t1")])
            self.assertEqual(lab.runner.current_test, "")
            ctx.block("t2", "x")
        lab.run(sc(run, "t1", "t2"))
        self.assertEqual(lab.log, [("start", "t1", "說明 t1"), ("end", "t1", PASS),
                                   ("start", "t2", "說明 t2"), ("end", "t2", BLOCKED)])

    def test_progress_error_does_not_matter(self):
        class Bad(Progress):
            test_started = test_finished = log = raiser(OSError("stdout 關了"))
        lab = Lab()
        lab.run(ok("t1"), progress=Bad())
        self.assertEqual(lab.statuses(), [PASS])

    def test_results_and_logs_are_redacted(self):
        lab = Lab()
        redactor = FakeRedactor()
        redactor.add("s3cret")

        def run(ctx):
            ctx.log("log s3cret")
            with ctx.check("t1") as c:
                c.evidence("e s3cret")
                c.extra["x"] = ["s3cret", {"y": "s3cret"}]
                raise CheckFailed("r s3cret", expected="s3cret", actual="s3cret")
        r = lab.run(sc(run), redactor=redactor)["t1"]
        self.assertNotIn("s3cret", repr(r) + repr(lab.log))
        self.assertIn("***", r.reason)

    def test_shared_params_and_data(self):
        lab = Lab()

        def run(ctx):
            with ctx.check("t1"):
                self.assertEqual(ctx.params.cycles, 20)
                ctx.data.bmc_reset_outage_s = 61.4
                ctx.data.cycles.append("x")
        lab.run(sc(run), params=Params(cycles=20, readonly_password="pw"))
        self.assertEqual((lab.statuses(), lab.runner.data.bmc_reset_outage_s, lab.runner.data.cycles),
                         ([PASS], 61.4, ["x"]))
        self.assertNotIn("pw", repr(lab.runner.params))

    def test_wait_timeout_is_check_failed(self):
        self.assertTrue(issubclass(WaitTimeout, CheckFailed))


class KnownFindingTests(unittest.TestCase):
    """AC-27 和已知發現的四個條件。"""

    def run_one(self, exc, name="t1", sha_ok=True):
        lab = Lab()
        r = lab.run(sc(check(name, raiser(exc) if exc else lambda ctx: None), name),
                    known_findings=[KF], sha_ok=sha_ok)[name]
        return r, lab.exit()

    def test_all_four_conditions(self):
        r, code = self.run_one(CheckFailed("x", finding="found"))
        self.assertEqual((r.status, r.kf, r.finding, code), (KNOWN, "KF-1", "found", 3))

    def test_sha_mismatch_is_plain_failure(self):
        r, code = self.run_one(CheckFailed("x", finding="found"), sha_ok=False)
        self.assertEqual((r.status, r.kf, code), (FAIL, None, 1))

    def test_failure_without_finding_is_plain_failure(self):
        r, code = self.run_one(CheckFailed("x"))
        self.assertEqual((r.status, r.kf, code), (FAIL, None, 1))

    def test_other_finding_is_plain_failure(self):
        r, code = self.run_one(CheckFailed("x", finding="other"))
        self.assertEqual((r.status, code), (FAIL, 1))

    def test_other_test_is_plain_failure(self):
        r, code = self.run_one(CheckFailed("x", finding="found"), name="t9")
        self.assertEqual((r.status, code), (FAIL, 1))

    def test_pass_stays_pass(self):
        r, code = self.run_one(None)
        self.assertEqual((r.status, code), (PASS, 0))

    def test_tool_failures_never_become_known(self):
        for exc in (ValueError("x"), ReadError("x"), TransportError("x"), WaitTimeout("x")):
            r, code = self.run_one(exc)
            self.assertEqual((r.status, r.finding, code), (FAIL, None, 1))


class CleanupTests(unittest.TestCase):
    def test_defer_runs_in_reverse_for_every_outcome(self):
        def lost(lab):
            lab.na(0)
            return lambda ctx: ctx.sleep(60)

        def board(lab):
            lab.clock.after(1, lab.board.die)
            return lambda ctx: ctx.sleep(60)
        for name, make in {
            "正常": lambda lab: lambda ctx: ctx.block("t1", "x"),
            "程式例外": lambda lab: raiser(ValueError()),
            "失敗": lambda lab: raiser(CheckFailed("x")),
            "失聯": lost, "模擬器不在": board,
            "Ctrl+C": lambda lab: raiser(KeyboardInterrupt()),
        }.items():
            with self.subTest(name):
                lab, order = Lab(), []
                inner = make(lab)

                def run(ctx):
                    ctx.defer(lambda: order.append(1))
                    ctx.defer(lambda: ctx.board.set_temperature(30.5))
                    ctx.defer(lambda: order.append(2))
                    inner(ctx)
                lab.run(sc(run))
                self.assertEqual((order, lab.board.temperatures), ([2, 1], [30.5]))
                self.assertEqual(len(lab.runner.results), 1)

    def test_defer_runs_before_next_scenario_and_before_recovery(self):
        lab, seen = Lab(), []
        lab.na(0, 50)

        def run(ctx):
            ctx.defer(lambda: seen.append(lab.t))
            ctx.sleep(60)
        lab.run(sc(run), sc(lambda ctx: (seen.append(lab.t), ctx.block("t2", "x")), "t2"))
        self.assertEqual(seen, [10.5, 50.0])

    def test_failing_defer_is_logged_and_others_run(self):
        lab, order = Lab(), []

        def run(ctx):
            ctx.defer(lambda: order.append(1))
            ctx.defer(raiser(RuntimeError("清理壞了")))
            ctx.defer(lambda: order.append(2))
            ctx.block("t1", "x")
        lab.run(sc(run), ok("t2"))
        self.assertEqual((order, lab.statuses()), ([2, 1], [BLOCKED, PASS]))
        self.assertTrue(any("清理壞了" in x[1] for x in lab.log))

    def test_ctrl_c_during_defer_still_runs_all(self):
        lab, order = Lab(), []

        def interrupted():
            order.append("a")
            if order.count("a") == 1:
                raise KeyboardInterrupt

        def run(ctx):
            ctx.defer(lambda: order.append("b"))
            ctx.defer(interrupted)
            ctx.block("t1", "x")
        lab.run(sc(run), ok("t2"))
        self.assertEqual(order, ["a", "a", "b"])
        self.assertEqual((lab.outcome, lab.statuses()), (Outcome.INTERRUPTED, [BLOCKED, BLOCKED]))


class CtrlCTests(unittest.TestCase):
    def test_ctrl_c_blocks_unfinished_and_returns_interrupted(self):
        lab = Lab()
        lab.clock.after(2.0, raiser(KeyboardInterrupt()))

        def run(ctx):
            with ctx.check("t1"):
                pass
            with ctx.check("t2"):
                ctx.wait_power(Off)
            with ctx.check("t3"):
                pass
        r = lab.run(sc(run, "t1", "t2", "t3"), ok("t4"))
        self.assertEqual(lab.statuses(), [PASS, BLOCKED, BLOCKED, BLOCKED])
        self.assertIn("Ctrl+C", r["t2"].reason)
        self.assertEqual(r["t2"].duration, 2.0)
        self.assertEqual((lab.outcome, lab.exit()), (Outcome.INTERRUPTED, 1))

    def test_ctrl_c_while_waiting_for_recovery(self):
        lab = Lab()
        lab.na(0)
        lab.clock.after(60, raiser(KeyboardInterrupt()))
        r = lab.run(sc(lambda ctx: ctx.sleep(60)), ok("t2"))
        self.assertEqual((lab.outcome, lab.statuses()), (Outcome.INTERRUPTED, [BLOCKED, BLOCKED]))
        self.assertIn("失聯", r["t1"].reason)
        self.assertIn("Ctrl+C", r["t2"].reason)

    def test_block_all_for_interrupted_boot(self):
        lab = Lab()
        runner = Runner([ok("t1"), ok("t2")], board=lab.board, ipmi=lab.ipmi, redfish=lab.redfish,
                        journal=None, poller=lab.poller, clock=lab.clock)
        runner.block_all("開機時被中斷")
        self.assertEqual([(r.status, r.reason) for r in runner.results], [(BLOCKED, "開機時被中斷")] * 2)

    def test_bmclost_from_test_code_is_blocked(self):
        lab = Lab()
        lab.run(sc(check("t1", raiser(BmcLost("x")))), ok("t2"))
        self.assertEqual(lab.statuses(), [BLOCKED, PASS])


if __name__ == "__main__":
    unittest.main()
