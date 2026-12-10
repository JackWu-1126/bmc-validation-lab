"""故障注入測項（AC-15、16、17）。用假時鐘，不開執行緒、不開 QEMU、不連網。"""
from __future__ import annotations

import unittest

from bmclab.cases import fault as F
from bmclab.clients import IpmiClient
from bmclab.framework import RESET_PATH, Runner, Scenario
from bmclab.types import (
    BoardEvent, EventKind, KnownFinding, ReadError, State, Status, TransportError, exit_code,
)
from tests.fakes import FakeJournalReader
from tests.test_clients import (
    CB, FakeJournalServer, FakeRunner, fmt_hex, make_recorder, raw_id, reader, sel_bytes,
)
from tests.test_framework import Lab
from tests.test_sel import BROKEN, T, alert_text, sel

On, Off = State.On, State.Off
PASS, FAIL, KNOWN, BLOCKED = Status.PASS, Status.FAIL, Status.KNOWN, Status.BLOCKED
PWROK, POST, RESET = F.SCENARIOS
KF1 = KnownFinding("KF-1", "fault_pwrok_drop_event_logged", "power_loss_not_logged")
FOREVER = float("inf")


class FaultLab(Lab):
    def __init__(self, power=On, journal=None):
        super().__init__(power)
        self.journal = journal or FakeJournalReader()

    def at(self, t, fn, *args):
        """第 t 秒時呼叫 fn。"""
        self.clock.after(t, lambda: fn(*args))

    def run(self, *scenarios):
        self.runner = Runner(scenarios, board=self.board, ipmi=self.ipmi, redfish=self.redfish,
                             journal=self.journal, poller=self.poller, clock=self.clock,
                             known_findings=[KF1], sha_ok=True)
        self.outcome = self.runner.run()
        return {r.name: r for r in self.runner.results}


class ScenarioListTests(unittest.TestCase):
    def test_order_names_and_start_state(self):
        self.assertEqual([(s.name, [t[0] for t in s.tests], s.start_state) for s in F.SCENARIOS], [
            ("fault_pwrok", ["fault_pwrok_drop_power_off", "fault_pwrok_drop_event_logged"], On),
            ("fault_post", ["fault_post_hold_power_on", "fault_post_hold_reported_incomplete",
                            "fault_post_release_reported_complete"], Off),
            ("fault_bmc_reset", ["fault_bmc_reset_power_maintained", "fault_bmc_reset_recovery"], On)])
        self.assertEqual([{t[2] for t in s.tests} for s in F.SCENARIOS], [{"AC-15"}, {"AC-16"}, {"AC-17"}])


# ---------------------------------------------------------------- AC-15

class PwrokLab(FaultLab):
    """起始狀態在第 0.5 秒帶到，接著取基準、掉電；所以截止點在第 15.5 秒。"""

    def __init__(self):
        super().__init__(On)
        self.events = []
        self.redfish.routes[F.EVENT_LOG_PATH] = self._event_log
        self.ipmi.sel = [sel(1, T - 600)]
        self.journal.append("boot")

    def _event_log(self, *_):
        return 200, {"Members": [{"Id": i} for i in self.events], "Members@odata.count": len(self.events)}

    def add_sel(self, rid, ts=T, t=5, **kw):
        self.at(t, self.ipmi.sel.append, sel(rid, ts, **kw))

    def add_journal(self, message, created=T, t=5):
        self.at(t, self.journal.append, message, created)

    def add_alert(self, created=T, t=5, **kw):
        self.add_journal(alert_text(**kw), created, t)

    def event_log_is(self, response, t=1):
        self.at(t, self.redfish.routes.__setitem__, F.EVENT_LOG_PATH, response)


