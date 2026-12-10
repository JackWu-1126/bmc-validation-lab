"""types.py 和 tests/fakes.py 的基本測試。"""
import itertools
import json
import unittest
from xml.sax.saxutils import escape

from bmclab import types as T
from bmclab.types import (
    Board, BoardEvent, CheckBlocked, CheckFailed, Clock, EventKind, Ipmi,
    JournalReader, JournalRotated, Outcome, Poller, ReadError, Redactor, Redfish,
    Round, RoundSource, State, Status, TestResult, TransportError, exit_code,
)
from tests.fakes import (
    FakeBoard, FakeClock, FakeIpmi, FakeJournalReader, FakeRedactor, FakeRedfish,
    FakeRoundSource, RoundSpec, make_sample_report,
)


def res(status, name="t"):
    return TestResult(name, "標題", "AC-1", status)


class ExitCodeTest(unittest.TestCase):
    def test_all_pass_is_0(self):
        self.assertEqual(exit_code("completed", [res("pass"), res("pass")]), 0)

    def test_observe_does_not_affect(self):
        self.assertEqual(exit_code("completed", [res("pass"), res("observe")]), 0)
        self.assertEqual(exit_code("completed", [res("observe")]), 0)

    def test_known_only_is_3(self):
        self.assertEqual(exit_code("completed", [res("known")]), 3)
        self.assertEqual(exit_code("completed", [res("pass"), res("known"), res("observe")]), 3)

    def test_fail_is_1(self):
        self.assertEqual(exit_code("completed", [res("fail")]), 1)

    def test_blocked_is_1(self):
        self.assertEqual(exit_code("completed", [res("blocked")]), 1)

    def test_fail_or_blocked_beats_known(self):
        self.assertEqual(exit_code("completed", [res("known"), res("fail")]), 1)
        self.assertEqual(exit_code("completed", [res("known"), res("blocked")]), 1)

    def test_not_ready_is_2_whatever_the_results(self):
        for results in ([], [res("pass")], [res("fail")], [res("known")], [res("blocked")]):
            self.assertEqual(exit_code("not_ready", results), 2)

    def test_interrupted_is_1_whatever_the_results(self):
        for results in ([], [res("pass")], [res("known")], [res("observe")], [res("fail")]):
            self.assertEqual(exit_code("interrupted", results), 1)

    def test_completed_with_no_results_is_1(self):
        # 補充規則：什麼都沒測不能算全部通過
        self.assertEqual(exit_code("completed", []), 1)

    def test_every_status_combination(self):
        statuses = [s.value for s in Status]
        for n in range(1, len(statuses) + 1):
            for combo in itertools.combinations(statuses, n):
                want = 1 if ("fail" in combo or "blocked" in combo) else (3 if "known" in combo else 0)
                self.assertEqual(exit_code("completed", [res(s) for s in combo]), want, combo)

    def test_accepts_enums_and_rejects_unknown(self):
        self.assertEqual(exit_code(Outcome.COMPLETED, [res(Status.PASS)]), 0)
        with self.assertRaises(ValueError):
            exit_code("done", [res("pass")])

    def test_meanings_cover_all_codes(self):
        self.assertEqual(set(T.EXIT_MEANINGS), {0, 1, 2, 3})


class TypesTest(unittest.TestCase):
    def test_bad_enum_values_rejected(self):
        with self.assertRaises(ValueError):
            res("passed")
        with self.assertRaises(ValueError):
            BoardEvent(0.0, "boom")
        with self.assertRaises(ValueError):
            Round(0, 0.0, 0.1, "On", "On", "On", "Maybe")

    def test_str_enums_equal_plain_strings(self):
        self.assertEqual(Status.PASS, "pass")
        self.assertEqual(State.On, "On")
        self.assertEqual(res("known").status, Status.KNOWN)

    def test_round_duration_and_coercion(self):
        r = Round(1, 10.0, 10.4, "On", "Off", "On", "On")
        self.assertAlmostEqual(r.duration, 0.4)
        self.assertIs(r.redfish, State.Off)

    def test_exceptions(self):
        e = CheckFailed("原因", finding="f", expected="a", actual="b")
        self.assertEqual((e.reason, e.finding, e.expected, e.actual), ("原因", "f", "a", "b"))
        self.assertIsNone(CheckFailed("x").finding)
        self.assertEqual(CheckBlocked("為何").reason, "為何")
        self.assertTrue(issubclass(JournalRotated, ReadError))
        self.assertFalse(issubclass(TransportError, ReadError))
        for exc in (T.BmcLost, T.BoardLost, TransportError, ReadError):
            self.assertTrue(issubclass(exc, Exception))


