"""電源操作測項（AC-7～12）。假 BMC、假時鐘，不開執行緒。"""
from __future__ import annotations

import unittest

from bmclab.cases import power
from bmclab.framework import RESET_PATH
from bmclab.types import State, Status, TransportError

from tests.test_framework import Lab

On, Off, NA = State.On, State.Off, State.NA
PASS, FAIL, BLOCKED, OBSERVE = Status.PASS, Status.FAIL, Status.BLOCKED, Status.OBSERVE

IPMI_OPS = {"on": "On", "soft": "GracefulShutdown", "off": "ForceOff", "reset": "ForceRestart",
            "cycle": "PowerCycle"}


class CaseLab(Lab):
    """假 BMC：Redfish Reset 和 IPMI chassis 都驅動同一個假模擬器。actions 可以逐項換成壞掉的行為。"""

    def __init__(self, power=On):
        super().__init__(power)
        self.cycle_off_after = 1.0     # PowerCycle：多久後實際電源變 Off
        self.cycle_on_after = 4.0      # 變 Off 後多久重新 On
        self.cycle_modes = []          # 每次 PowerCycle 取一個：ok／stuck／off_only／on_after:<秒>
        self.readonly_effective = False   # 唯讀帳號的 Reset 要不要真的執行
        self.readonly_code = 403
        self.actions = {
            "On": self.board.simulate_power_on,
            "ForceOff": lambda: self.board.simulate_power_off("forced"),
            "GracefulShutdown": lambda: self.board.simulate_power_off("soft"),
            "ForceRestart": self.board.simulate_reset,
            "PowerCycle": self._cycle,
        }
        self.redfish.routes[RESET_PATH] = self._route
        self.ipmi.on_chassis = lambda op: self.actions[IPMI_OPS[op]]()

    def _cycle(self):
        mode = self.cycle_modes.pop(0) if self.cycle_modes else "ok"
        if mode == "stuck" or self.board._power is not On:
            return
        on_after = self.cycle_on_after
        if mode.startswith("on_after:"):
            on_after = float(mode.split(":")[1])
        self.clock.after(self.cycle_off_after, lambda: self.board.simulate_power_off("forced"))
        if mode != "off_only":
            self.clock.after(self.cycle_off_after + on_after, self.board.simulate_power_on)

    def _route(self, method, path, body, auth):
        if auth is not None:
            if self.readonly_effective:
                self.actions[body["ResetType"]]()
            return self.readonly_code, {}
        if not 200 <= self.reset_code < 300:
            return self.reset_code, {}
        self.actions[body["ResetType"]]()
        return self.reset_code, {}


def run_one(lab, scenario, **kw):
    return lab.run(scenario, **kw)


def by_name(name):
    return next(s for s in power.SCENARIOS if s.name == name)


class DeclarationTests(unittest.TestCase):
    def test_names_match_design_and_one_test_each(self):
        want = ["power_on_redfish", "power_on_ipmi", "power_graceful_shutdown_redfish", "power_soft_ipmi",
                "power_force_off_redfish", "power_off_ipmi", "power_force_restart_redfish",
                "power_reset_ipmi", "power_cycle_redfish", "power_cycle_ipmi",
                "power_cycle_when_off_redfish"]
        self.assertEqual([t[0] for s in power.SCENARIOS for t in s.tests], want)
        for s in power.SCENARIOS:
            self.assertEqual(len(s.tests), 1)
            self.assertRegex(s.tests[0][1], r"[\u4e00-\u9fff]")   # 有中文說明
        acs = {s.name: s.tests[0][2] for s in power.SCENARIOS}
        self.assertEqual(acs["power_on_ipmi"], "AC-7")
        self.assertEqual(acs["power_cycle_when_off_redfish"], "AC-12")
        starts = {s.name: s.start_state for s in power.SCENARIOS}
        self.assertEqual(starts["power_on_redfish"], Off)
        self.assertEqual(starts["power_cycle_when_off_redfish"], Off)
        self.assertEqual(starts["power_off_ipmi"], On)