class PwrokTests(unittest.TestCase):
    def setUp(self):
        self.lab = PwrokLab()

    def run15(self, power_off=PASS):
        res = self.lab.run(PWROK)
        self.assertIs(res[F.DROP_POWER_OFF].status, power_off, res[F.DROP_POWER_OFF])
        self.r = res[F.DROP_LOGGED]
        return self.r

    def evidence(self):
        return "\n".join(self.r.evidence)

    def assert_exit(self, code):
        self.assertEqual(exit_code(self.lab.outcome, self.lab.runner.results), code)

    def assert_passed(self):
        self.assertIs(self.run15().status, PASS, self.r)
        self.assert_exit(0)

    def assert_kf1(self):
        r = self.run15()
        self.assertEqual((r.status, r.finding, r.kf), (KNOWN, "power_loss_not_logged", "KF-1"), r)
        self.assert_exit(3)

    def assert_blocked(self):
        r = self.run15()
        self.assertEqual((r.status, r.finding), (BLOCKED, None), r)
        self.assert_exit(1)

    def journal_reads(self):
        return len(self.lab.journal.calls_of("read_since"))

    def test_no_power_command_is_sent(self):
        """AC-15：掉電不是任何 BMC 指令造成的。"""
        self.run15()
        self.assertEqual(self.lab.ipmi.calls_of("chassis"), [])
        self.assertEqual({c[0] for c in self.lab.redfish.calls} - {"get"}, set())

    # --- 沒有新增
    def test_nothing_new_is_known_finding(self):
        self.assert_kf1()
        self.assertEqual(self.lab.t, 15.5)              # 掉電後滿 15 秒才判
        self.assertEqual(self.journal_reads(), 0)

    def test_nothing_new_with_broken_journal_is_known_finding(self):
        self.lab.journal.fail("mark", TransportError("x"), times=None)
        self.lab.journal.fail("read_since", TransportError("x"), times=None)
        self.assert_kf1()

    # --- EventLog
    def test_event_log_new_passes_without_journal(self):
        self.lab.events.append("1")
        self.lab.at(5, self.lab.events.append, "2")
        self.lab.add_sel(2)
        self.assert_passed()
        self.assertEqual(self.journal_reads(), 0)

    def test_event_log_next_link_is_followed(self):
        page2 = F.EVENT_LOG_PATH + "?$skip=1"
        more = []

        def first(*_):
            return 200, {"Members": [{"Id": "1"}], "Members@odata.count": 1 + len(more),
                         "Members@odata.nextLink": "https://elsewhere" + page2}
        self.lab.redfish.routes[F.EVENT_LOG_PATH] = first
        self.lab.redfish.routes[page2] = lambda *_: (
            200, {"Members": list(more), "Members@odata.count": 1 + len(more)})
        self.lab.at(5, more.append, {"Id": "2"})
        self.assert_passed()

    def test_event_log_incomplete_is_blocked(self):
        for body in ((500, None), (200, None), (200, {}), (200, {"Members": [{}], "Members@odata.count": 1}),
                     (200, {"Members": []}), (200, {"Members": [], "Members@odata.count": 3}),
                     (200, {"Members": [], "Members@odata.nextLink": F.EVENT_LOG_PATH}),
                     (200, {"Members": [], "Members@odata.nextLink": "x"})):
            with self.subTest(body):
                self.lab = PwrokLab()
                self.lab.event_log_is(body)
                self.assert_blocked()
                self.assertIn("EventLog", self.r.reason)

    def test_event_log_incomplete_but_sel_new_passes(self):
        self.lab.event_log_is((500, None))
        self.lab.add_sel(2)
        self.assert_passed()

    def test_event_log_incomplete_and_sel_all_cpu_alert_is_blocked(self):
        self.lab.event_log_is((500, None))
        self.lab.add_sel(2)
        self.lab.add_alert()
        self.assert_blocked()

    def test_event_log_old_entry_gone_is_blocked(self):
        self.lab.events.append("1")
        self.lab.at(5, self.lab.events.clear)
        self.assert_blocked()

    # --- SEL 扣除
    def test_new_sel_without_alert_passes(self):
        self.lab.add_sel(2)
        self.assert_passed()
        self.assertIn("新增的 SEL 編號 2", self.evidence())

    def test_cpu_alert_is_deducted(self):
        for key in ("AssertReturnToNormal", "AboveUpperCritical"):
            with self.subTest(key):
                self.lab = PwrokLab()
                self.lab.add_sel(2)
                self.lab.add_alert(key="xyz.openbmc_project.Metric.Threshold." + key)
                self.assert_kf1()
                self.assertIn("新增 1 筆，全部是 CPU 告警", self.r.reason)
                self.assertIn("扣掉 CPU 告警：SEL 編號 2", self.evidence())
                self.assertIn(key, self.evidence())
                self.assertEqual(self.lab.t, 15.5)     # 全部配到就不必再等 2 秒

    def test_two_sel_one_alert_passes(self):
        self.lab.add_sel(2)
        self.lab.add_sel(3)
        self.lab.add_alert()
        self.assert_passed()

    def test_two_sel_one_alert_with_assert_line_passes(self):
        self.lab.add_sel(2)
        self.lab.add_sel(3)
        self.lab.add_alert()
        self.lab.add_journal("ASSERT: Health Metric CPU crossed critical threshold")
        self.assert_passed()

    def test_one_second_apart_is_deducted(self):
        self.lab.add_sel(2, T + 1)
        self.lab.add_alert(T)
        self.assert_kf1()

    def test_two_seconds_apart_passes(self):
        self.lab.add_sel(2, T + 2)
        self.lab.add_alert(T)
        self.assert_passed()

    def test_alert_before_baseline_with_its_own_sel_passes(self):
        self.lab.ipmi.sel.append(sel(2, T))
        self.lab.journal.append(alert_text(), T)
        self.lab.add_sel(3, T + 1)
        self.assert_passed()

    def test_alert_before_baseline_sel_appears_later(self):
        self.lab.journal.append(alert_text(), T)
        self.lab.add_sel(2, T)
        self.assert_kf1()

    def test_not_generic_sel_passes(self):
        self.lab.add_sel(2, data=b"\x01\x00\x00")
        self.lab.add_alert()
        self.assert_passed()

    def test_memory_and_broken_alerts_pass(self):
        for message in (alert_text(metric="/xyz/openbmc_project/metric/bmc/memory/available"), BROKEN):
            with self.subTest(message):
                self.lab = PwrokLab()
                self.lab.add_sel(2)
                self.lab.add_journal(message)
                self.assert_passed()
        self.assertIn("JSON 解不開", self.evidence())

    def test_alert_arrives_two_seconds_late(self):
        self.lab.add_sel(2)
        self.lab.add_alert(t=17)
        self.assert_kf1()
        self.assertEqual((self.lab.t, self.journal_reads()), (17.5, 2))

    def test_time_order_opposite_to_record_id(self):
        self.lab.add_sel(2, T + 50)
        self.lab.add_sel(3, T)
        self.lab.add_alert(T)
        self.lab.add_alert(T + 50)
        self.assert_kf1()

    # --- Journal 讀不到
    def test_journal_unreadable_is_blocked(self):
        for exc in (TransportError("逾時"), ReadError("HTTP 500")):
            with self.subTest(exc):
                self.lab = PwrokLab()
                self.lab.add_sel(2)
                self.lab.journal.fail("read_since", exc, times=None)
                self.assert_blocked()
                self.assertIn("讀不到 Journal，無法判斷是不是 CPU 告警", self.r.reason)
                self.assertEqual((self.lab.t, self.journal_reads()), (17.5, 3))

    def test_journal_recovers_on_third_try(self):
        self.lab.add_sel(2)
        self.lab.add_alert()
        self.lab.journal.fail("read_since", TransportError("逾時"), times=2)
        self.assert_kf1()

    def test_second_journal_read_fails_is_blocked(self):
        self.lab.add_sel(2)
        self.lab.at(16, lambda: self.lab.journal.fail("read_since", TransportError("逾時"), None))
        self.assert_blocked()

    def test_journal_mark_missing_is_blocked(self):
        self.lab.add_sel(2)
        self.lab.journal.fail("mark", TransportError("逾時"), times=3)
        self.assert_blocked()

    def test_journal_rotated_is_blocked(self):
        self.lab.add_sel(2)
        self.lab.at(5, self.lab.journal.append, "x")
        self.lab.at(6, self.lab.journal.rotate)
        self.assert_blocked()

    # --- SEL 沒讀完
    def test_sel_timeout_three_times_is_blocked(self):
        self.lab.at(1, lambda: self.lab.ipmi.fail("sel_entries", TransportError("逾時"), 3))
        self.assert_blocked()
        self.assertEqual(len(self.lab.ipmi.calls_of("sel_entries")), 4)   # 基準 1 次＋3 次
        self.assertEqual(self.lab.t, 17.5)                                # 間隔 1 秒

    def test_sel_timeout_twice_then_ok(self):
        self.lab.at(1, lambda: self.lab.ipmi.fail("sel_entries", TransportError("逾時"), 2))
        self.assert_kf1()

    def test_sel_timeout_but_event_log_new_passes(self):
        self.lab.at(1, lambda: self.lab.ipmi.fail("sel_entries", TransportError("逾時"), 3))
        self.lab.at(5, self.lab.events.append, "1")
        self.assert_passed()

    def test_cutoff_unreadable_is_blocked(self):
        self.lab.ipmi.fail("sel_last_id", TransportError("逾時"), 3)
        self.assert_blocked()

    def test_unexpected_exception_is_plain_failure(self):
        self.lab.at(1, lambda: self.lab.ipmi.fail("sel_entries", ValueError("壞掉")))
        r = self.run15()
        self.assertEqual((r.status, r.finding), (FAIL, None))
        self.assertIn("工具錯誤", r.reason)
        self.assert_exit(1)

    # --- 基準
    def test_baseline_unreadable_still_drops_power(self):
        def break_sel():
            self.lab.ipmi.fail("sel_entries", TransportError("逾時"), 3)

        def break_events():
            self.lab.redfish.routes[F.EVENT_LOG_PATH] = (500, None)
            self.lab.event_log_is(self.lab._event_log, t=4)
        for breaker in (break_sel, break_events):
            with self.subTest(breaker.__name__):
                self.lab = PwrokLab()
                breaker()
                self.assert_blocked()                       # 也檢查 drop_power_off 通過
                self.assertEqual(len(self.lab.board.calls_of("drop_pwrok")), 1)

    def test_baseline_sel_unreadable_is_never_compared(self):
        self.lab.ipmi.fail("sel_entries", TransportError("逾時"), 3)
        self.lab.add_sel(2)
        self.assert_blocked()

    def test_baseline_sel_gone_is_blocked(self):
        def cleared():
            self.lab.ipmi.sel[:] = []

        def renumbered():
            self.lab.ipmi.sel[:] = [sel(1, T + 5), sel(2, T + 6)]   # 編號一樣，內容是新的
        for change in (cleared, renumbered):
            with self.subTest(change.__name__):
                self.lab = PwrokLab()
                self.lab.at(5, change)
                self.assert_blocked()

    def test_baseline_sel_gone_but_event_log_new_passes(self):
        self.lab.at(5, self.lab.ipmi.sel.clear)
        self.lab.at(5, self.lab.events.append, "1")
        self.assert_passed()

    def test_bmc_reset_meanwhile_is_blocked(self):
        self.lab.at(5, self.lab.board.simulate_qemu_reset)
        self.lab.add_sel(2)
        self.lab.at(6, self.lab.events.append, "1")        # 有新增也一樣
        self.assert_blocked()

    # --- 截止點
    def hook_last_id(self, fn):
        """取完截止點之後呼叫 fn，模擬逐筆讀取期間的變化。"""
        real = self.lab.ipmi.sel_last_id

        def hooked():
            value = real()
            fn()
            return value
        self.lab.ipmi.sel_last_id = hooked

    def test_sel_after_cutoff_is_ignored(self):
        self.hook_last_id(lambda: self.lab.ipmi.sel.append(sel(2)))
        self.assert_kf1()

    def test_sel_after_empty_cutoff_is_ignored(self):
        self.lab.ipmi.sel.clear()
        self.hook_last_id(lambda: self.lab.ipmi.sel.append(sel(2)))
        self.assert_kf1()

    def test_cutoff_entry_gone_is_blocked(self):
        self.lab.add_sel(2)
        self.hook_last_id(self.lab.ipmi.sel.pop)
        self.assert_blocked()

    # --- 真的 IpmiClient 加假回應
    def use_client(self, handler):
        runner = FakeRunner(lambda cmd, env: handler(raw_id(cmd)))
        self.lab.ipmi = IpmiClient("u", "pw", make_recorder()[0], runner=runner)

    def test_empty_sel_cb_is_known_finding(self):
        self.use_client(lambda rid: CB)
        self.assert_kf1()

    def test_short_sel_response_is_blocked(self):
        lab = self.lab

        def handler(rid):
            b = sel_bytes(0xffff, 1)
            return 0, fmt_hex(b if lab.t < 1 or rid == 0xffff else b[:17]), ""
        self.use_client(handler)
        self.assert_blocked()
        self.assertIn("17 位元組", self.r.reason)

    def test_cb_midway(self):
        """走到一半 0xcb：重讀後正常照結果判；一直這樣就無法執行。"""
        for broken_times, check in ((1, self.assert_kf1), (10 ** 6, self.assert_blocked)):
            with self.subTest(broken_times):
                self.lab = lab = PwrokLab()
                left = [broken_times]

                def handler(rid):
                    if rid == 0:
                        return 0, fmt_hex(sel_bytes(2, 1)), ""
                    if rid == 2 and lab.t > 1 and left[0]:
                        left[0] -= 1
                        return CB
                    return 0, fmt_hex(sel_bytes(0xffff, 2)), ""
                self.use_client(handler)
                check()
                self.assertLess(left[0], broken_times)

    # --- 掉電本身
    def test_power_off_fails_when_one_side_stays_on(self):
        self.lab.override = lambda t: dict(ipmi=On)
        r = self.run15(power_off=FAIL)
        self.assertIs(r.status, KNOWN)     # 兩個測項各自判定
        self.assert_exit(1)

    def test_bmc_lost_before_power_off_blocks_both(self):
        self.lab.override = lambda t: dict(redfish=On)
        self.lab.na(3)
        self.run15(power_off=BLOCKED)
        self.assertIs(self.r.status, BLOCKED)

    def test_bmc_lost_while_waiting_is_blocked(self):
        self.lab.na(3)
        self.assertIs(self.run15().status, BLOCKED)
        self.assertIn("失聯", self.r.reason)

    # --- 證據
    def test_evidence_lists_before_and_after(self):
        self.lab.events += ["a", "b"]
        self.lab.ipmi.sel[:] = [sel(i, T - 600) for i in (1, 2, 3, 7)]
        self.lab.add_sel(8)
        self.lab.at(5, self.lab.events.append, "c")
        self.assert_passed()
        for text in ("掉電前的 SEL：4 筆，編號 1～3、7", "不採計）：5 筆，編號 1～3、7～8",
                     "掉電前的 EventLog：2 筆", "掉電後的 EventLog：3 筆"):
            self.assertIn(text, self.evidence())

    def test_evidence_empty_lists(self):
        self.lab.ipmi.sel.clear()
        self.assert_kf1()
        for text in ("最後一筆 SEL 編號 無", "掉電前的 SEL：0 筆", "不採計）：0 筆",
                     "掉電前的 EventLog：0 筆", "掉電後的 EventLog：0 筆"):
            self.assertIn(text, self.evidence())

    def test_evidence_unreadable_lists(self):
        self.lab.ipmi.fail("sel_entries", TransportError("逾時"), 3)
        self.lab.event_log_is((500, None), t=4)     # 基準的 SEL 讀不到，多花 2 秒
        self.assert_blocked()
        for text in ("掉電前的 SEL：讀不到", "不採計）：讀不到",
                     "掉電前的 EventLog：0 筆", "掉電後的 EventLog：讀不到"):
            self.assertIn(text, self.evidence())

    def test_baseline_is_taken_before_drop(self):
        order = []

        def spy(obj, name):
            real = getattr(obj, name)
            setattr(obj, name, lambda: (order.append(name), real())[1])
        spy(self.lab.journal, "mark")
        spy(self.lab.ipmi, "sel_entries")
        spy(self.lab.ipmi, "sel_last_id")
        spy(self.lab.board, "drop_pwrok")
        route = self.lab._event_log
        self.lab.redfish.routes[F.EVENT_LOG_PATH] = lambda *a: (order.append("event_log"), route())[1]
        self.assert_kf1()
        self.assertEqual(order, ["mark", "event_log", "sel_entries", "drop_pwrok",
                                 "sel_last_id", "event_log", "sel_entries"])