class FakeClockTest(unittest.TestCase):
    def test_sleep_advances_time(self):
        c = FakeClock(10.0)
        c.sleep(2.5)
        self.assertEqual(c.now(), 12.5)

    def test_every_runs_on_schedule_in_same_thread(self):
        c = FakeClock(0.0)
        seen = []
        c.every(0.5, lambda: seen.append(c.now()))
        c.sleep(2.0)
        self.assertEqual(seen, [0.5, 1.0, 1.5, 2.0])
        self.assertEqual(c.now(), 2.0)

    def test_every_sees_exact_time_across_sleeps(self):
        c = FakeClock(0.0)
        seen = []
        c.every(0.5, lambda: seen.append(c.now()))
        for _ in range(10):
            c.sleep(0.3)
        self.assertEqual(seen, [0.5, 1.0, 1.5, 2.0, 2.5])

    def test_every_immediate(self):
        c = FakeClock(0.0)
        seen = []
        c.every(1.0, lambda: seen.append(c.now()), immediate=True)
        c.sleep(0.0)
        self.assertEqual(seen, [0.0])

    def test_sleep_inside_callback_raises(self):
        c = FakeClock()
        c.every(0.5, lambda: c.sleep(0.1))
        with self.assertRaises(RuntimeError):
            c.sleep(1.0)
        # 出錯後仍可繼續使用
        c.sleep(0.0)

    def test_same_time_runs_in_registration_order(self):
        c = FakeClock(0.0)
        seen = []
        c.every(1.0, lambda: seen.append("a"))
        c.every(1.0, lambda: seen.append("b"))
        c.sleep(2.0)
        self.assertEqual(seen, ["a", "b", "a", "b"])

    def test_after_runs_once_and_cancel_works(self):
        c = FakeClock(0.0)
        seen = []
        c.after(1.0, lambda: seen.append("once"))
        t = c.after(1.0, lambda: seen.append("cancelled"))
        t.cancel()
        c.sleep(5.0)
        self.assertEqual(seen, ["once"])

    def test_every_cancel(self):
        c = FakeClock(0.0)
        seen = []
        t = c.every(1.0, lambda: seen.append(c.now()))
        c.sleep(2.0)
        t.cancel()
        c.sleep(2.0)
        self.assertEqual(seen, [1.0, 2.0])

    def test_deterministic(self):
        def run():
            c = FakeClock(0.0)
            out = []
            c.every(0.5, lambda: out.append(c.now()))
            c.after(0.7, lambda: out.append(-c.now()))
            c.sleep(2.0)
            return out
        self.assertEqual(run(), run())

    def test_bad_arguments(self):
        c = FakeClock()
        with self.assertRaises(ValueError):
            c.sleep(-1)
        with self.assertRaises(ValueError):
            c.every(0, lambda: None)