class CommandTests(unittest.TestCase):
    """每個測項送出的是哪個指令、走哪個管道，另一個管道不可以被呼叫。"""

    REDFISH = {
        "power_on_redfish": "On",
        "power_graceful_shutdown_redfish": "GracefulShutdown",
        "power_force_off_redfish": "ForceOff",
        "power_force_restart_redfish": "ForceRestart",
        "power_cycle_redfish": "PowerCycle",
        "power_cycle_when_off_redfish": "PowerCycle",
    }
    IPMI = {
        "power_on_ipmi": "on",
        "power_soft_ipmi": "soft",
        "power_off_ipmi": "off",
        "power_reset_ipmi": "reset",
        "power_cycle_ipmi": "cycle",
    }

    def sent(self, scenario):
        """起始狀態已經到位，所以記錄到的都是測項自己送的。"""
        lab = CaseLab(scenario.start_state)
        run_one(lab, scenario)
        return lab.ipmi.calls_of("chassis"), lab.redfish.calls

    def test_every_power_test_is_listed(self):
        self.assertEqual({**self.REDFISH, **self.IPMI}.keys(), {s.name for s in power.SCENARIOS})

    def test_redfish_tests_send_their_reset_type_only(self):
        for name, reset_type in self.REDFISH.items():
            with self.subTest(name):
                self.assertEqual(self.sent(by_name(name)), (
                    [], [("post", RESET_PATH, {"ResetType": reset_type}, 8.0, None)]))

    def test_ipmi_tests_send_their_chassis_command_only(self):
        for name, op in self.IPMI.items():
            with self.subTest(name):
                self.assertEqual(self.sent(by_name(name)), ([("chassis", op)], []))


class SimpleTransitionTests(unittest.TestCase):
    """AC-7、8、9。"""

    def test_all_pass(self):
        for name in ("power_on_redfish", "power_on_ipmi", "power_graceful_shutdown_redfish", "power_soft_ipmi",
                     "power_force_off_redfish", "power_off_ipmi"):
            with self.subTest(name):
                lab = CaseLab(Off if name.startswith("power_on") else On)
                r = run_one(lab, by_name(name))[name]
                self.assertEqual(r.status, PASS, r.reason)
                self.assertTrue(r.evidence)

    def test_ac7_evidence_has_post(self):
        lab = CaseLab(Off)
        r = run_one(lab, by_name("power_on_redfish"))["power_on_redfish"]
        self.assertTrue(any("POST" in e for e in r.evidence))

    def test_ac7_post_never_completes_fails(self):
        for name in ("power_on_redfish", "power_on_ipmi"):
            with self.subTest(name):
                lab = CaseLab(Off)
                lab.board.hold_post()
                r = run_one(lab, by_name(name))[name]
                self.assertEqual(r.status, FAIL)
                self.assertIn("POST", r.reason)
                self.assertIn("POST", r.expected)

    def test_command_ignored_fails_naming_values(self):
        lab = CaseLab(Off)
        lab.actions["On"] = lambda: None
        r = run_one(lab, by_name("power_on_redfish"))["power_on_redfish"]
        self.assertEqual(r.status, FAIL)
        self.assertIn("Off", r.actual)
        self.assertIn("15", r.reason)

    def test_one_side_does_not_converge(self):
        lab = CaseLab(On)
        lab.override = lambda t: dict(ipmi=On)   # IPMI 一直回 On
        r = run_one(lab, by_name("power_force_off_redfish"))["power_force_off_redfish"]
        self.assertEqual(r.status, FAIL)
        self.assertIn("IPMI=On", r.actual)

    def test_redfish_rejected(self):
        for name, start in (("power_on_redfish", Off), ("power_force_off_redfish", On)):
            with self.subTest(name):
                lab = CaseLab(start)
                lab.reset_code = 403
                lab.override = None
                r = run_one(lab, by_name(name))[name]
                # 起始狀態要靠 Redfish 帶，所以起始已經是需要的狀態，指令才會被送到
                self.assertEqual(r.status, FAIL)
                self.assertIn("HTTP 403", r.reason)

    def test_ipmi_rejected_returns_text_not_exception(self):
        lab = CaseLab(On)
        lab.ipmi.chassis = lambda op: "Insufficient privilege level"
        r = run_one(lab, by_name("power_off_ipmi"))["power_off_ipmi"]
        self.assertEqual(r.status, FAIL)
        self.assertIn("被 BMC 拒絕", r.reason)
        self.assertIn("Insufficient privilege", r.actual)
        self.assertEqual(lab.board._power, On)

    def test_command_no_reply_but_polling_ok_fails(self):
        lab = CaseLab(On)
        lab.ipmi.fail("chassis", TransportError("逾時"))
        r = run_one(lab, by_name("power_soft_ipmi"))["power_soft_ipmi"]
        self.assertEqual(r.status, FAIL)
        self.assertIn("沒有回應", r.reason)

    def test_bmc_lost_after_command_is_blocked(self):
        lab = CaseLab(On)
        lab.na(2.0)
        lab.actions["ForceOff"] = lambda: None
        r = run_one(lab, by_name("power_off_ipmi"))["power_off_ipmi"]
        self.assertEqual(r.status, BLOCKED)
        self.assertIn("失聯", r.reason)

    def test_board_lost_is_blocked(self):
        lab = CaseLab(On)
        lab.clock.after(3, lab.board.die)
        lab.actions["ForceOff"] = lambda: None
        r = run_one(lab, by_name("power_off_ipmi"))["power_off_ipmi"]
        self.assertEqual(r.status, BLOCKED)