# ---------------------------------------------------------------- AC-16

class PostLab(FaultLab):
    """第 0.5 秒送 On，第 1.0 秒三方 On，第 9.0 秒放行。用真的 Journal 讀取器加假伺服器。"""

    def __init__(self):
        self.server = FakeJournalServer()
        super().__init__(Off, reader(self.server))
        self.server.add(20)

    def post_at(self, t, **kw):
        self.at(t, lambda: self.server.add(message="x " + F.POST_COMPLETE_TEXT, **kw))


class PostTests(unittest.TestCase):
    def setUp(self):
        self.lab = PostLab()

    def check16(self, power_on, incomplete, complete):
        res = self.lab.run(POST)
        got = tuple(res[n].status for n in (F.HOLD_POWER_ON, F.HOLD_INCOMPLETE, F.RELEASE_COMPLETE))
        self.assertEqual(got, (power_on, incomplete, complete), res)
        self.assertFalse(self.lab.board._held)      # 不論結果都放行
        return res

    def test_normal(self):
        self.lab.post_at(10.3)
        self.check16(PASS, PASS, PASS)
        calls = [c[0] for c in self.lab.board.calls if c[0] in ("hold_post", "release_post")]
        self.assertEqual(calls, ["hold_post", "release_post", "release_post"])   # 最後一次是清理
        self.assertEqual(self.lab.t, 10.5)        # 第 9 秒放行，每 0.5 秒讀一次

    def test_hold_before_power_on_and_waits_8_seconds(self):
        seen = []
        release, reset = self.lab.board.release_post, self.lab.redfish.routes[RESET_PATH]
        self.lab.board.release_post = lambda: (seen.append(self.lab.t), release())
        self.lab.redfish.routes[RESET_PATH] = lambda *a: (
            seen.append(self.lab.board._held), reset(*a))[1]
        self.lab.post_at(10)
        self.check16(PASS, PASS, PASS)
        self.assertEqual(seen[:2], [True, 9.0])

    def test_never_appears_fails_both(self):
        res = self.check16(PASS, FAIL, FAIL)
        self.assertEqual(self.lab.t, 24.0)
        self.assertIn("分不出", res[F.HOLD_INCOMPLETE].reason)

    def test_release_deadline(self):
        for t, want in ((23.9, PASS), (24.2, FAIL)):
            with self.subTest(t):
                self.lab = PostLab()
                self.lab.post_at(t)
                self.check16(PASS, want, want)

    def test_appears_while_held_fails_incomplete(self):
        self.lab.post_at(5)
        self.lab.post_at(10)
        res = self.check16(PASS, FAIL, PASS)
        self.assertIn("還沒完成", res[F.HOLD_INCOMPLETE].reason)

    def test_held_record_does_not_count_as_released(self):
        self.lab.post_at(5)
        self.check16(PASS, FAIL, FAIL)

    def test_records_before_baseline_do_not_count(self):
        self.lab.server.add(message=F.POST_COMPLETE_TEXT)
        self.lab.post_at(10)
        self.check16(PASS, PASS, PASS)

    def test_other_boot_does_not_count(self):
        self.lab.post_at(5, boot="b1")
        self.lab.post_at(10)
        self.check16(PASS, PASS, PASS)
        self.lab = PostLab()
        self.lab.post_at(10, boot="b1")
        self.check16(PASS, FAIL, FAIL)

    def test_smaller_sequence_does_not_count(self):
        def add_old():
            self.lab.server.seq = 2
            self.lab.server.add(message=F.POST_COMPLETE_TEXT)
        self.lab.at(10, add_old)
        self.check16(PASS, FAIL, FAIL)

    def test_rotated_but_mark_still_there(self):
        self.lab.at(5, self.lab.server.rotate, 10)
        self.lab.post_at(10)
        self.check16(PASS, PASS, PASS)

    def test_mark_rotated_out_fails(self):
        self.lab.at(5, self.lab.server.add, 30)
        self.lab.at(6, self.lab.server.rotate, 25)
        self.lab.post_at(10)
        res = self.check16(PASS, FAIL, FAIL)
        self.assertIn("Journal 已輪替，無法判斷", res[F.HOLD_INCOMPLETE].reason)

    def test_bad_id_fails(self):
        self.lab.at(5, lambda: self.lab.server.add(bad_id=True))
        self.lab.post_at(10)
        self.check16(PASS, FAIL, FAIL)

    def test_baseline_unreadable_fails_but_power_on_is_judged(self):
        self.lab.server.add(bad_id=True)
        self.lab.post_at(10)
        self.check16(PASS, FAIL, FAIL)

    def test_journal_unreadable_while_held_fails_incomplete_only(self):
        real, down = self.lab.server.get, [False]

        def get(*a, **kw):
            if down[0]:
                raise TransportError("逾時")
            return real(*a, **kw)
        self.lab.server.get = get
        self.lab.at(8.5, down.__setitem__, 0, True)
        self.lab.at(10.1, down.__setitem__, 0, False)    # 放行後的前幾次讀不到不算失敗
        self.lab.post_at(10)
        res = self.check16(PASS, FAIL, PASS)
        self.assertIn("沒有回應", res[F.HOLD_INCOMPLETE].reason)

    def test_power_on_failure_blocks_the_rest(self):
        self.lab.override = lambda t: dict(redfish=Off)
        self.check16(FAIL, BLOCKED, BLOCKED)
        self.lab = PostLab()
        self.lab.redfish.routes[RESET_PATH] = (500, None)
        res = self.check16(FAIL, BLOCKED, BLOCKED)
        self.assertIn("HTTP 500", res[F.HOLD_POWER_ON].reason)

    def test_bmc_lost_after_release_is_blocked(self):
        self.lab.na(3)
        self.check16(PASS, BLOCKED, BLOCKED)