class FakeBoardTest(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock(0.0)
        self.board = FakeBoard(self.clock)

    def test_power_on_then_post_complete_after_delay(self):
        self.board.simulate_power_on()
        s = self.board.snapshot()
        self.assertEqual((s.power, s.post_done, s.pwrok), (State.On, False, True))
        self.clock.sleep(3.0)
        self.assertTrue(self.board.snapshot().post_done)
        kinds = [e.kind for e in self.board.events]
        self.assertEqual(kinds, [EventKind.POWER_ON, EventKind.POST_COMPLETE])

    def test_hold_post_blocks_until_release(self):
        self.board.hold_post()
        self.board.simulate_power_on()
        self.clock.sleep(10.0)
        self.assertFalse(self.board.snapshot().post_done)
        self.board.release_post()
        self.clock.sleep(3.0)
        self.assertTrue(self.board.snapshot().post_done)

    def test_drop_pwrok_turns_off_with_fault_event(self):
        self.board.simulate_power_on()
        self.clock.sleep(4.0)
        self.board.drop_pwrok()
        s = self.board.snapshot()
        self.assertEqual((s.power, s.pwrok, s.post_done), (State.Off, False, False))
        self.assertEqual(self.board.events[-1].kind, EventKind.POWER_OFF)
        self.assertEqual(self.board.events[-1].detail, "fault")

    def test_events_since_is_inclusive(self):
        self.board.simulate_power_on()
        self.clock.sleep(5.0)
        self.assertEqual(len(self.board.events_since(0.0)), 2)
        self.assertEqual([e.kind for e in self.board.events_since(3.0)], [EventKind.POST_COMPLETE])
        self.assertEqual(self.board.events_since(3.1), [])

    def test_reset_pulse_and_qemu_reset(self):
        self.board.simulate_power_on()
        self.clock.sleep(4.0)
        self.board.simulate_reset()
        self.assertFalse(self.board.snapshot().post_done)
        self.clock.sleep(3.0)
        self.assertTrue(self.board.snapshot().post_done)
        self.board.simulate_qemu_reset()
        self.assertTrue(self.board.snapshot().guard)
        self.board.end_guard()
        self.assertFalse(self.board.snapshot().guard)

    def test_temperature_and_lifecycle_and_die(self):
        self.board.set_temperature(54.5)
        self.assertEqual(self.board.temperatures, [54.5])
        self.board.stop()
        self.assertFalse(self.board.snapshot().alive)
        self.board.start()
        self.assertTrue(self.board.snapshot().alive)
        self.board.die("斷線")
        s = self.board.snapshot()
        self.assertEqual((s.alive, s.error), (False, "斷線"))

    def test_power_off_while_post_pending_cancels_post(self):
        self.board.simulate_power_on()
        self.board.simulate_power_off("forced")
        self.clock.sleep(10.0)
        self.assertFalse(self.board.snapshot().post_done)
        self.assertEqual(self.board.events[-1].detail, "forced")

    def test_fail_injection_and_call_log(self):
        self.board.fail("drop_pwrok", RuntimeError("壞了"))
        with self.assertRaises(RuntimeError):
            self.board.drop_pwrok()
        self.board.drop_pwrok()  # 只失敗一次
        self.assertEqual(len(self.board.calls_of("drop_pwrok")), 2)


class FakeClientsTest(unittest.TestCase):
    def test_ipmi(self):
        ipmi = FakeIpmi(power=State.On)
        self.assertEqual(ipmi.power_status(1.0), State.On)
        ipmi.power = lambda: State.Off
        self.assertEqual(ipmi.power_status(1.0), State.Off)
        self.assertTrue(ipmi.try_password("good-pass"))
        self.assertFalse(ipmi.try_password("bad"))
        ipmi.fail("power_status", TransportError("逾時"), times=2)
        for _ in range(2):
            with self.assertRaises(TransportError):
                ipmi.power_status(1.0)
        ipmi.power_status(1.0)

    def test_redfish(self):
        rf = FakeRedfish({"/a": (200, {"x": 1}), "/b": lambda m, p, body, auth: (201, {"m": m, "body": body})})
        self.assertEqual(rf.get("/a", 1.0), (200, {"x": 1}))
        self.assertEqual(rf.get("/missing", 1.0), (404, {}))
        self.assertEqual(rf.post("/b", {"k": 1}, 1.0), (201, {"m": "POST", "body": {"k": 1}}))
        rf.fail("get", TransportError("連不上"), times=None)
        with self.assertRaises(TransportError):
            rf.get("/a", 1.0)
        self.assertEqual(rf.calls_of("post")[0][1], "/b")

    def test_journal_mark_and_read_since(self):
        j = FakeJournalReader()
        j.append("舊的", 1.0)
        m = j.mark()
        self.assertEqual((m.position, m.seq, m.boot_id), (0, 1, "boot0"))
        j.append("新的一", 2.0)
        j.append("新的二", 3.0)
        self.assertEqual([e.message for e in j.read_since(m)], ["新的一", "新的二"])
        self.assertEqual([e.message for e in j.read_since(m, before=1)], ["舊的", "新的一", "新的二"])

    def test_journal_empty_mark_and_rotation(self):
        j = FakeJournalReader()
        m0 = j.mark()
        self.assertEqual((m0.position, m0.id, m0.seq), (-1, "", -1))
        for i in range(5):
            j.append(f"m{i}")
        self.assertEqual(len(j.read_since(m0)), 5)
        m = j.mark()
        j.append("after")
        j.rotate(keep_last=3)  # 丟掉最舊的 3 筆，標記（位置 4）仍在
        self.assertEqual([e.message for e in j.read_since(m)], ["after"])
        j.rotate(keep_last=0)
        with self.assertRaises(JournalRotated):
            j.read_since(m)

    def test_journal_id_decodes_to_cursor(self):
        import base64
        j = FakeJournalReader()
        e = j.append("x", seq=0x1f)
        cursor = base64.b64decode(e.id).decode()
        self.assertIn("i=1f;", cursor)
        self.assertIn("b=boot0;", cursor)

    def test_redactor(self):
        r = FakeRedactor()
        r.add("p&<\"")
        self.assertEqual(r.redact("pw=p&<\" ok"), "pw=*** ok")


class FakeRoundSourceTest(unittest.TestCase):
    def test_default_script_and_na(self):
        c = FakeClock(0.0)
        src = FakeRoundSource(c, script={1: RoundSpec(ipmi=State.NA, duration=0.9)})
        r0 = src.read(0)
        self.assertEqual((r0.ipmi, r0.redfish, r0.seq, r0.start), (State.On, State.On, 0, 0.0))
        c.sleep(0.5)
        r1 = src.read(1)
        self.assertEqual((r1.ipmi, r1.raw["ipmi"], r1.start), (State.NA, "", 0.5))
        self.assertAlmostEqual(r1.duration, 0.9)
        self.assertEqual(src.reads, [0, 1])

    def test_time_dependent_default(self):
        c = FakeClock(0.0)
        src = FakeRoundSource(c, default=lambda seq, now: RoundSpec(redfish=State.Off if now >= 1.0 else State.On))
        self.assertEqual(src.read(0).redfish, State.On)
        c.sleep(1.0)
        self.assertEqual(src.read(1).redfish, State.Off)

    def test_driven_by_clock_every_without_threads(self):
        c = FakeClock(0.0)
        src = FakeRoundSource(c)
        got = []
        c.every(0.5, lambda: got.append(src.read(len(got))))
        c.sleep(5.0)
        self.assertEqual([r.seq for r in got], list(range(10)))


class ProtocolConformanceTest(unittest.TestCase):
    def test_fakes_satisfy_protocols(self):
        c = FakeClock()
        self.assertIsInstance(c, Clock)
        self.assertIsInstance(FakeBoard(c), Board)
        self.assertIsInstance(FakeIpmi(), Ipmi)
        self.assertIsInstance(FakeRedfish(), Redfish)
        self.assertIsInstance(FakeJournalReader(), JournalReader)
        self.assertIsInstance(FakeRedactor(), Redactor)
        self.assertIsInstance(FakeRoundSource(c), RoundSource)

    def test_poller_protocol_is_checkable(self):
        class P:
            def step(self): ...
            def rounds(self): return []
            def lost(self): return False
            def expected_outage(self): ...
        self.assertIsInstance(P(), Poller)
        self.assertNotIsInstance(object(), Poller)


class SampleReportTest(unittest.TestCase):
    def setUp(self):
        self.rep = make_sample_report()

    def test_all_five_statuses_present(self):
        self.assertEqual({r.status for r in self.rep.results}, set(Status))

    def test_windows_of_both_kinds_with_samples(self):
        self.assertEqual({w.kind for w in self.rep.windows}, {T.WindowKind.MISMATCH, T.WindowKind.NO_DATA})
        for w in self.rep.windows:
            self.assertTrue(w.samples)
            self.assertGreater(w.length, 0)
        mismatch = next(w for w in self.rep.windows if w.kind is T.WindowKind.MISMATCH)
        self.assertTrue(any(s.ipmi != s.redfish for s in mismatch.samples))
        nodata = next(w for w in self.rep.windows if w.kind is T.WindowKind.NO_DATA)
        self.assertTrue(all(State.NA in (s.ipmi, s.redfish) for s in nodata.samples))

    def test_cycles_have_success_and_failure(self):
        self.assertEqual({c.ok for c in self.rep.cycles}, {True, False})

    def test_all_event_kinds_and_power_off_details(self):
        self.assertEqual({e.kind for e in self.rep.board_events}, set(EventKind))
        self.assertEqual({e.detail for e in self.rep.board_events if e.kind is EventKind.POWER_OFF},
                         {"soft", "forced", "fault"})

    def test_exit_code_consistent(self):
        self.assertEqual(self.rep.exit_code, exit_code(self.rep.outcome, self.rep.results))
        self.assertEqual(self.rep.exit_meaning, T.EXIT_MEANINGS[self.rep.exit_code])

    def test_rounds_sorted_and_cover_windows(self):
        starts = [r.start for r in self.rep.rounds]
        self.assertEqual(starts, sorted(starts))
        self.assertGreaterEqual(len(self.rep.rounds), 40)
        self.assertTrue(self.rep.rounds[0].start >= self.rep.mono_start)

    def test_text_has_special_characters_and_chinese(self):
        blob = json.dumps(
            [r.reason for r in self.rep.results] + [c.response for c in self.rep.commands]
            + self.rep.warnings, ensure_ascii=False)
        for ch in "<&\"中":
            self.assertIn(ch if ch != '"' else '\\"', blob)
        self.assertNotEqual(escape("<&>"), "<&>")

    def test_fresh_object_each_call(self):
        a, b = make_sample_report(), make_sample_report()
        a.results.append(res("pass"))
        self.assertEqual(len(b.results), 5)

    def test_env_and_extras(self):
        self.assertTrue(self.rep.env.sha_ok)
        self.assertIsNotNone(self.rep.bmc_reset_outage_s)
        self.assertTrue(self.rep.console_log_path)
        self.assertTrue(self.rep.commands)


if __name__ == "__main__":
    unittest.main()