class RestartTests(unittest.TestCase):
    """AC-10。"""

    NAMES = ("power_force_restart_redfish", "power_reset_ipmi")

    def test_pass(self):
        for name in self.NAMES:
            with self.subTest(name):
                lab = CaseLab(On)
                r = run_one(lab, by_name(name))[name]
                self.assertEqual(r.status, PASS, r.reason)
                self.assertTrue(any("reset_pulse 1 次" in e and "power_off 0 次" in e for e in r.evidence))

    def test_no_reset_pulse_fails(self):
        for name in self.NAMES:
            with self.subTest(name):
                lab = CaseLab(On)
                lab.actions["ForceRestart"] = lambda: None   # 指令回成功但什麼都沒發生；三方一開始就是 On
                r = run_one(lab, by_name(name))[name]
                self.assertEqual(r.status, FAIL)
                self.assertIn("reset_pulse 0 次", r.reason)

    def test_pulse_without_post_fails(self):
        lab = CaseLab(On)
        lab.board.hold_post()
        r = run_one(lab, by_name("power_reset_ipmi"))["power_reset_ipmi"]
        self.assertEqual(r.status, FAIL)
        self.assertIn("post_complete 0 次", r.reason)

    def test_two_pulses_fail(self):
        lab = CaseLab(On)

        def twice():
            lab.board.simulate_reset()
            lab.clock.after(1, lab.board.simulate_reset)
        lab.actions["ForceRestart"] = twice
        r = run_one(lab, by_name("power_reset_ipmi"))["power_reset_ipmi"]
        self.assertEqual(r.status, FAIL)
        self.assertIn("剛好 1 次", r.reason)

    def test_actual_power_dropped_fails_even_if_pulse_and_post_seen(self):
        for name in self.NAMES:
            with self.subTest(name):
                lab = CaseLab(On)

                def blip():
                    lab.board.simulate_power_off("forced")
                    lab.clock.after(0.5, lab.board.simulate_power_on)
                    lab.clock.after(0.6, lab.board.simulate_reset)
                lab.actions["ForceRestart"] = blip
                lab.override = lambda t: dict(power=On)   # 輪詢樣本看起來一直是 On，只有模擬器事件看得到掉電
                r = run_one(lab, by_name(name))[name]
                self.assertEqual(r.status, FAIL)
                self.assertIn("不是全程 On", r.reason)
                self.assertIn("power_off 1 次", r.actual)

    def test_ipmi_or_redfish_not_on_fails(self):
        lab = CaseLab(On)
        lab.override = lambda t: dict(redfish=Off) if t > 3 else None
        r = run_one(lab, by_name("power_force_restart_redfish"))["power_force_restart_redfish"]
        self.assertEqual(r.status, FAIL)
        self.assertIn("Redfish=Off", r.actual)

    def test_rejected(self):
        lab = CaseLab(On)
        lab.reset_code = 500
        r = run_one(lab, by_name("power_force_restart_redfish"))["power_force_restart_redfish"]
        self.assertEqual(r.status, FAIL)
        self.assertIn("HTTP 500", r.reason)
        lab = CaseLab(On)
        lab.ipmi.chassis = lambda op: "Unable to set Chassis Power Control to Reset"
        r = run_one(lab, by_name("power_reset_ipmi"))["power_reset_ipmi"]
        self.assertEqual(r.status, FAIL)
        self.assertIn("被 BMC 拒絕", r.reason)

    def test_bmc_lost_is_blocked(self):
        lab = CaseLab(On)
        lab.na(1.0)
        lab.actions["ForceRestart"] = lambda: None
        r = run_one(lab, by_name("power_reset_ipmi"))["power_reset_ipmi"]
        self.assertEqual(r.status, BLOCKED)