# ---------------------------------------------------------------- AC-17

class ResetLab(FaultLab):
    """第 0.5 秒（起始狀態帶到時）送 mc reset cold。"""

    def __init__(self, reset=10.2, na=(10.4, 70), guard=47.2):
        super().__init__(On)
        if reset is not None:
            self.at(reset, self.board.simulate_qemu_reset)
        if guard is not None:
            self.at(guard, self.board.end_guard)
        if na:
            self.na(*na)


class ResetTests(unittest.TestCase):
    def check17(self, lab, maintained, recovery, *more):
        self.lab = lab
        res = lab.run(RESET, *more)
        self.m, self.r = res[F.RESET_MAINTAINED], res[F.RESET_RECOVERY]
        self.assertEqual((self.m.status, self.r.status), (maintained, recovery), res)
        self.assertFalse(lab.poller.outage_expected)

    def outage(self):
        v = self.lab.runner.data.bmc_reset_outage_s
        return None if v is None else round(v, 3)

    def test_normal(self):
        self.check17(ResetLab(), PASS, PASS)
        self.assertEqual(self.outage(), 60.0)     # 第 10.0 秒那輪結束 → 第 70.0 秒那輪結束
        self.assertEqual(round(self.r.extra["bmc_reset_outage_s"], 3), 60.0)
        self.assertEqual(round(self.r.start - self.lab.t0, 3), 0.5)
        self.assertEqual(len(self.lab.ipmi.calls_of("cold_reset")), 1)

    def test_responding_before_reset_is_not_recovery(self):
        self.check17(ResetLab(), PASS, PASS)
        self.assertGreaterEqual(self.lab.t, 70)

    def test_responding_after_reset_before_guard_end_is_not_recovery(self):
        self.check17(ResetLab(na=(15, 70)), PASS, PASS)
        self.assertEqual(self.outage(), 55.5)     # 第 14.5 秒那輪是最後一個成功輪次
        self.assertGreaterEqual(self.lab.t, 70)

    def test_both_sources_needed_for_recovery(self):
        lab = ResetLab()
        lab.na(70, 80, ("redfish",))
        self.check17(lab, PASS, PASS)
        self.assertEqual(self.outage(), 70.0)

    def test_no_reset_within_60_seconds(self):
        self.check17(ResetLab(reset=61, na=None, guard=70), BLOCKED, FAIL)
        self.assertEqual(self.lab.t, 60.5)
        self.assertIn("BMC 重置", self.r.reason)
        self.assertIn("沒有重開", self.m.reason)
        self.assertIsNone(self.outage())

    def test_over_300_seconds_fails_even_while_na(self):
        self.check17(ResetLab(na=(10.4, FOREVER)), BLOCKED, FAIL)
        self.assertEqual(self.lab.t, 300.5)       # 正在 NA 也不再等
        self.assertIn("300 秒", self.r.reason)
        self.assertIsNone(self.outage())

    def test_guard_never_ends_fails_at_300(self):
        self.check17(ResetLab(na=None, guard=None), BLOCKED, FAIL)
        self.assertEqual(self.lab.t, 300.5)

    def test_lost_counts_from_zero_after_failure(self):
        def wait(ctx):
            with ctx.check("next"):
                ctx.sleep(60)
        lab = ResetLab(reset=None, na=(10.4, FOREVER), guard=None)
        self.check17(lab, BLOCKED, FAIL, Scenario("next", [("next", "", "")], None, wait))
        res = lab.runner.result_of("next")
        self.assertIs(res.status, BLOCKED)
        self.assertTrue(10 <= res.duration <= 11, res.duration)

    def test_exception_reenables_lost(self):
        lab = ResetLab()
        lab.ipmi.fail("cold_reset", RuntimeError("x"))
        self.check17(lab, FAIL, BLOCKED)
        self.assertIn("工具錯誤", self.m.reason)

    def test_no_reply_to_command_is_not_failure(self):
        lab = ResetLab()
        lab.ipmi.fail("cold_reset", TransportError("逾時"))
        self.check17(lab, PASS, PASS)

    def test_command_rejected_fails(self):
        lab = ResetLab(reset=None, na=None, guard=None)
        lab.ipmi.fail("cold_reset", ReadError("mc reset cold 被 BMC 拒絕"))
        self.check17(lab, BLOCKED, FAIL)
        self.assertIn("拒絕", self.r.reason)

    def test_power_off_during_reset_fails_maintained(self):
        for t in (2, 30):                          # 重置前、重置後都算
            with self.subTest(t):
                lab = ResetLab()
                lab.at(t, lab.board.simulate_power_off, "forced")
                lab.at(t + 1, lab.board.simulate_power_on)
                self.check17(lab, FAIL, PASS)
                self.assertIn("forced", self.m.reason)

    def test_power_off_and_never_recovers_fails_maintained(self):
        lab = ResetLab(na=(10.4, FOREVER))
        lab.at(30, lab.board.simulate_power_off, "forced")
        self.check17(lab, FAIL, FAIL)

    def test_not_converged_after_recovery_fails(self):
        lab = ResetLab()
        lab.override = lambda t: dict(redfish=Off) if t >= 70 else None
        self.check17(lab, PASS, FAIL)
        self.assertEqual(round(self.lab.t, 1), 85.3)   # 恢復輪次結束後 15 秒
        self.assertEqual(self.outage(), 60.0)

    def test_lost_again_after_recovery_is_blocked(self):
        lab = ResetLab()
        lab.override = lambda t: dict(redfish=Off) if t >= 70 else None
        lab.na(72)
        self.check17(lab, PASS, BLOCKED)
        self.assertIn("失聯", self.r.reason)

    def test_board_lost_blocks_both(self):
        lab = ResetLab()
        lab.at(30, lab.board.die)
        self.check17(lab, BLOCKED, BLOCKED)

    def test_guard_end_must_follow_the_last_reset(self):
        R, G = EventKind.QEMU_RESET, EventKind.GUARD_END
        for events, want in (([], None), ([(1, G)], None), ([(1, R)], None), ([(1, R), (2, G)], 2),
                             ([(1, R), (2, G), (3, R)], None), ([(1, R), (2, G), (3, R), (4, G)], 4)):
            with self.subTest(events):
                self.assertEqual(F._guard_end([BoardEvent(t, k) for t, k in events]), want)


if __name__ == "__main__":
    unittest.main()