class CycleTests(unittest.TestCase):
    """AC-11。"""

    NAMES = ("power_cycle_redfish", "power_cycle_ipmi")

    def test_pass_with_timing_evidence(self):
        for name in self.NAMES:
            with self.subTest(name):
                lab = CaseLab(On)
                r = run_one(lab, by_name(name))[name]
                self.assertEqual(r.status, PASS, r.reason)
                self.assertIn("Off", r.evidence[0])
                self.assertIn("收斂", r.evidence[0])

    def test_stuck_on_segment_1(self):
        for name in self.NAMES:
            with self.subTest(name):
                lab = CaseLab(On)
                lab.cycle_modes = ["stuck"]
                r = run_one(lab, by_name(name))[name]
                self.assertEqual(r.status, FAIL)
                self.assertIn("第 1 段", r.reason)
                self.assertIn("Off", r.reason)

    def test_off_after_16_seconds_fails_but_14_passes(self):
        for delay, want in ((14.0, PASS), (16.0, FAIL)):
            with self.subTest(delay):
                lab = CaseLab(On)
                lab.cycle_off_after = delay
                r = run_one(lab, by_name("power_cycle_redfish"))["power_cycle_redfish"]
                self.assertEqual(r.status, want)
                if want is FAIL:
                    self.assertIn("第 1 段", r.reason)

    def test_never_comes_back_fails_segment_2(self):
        lab = CaseLab(On)
        lab.cycle_modes = ["off_only"]
        r = run_one(lab, by_name("power_cycle_ipmi"))["power_cycle_ipmi"]
        self.assertEqual(r.status, FAIL)
        self.assertIn("第 2 段", r.reason)
        self.assertIn("30", r.reason)

    def test_on_after_29_passes_31_fails(self):
        for on_after, want in ((29.0, PASS), (31.0, FAIL)):
            with self.subTest(on_after):
                lab = CaseLab(On)
                lab.cycle_modes = [f"on_after:{on_after}"]
                r = run_one(lab, by_name("power_cycle_redfish"))["power_cycle_redfish"]
                self.assertEqual(r.status, want, r.reason)
                if want is FAIL:
                    self.assertIn("第 2 段", r.reason)

    def test_segment_3_one_side_stays_off(self):
        lab = CaseLab(On)
        lab.override = lambda t: dict(ipmi=Off) if t > 5.5 else None   # 重新通電之後 IPMI 一直回 Off
        r = run_one(lab, by_name("power_cycle_redfish"))["power_cycle_redfish"]
        self.assertEqual(r.status, FAIL)
        self.assertIn("第 3 段", r.reason)
        self.assertIn("IPMI=Off", r.reason)

    def test_rejected(self):
        lab = CaseLab(On)
        lab.reset_code = 403
        r = run_one(lab, by_name("power_cycle_redfish"))["power_cycle_redfish"]
        self.assertEqual((r.status, "HTTP 403" in r.reason), (FAIL, True))
        lab = CaseLab(On)
        lab.ipmi.chassis = lambda op: "Insufficient privilege level"
        r = run_one(lab, by_name("power_cycle_ipmi"))["power_cycle_ipmi"]
        self.assertEqual(r.status, FAIL)
        self.assertIn("被 BMC 拒絕", r.reason)

    def test_no_reply_with_healthy_polling_fails(self):
        lab = CaseLab(On)
        lab.ipmi.fail("chassis", TransportError("逾時"))
        r = run_one(lab, by_name("power_cycle_ipmi"))["power_cycle_ipmi"]
        self.assertEqual(r.status, FAIL)
        self.assertIn("沒有回應", r.reason)

    def test_bmc_lost_is_blocked(self):
        lab = CaseLab(On)
        lab.na(3.0)
        lab.cycle_modes = ["off_only"]
        r = run_one(lab, by_name("power_cycle_redfish"))["power_cycle_redfish"]
        self.assertEqual(r.status, BLOCKED)

    def test_board_lost_is_blocked(self):
        lab = CaseLab(On)
        lab.clock.after(2, lab.board.die)
        r = run_one(lab, by_name("power_cycle_redfish"))["power_cycle_redfish"]
        self.assertEqual(r.status, BLOCKED)

    def test_cycle_once_returns_stat(self):
        lab = CaseLab(On)
        got = {}

        def run(ctx):
            got["s"] = power.power_cycle_once(ctx, power.redfish_sender(ctx, "PowerCycle"), 7)
            with ctx.check("t1"):
                pass
        from bmclab.framework import Scenario
        lab.run(Scenario("x", [("t1", "x", "AC-11")], On, run))
        s = got["s"]
        self.assertEqual((s.index, s.ok, s.reason), (7, True, ""))
        self.assertAlmostEqual(s.off_s, 1.0, delta=0.2)
        self.assertAlmostEqual(s.on_s, 4.0, delta=0.2)
        self.assertGreater(s.total_s, s.off_s + s.on_s)


class WhenOffObserveTests(unittest.TestCase):
    """AC-12：只觀察。"""

    NAME = "power_cycle_when_off_redfish"

    def test_204_but_stays_off_is_observe(self):
        lab = CaseLab(Off)
        lab.reset_code = 204
        r = run_one(lab, by_name(self.NAME))[self.NAME]
        self.assertEqual(r.status, OBSERVE)
        self.assertIn("HTTP 204", r.reason)
        self.assertIn("維持 Off", r.reason)
        self.assertEqual(r.extra["http_code"], 204)
        self.assertIn("HTTP 204", r.evidence[0])

    def test_never_pass_or_fail_even_on_odd_behaviour(self):
        for code in (200, 400, 500):
            with self.subTest(code):
                lab = CaseLab(Off)
                lab.reset_code = code
                r = run_one(lab, by_name(self.NAME))[self.NAME]
                self.assertEqual(r.status, OBSERVE)
                self.assertIn(f"HTTP {code}", r.reason)

    def test_powers_on_is_recorded(self):
        lab = CaseLab(Off)
        lab.actions["PowerCycle"] = lab.board.simulate_power_on
        r = run_one(lab, by_name(self.NAME))[self.NAME]
        self.assertEqual(r.status, OBSERVE)
        self.assertIn("主機有被開機", r.reason)
        self.assertEqual(r.extra["power_on_events"], 1)

    def test_states_listed_in_evidence(self):
        lab = CaseLab(Off)
        r = run_one(lab, by_name(self.NAME))[self.NAME]
        self.assertTrue(any("IPMI=Off" in e and "Redfish=Off" in e for e in r.evidence))

    def test_no_reply_is_observe_with_reason(self):
        lab = CaseLab(Off)
        lab.redfish.fail("post", TransportError("逾時"), times=1)
        lab.redfish.routes[RESET_PATH] = lab._route
        # 起始狀態已經是 Off，ensure_power 不會送指令，所以第一個 post 就是測項的
        r = run_one(lab, by_name(self.NAME))[self.NAME]
        self.assertEqual(r.status, OBSERVE)
        self.assertIn("沒有回應", r.reason)

    def test_bmc_lost_is_blocked(self):
        lab = CaseLab(Off)
        lab.na(2.0)
        r = run_one(lab, by_name(self.NAME))[self.NAME]
        self.assertEqual(r.status, BLOCKED)


if __name__ == "__main__":
    unittest.main()
