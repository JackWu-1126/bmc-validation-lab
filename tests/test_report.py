"""報告測試：AC-13（3 萬輪、保留最慢值）、AC-24（junit.xml 與摘要一致）、AC-25（沒有外部資源）。"""
from __future__ import annotations

import csv
import io
import json
import re
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from bmclab import report as rp
from bmclab.types import (EXIT_MEANINGS, CycleStat, EnvInfo, Outcome, Round, RunReport, State, Status,
                          TestResult, Window, WindowKind, CommandRecord, BoardEvent, exit_code)
from bmclab.clients import CommandRecorder
from tests.fakes import FakeRedactor, make_sample_report

EXTERNAL = re.compile(r"(?i)(\bsrc\s*=|\bhref\s*=|url\s*\(|@import|xmlns)")
ENV = EnvInfo("img.mtd", "ab" * 32, True, "8.2.2", "2.13", "2.13")


def make_rounds(n: int, t0: float = 1000.0, slow: dict[int, float] | None = None) -> list[Round]:
    out = []
    for i in range(n):
        t = t0 + i * 0.5
        d = (slow or {}).get(i, 0.3)
        out.append(Round(i, t, t + d, State.On, State.On, State.On, State.On,
                         {"ipmi": "Chassis Power is on", "redfish": "On", "power": "On", "pwrok": "On"}))
    return out


def make_report(results=None, rounds=None, outcome=Outcome.COMPLETED, **kw) -> RunReport:
    results = results or []
    code = exit_code(outcome, results)
    return RunReport(wall_start=1_790_000_000.0, duration=100.0, outcome=outcome, exit_code=code,
                     exit_meaning=EXIT_MEANINGS[code], env=ENV, results=results, rounds=rounds or [],
                     mono_start=1000.0, **kw)


def tr(name, status, start=1000.0, end=1010.0, **kw) -> TestResult:
    return TestResult(name, f"{name} 的說明", "AC-1", status, start=start, end=end, **kw)


def summary_numbers(html_text: str) -> tuple[int, int, int]:
    m = re.search(r"tests=(\d+)\s+failures=(\d+)[^s]*skipped=(\d+)", html_text)
    assert m, "摘要裡找不到 junit 對照"
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


class WriteReportTest(unittest.TestCase):
    def test_writes_all_files(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            res = rp.write_report(make_sample_report(), d)
            self.assertEqual(set(res), set(rp.FILES))
            self.assertTrue(all(v is None for v in res.values()), res)
            for name in rp.FILES:
                self.assertTrue((Path(d) / name).stat().st_size > 0, name)

    def test_one_file_failure_does_not_stop_others(self) -> None:
        with tempfile.TemporaryDirectory() as d, mock.patch.object(rp, "render_html", side_effect=RuntimeError("boom")):
            res = rp.write_report(make_sample_report(), d)
            self.assertIn("boom", res["report.html"] or "")
            for name in rp.FILES[1:]:
                self.assertIsNone(res[name], name)
                self.assertTrue((Path(d) / name).exists(), name)
            self.assertFalse((Path(d) / "report.html").exists())

    def test_not_ready_and_interrupted_render(self) -> None:
        for outcome in (Outcome.NOT_READY, Outcome.INTERRUPTED):
            rep = make_report(outcome=outcome, warnings=["警告"])
            with tempfile.TemporaryDirectory() as d:
                res = rp.write_report(rep, d)
                self.assertTrue(all(v is None for v in res.values()), res)
                text = (Path(d) / "report.html").read_text(encoding="utf-8")
                self.assertIn("BMC 驗證報告", text)
                suite = ET.parse(Path(d) / "junit.xml").getroot()
                self.assertEqual(suite.get("tests"), "0")
                self.assertEqual(suite.find("system-out").text.split("；")[0], f"outcome={outcome}")
        self.assertIn("沒有在期限內就緒", rp.render_html(make_report(outcome=Outcome.NOT_READY)))
        self.assertIn("被中斷", rp.render_html(make_report(outcome=Outcome.INTERRUPTED)))


class WindowOfTestTest(unittest.TestCase):
    def test_window_is_split_by_test(self) -> None:
        """跨測項的時間窗按測項時間切開；只沾到邊、沒有任何一輪在裡面的不算。"""
        def r(seq, t, ipmi):
            return Round(seq, t, t + 0.3, ipmi, State.On, State.On, State.On)
        samples = (r(0, 1004.8, State.Off), r(1, 1005.3, State.NA))
        rep = make_report([tr("a", Status.PASS, 1000.0, 1005.0), tr("b", Status.PASS, 1005.0, 1005.6),
                           tr("c", Status.PASS, 1005.6, 1010.0)],
                          windows=[Window(WindowKind.MISMATCH, 1004.8, 1005.8, samples)])
        c = rp._Ctx(rep)
        got = [[(w.kind, w.start, w.end, len(w.samples)) for w in c.win_by_test[id(x)]] for x in rep.results]
        self.assertEqual(got, [[(WindowKind.MISMATCH, 1004.8, 1005.0, 1)],
                               [(WindowKind.NO_DATA, 1005.0, 1005.6, 1)], []])
        self.assertEqual(c.mismatch_tests, 1)


class EscapeTest(unittest.TestCase):
    def test_escape_after_redaction_and_no_raw_markup(self) -> None:
        text = rp.render_html(make_sample_report())
        self.assertNotIn("<script>alert", text)
        self.assertIn("&lt;script&gt;alert(&quot;x&amp;y&quot;)&lt;/script&gt;", text)

    def test_control_chars_replaced(self) -> None:
        bad = "a\x00b\x1bc\ud800d￾e￿\tf\n"
        rep = make_report([tr("t", Status.FAIL, reason=bad, expected=bad, actual=bad, evidence=(bad,)),
                           tr("u", Status.BLOCKED, reason=bad),
                           tr("v", Status.OBSERVE, reason=bad)],
                          commands=[CommandRecord(1001, 0.1, "ipmi", bad, bad, "t")])
        suite = ET.fromstring(rp.render_junit(rep))  # 必須能解析
        fail = suite.find("testcase/failure")
        self.assertIn("a?b?c?d?e?", fail.get("message"))
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(all(v is None for v in rp.write_report(rep, d).values()))
            html_text = (Path(d) / "report.html").read_text(encoding="utf-8")
        self.assertNotIn("\x00", html_text)
        self.assertNotIn("\x1b", html_text)
        self.assertIn("a?b?c?d?e?", html_text)

    def test_no_external_resources_even_if_user_text_has_them(self) -> None:
        evil = '<img src="http://x/y"> <a href="http://x"> url(http://x) @import "x" HREF = 1'
        rep = make_report([tr("t", Status.FAIL, reason=evil, evidence=(evil,))],
                          rounds=make_rounds(10),
                          commands=[CommandRecord(1001, 0.1, "redfish", evil, evil, "t")],
                          warnings=[evil])
        text = rp.render_html(rep)
        self.assertIsNone(EXTERNAL.search(text), EXTERNAL.search(text))
        # 顯示的文字仍在（只是等號等字元改成數字實體）
        self.assertIn("http://x", text)

    def test_sample_has_no_xmlns_or_external(self) -> None:
        text = rp.render_html(make_sample_report())
        self.assertIsNone(EXTERNAL.search(text))
        self.assertIn("<svg ", text)
        self.assertNotIn("<script", text.replace("&lt;script", ""))  # 沒有任何真的 script 標籤


class JunitTest(unittest.TestCase):
    def test_structure_and_counts_match_html(self) -> None:
        rep = make_sample_report()
        suite = ET.fromstring(rp.render_junit(rep))
        self.assertEqual(suite.tag, "testsuite")
        cases = suite.findall("testcase")
        self.assertEqual(len(cases), len(rep.results))
        fails = suite.findall("testcase/failure")
        skips = suite.findall("testcase/skipped")
        self.assertEqual((int(suite.get("tests")), int(suite.get("failures")), int(suite.get("skipped"))),
                         (len(cases), len(fails), len(skips)))
        self.assertEqual(summary_numbers(rp.render_html(rep)), (len(cases), len(fails), len(skips)))
        self.assertEqual((len(cases), len(fails), len(skips)), (5, 2, 1))

    def test_failure_prefix_and_other_statuses(self) -> None:
        rep = make_sample_report()
        suite = ET.fromstring(rp.render_junit(rep))
        by = {c.get("name"): c for c in suite.findall("testcase")}
        known = by["fault_pwrok_drop_event_logged"].find("failure")
        self.assertTrue(known.get("message").startswith("[已知發現 KF-1]"))
        plain = by["power_force_off_redfish"].find("failure")
        self.assertNotIn("已知發現", plain.get("message"))
        self.assertIn("IPMI 一直回報 On", plain.text)
        self.assertIn("BMC 失聯", by["fault_bmc_reset_recovery"].find("skipped").get("message"))
        obs = by["power_cycle_when_off_redfish"]
        self.assertIsNone(obs.find("failure"))
        self.assertIsNone(obs.find("skipped"))
        self.assertIn("BMC 回成功但電源沒有動作", obs.find("system-out").text)
        self.assertIsNone(by["info_firmware_version"].find("failure"))

    def test_observe_prefix_appears_once(self) -> None:
        for title in ("觀察：關機時送 PowerCycle", "關機時送 PowerCycle"):
            with self.subTest(title):
                r = TestResult("t", title, "AC-12", Status.OBSERVE, start=1000.0, end=1001.0, reason="x")
                out = ET.fromstring(rp.render_junit(make_report([r]))).find("testcase/system-out").text
                self.assertEqual(out.splitlines()[0], "觀察：關機時送 PowerCycle")

    def test_counts_for_arbitrary_mix(self) -> None:
        sts = [Status.PASS] * 3 + [Status.FAIL] * 2 + [Status.KNOWN] + [Status.BLOCKED] * 4 + [Status.OBSERVE]
        rep = make_report([tr(f"t{i}", s) for i, s in enumerate(sts)])
        suite = ET.fromstring(rp.render_junit(rep))
        self.assertEqual((suite.get("tests"), suite.get("failures"), suite.get("skipped")), ("11", "3", "4"))
        self.assertEqual(summary_numbers(rp.render_html(rep)), (11, 3, 4))


class SummaryTest(unittest.TestCase):
    def test_summary_counts_and_mismatch_tests(self) -> None:
        text = rp.render_html(make_sample_report())
        for label in ("通過（pass）", "失敗（fail）", "已知發現（known）", "無法執行（blocked）", "觀察（observe）"):
            m = re.search(r'<div class="n">(\d+)</div><div class="l">[^<]*' + re.escape(label), text)
            self.assertTrue(m and m.group(1) == "1", label)
        m = re.search(r'<div class="n">(\d+)</div><div class="l">有不一致時間窗的測項', text)
        self.assertEqual(m.group(1), "1")  # 只有 mismatch 的測項算；no_data 不算
        self.assertIn("120.5s", text)
        self.assertIn("exit code", text)

    def test_no_data_window_not_counted(self) -> None:
        rounds = make_rounds(20)
        w = Window(WindowKind.NO_DATA, rounds[2].start, rounds[5].start, tuple(rounds[2:5]))
        rep = make_report([tr("t", Status.PASS)], rounds=rounds, windows=[w])
        m = re.search(r'<div class="n">(\d+)</div><div class="l">有不一致時間窗的測項', rp.render_html(rep))
        self.assertEqual(m.group(1), "0")

    def test_finding_section_marks_known_or_not(self) -> None:
        text = rp.render_html(make_sample_report())
        self.assertIn("已知發現 KF-1", text)
        self.assertIn("新的失敗（不是已知發現）", text)
        for word in ("預期", "實際", "證據"):
            self.assertIn(word, text)

    def test_sections_present(self) -> None:
        text = rp.render_html(make_sample_report())
        for h in ("發現的問題", "環境", "測項", "時間軸", "壓力回歸統計", "原始檔案", "最慢的", "相關指令紀錄",
                  "主機板模擬器事件", "logs/qemu-console.log"):
            self.assertIn(h, text)
        self.assertIn("成功次數", text)
        self.assertIn("2 / 3", text)

    def test_sha_mismatch_warning(self) -> None:
        rep = make_report([tr("t", Status.PASS)])
        rep.env = EnvInfo("img.mtd", "cd" * 32, False, "8.2.2")
        self.assertIn("和設定檔的預期值不符", rp.render_html(rep))
        self.assertNotIn("和設定檔的預期值不符", rp.render_html(make_report([tr("t", Status.PASS)])))


class TimelineTest(unittest.TestCase):
    def test_csv_one_row_per_round_with_wall_time(self) -> None:
        rounds = make_rounds(7)
        rep = make_report([tr("t", Status.PASS, 1000.0, 1002.0)], rounds=rounds)
        rows = list(csv.DictReader(io.StringIO(rp.render_timeline_csv(rep))))
        self.assertEqual(len(rows), 7)
        got = datetime.fromisoformat(rows[2]["wall_time_utc"])
        want = datetime.fromtimestamp(1_790_000_000.0 + 1.0, tz=timezone.utc)
        self.assertEqual(got, want)  # 牆上時間 = wall_start + (t - mono_start)
        self.assertEqual(rows[0]["test"], "t")
        self.assertEqual(rows[6]["test"], "")

    def test_csv_window_column(self) -> None:
        rounds = make_rounds(10)
        w = Window(WindowKind.MISMATCH, rounds[3].start, rounds[6].start, tuple(rounds[3:6]))
        rows = list(csv.DictReader(io.StringIO(rp.render_timeline_csv(make_report(rounds=rounds, windows=[w])))))
        self.assertEqual([r["window"] for r in rows], [""] * 3 + ["mismatch"] * 3 + [""] * 4)

    def test_jsonl_and_board_log(self) -> None:
        rep = make_sample_report()
        lines = rp.render_commands_jsonl(rep).splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(json.loads(lines[1])["test"], "power_force_off_redfish")
        log = rp.render_board_log(rep).splitlines()
        self.assertEqual(len(log), len(rep.board_events))
        self.assertIn("power_off forced", log[2])

    def test_na_rounds_use_distinct_class(self) -> None:
        text = rp.render_html(make_sample_report())
        self.assertIn('class="bar-na"', text)
        self.assertIn('class="cap"', text)
        self.assertIn("上限 0.9s", text)

    def test_every_round_drawn_when_under_threshold(self) -> None:
        for n, per_round in ((rp.BUCKET_THRESHOLD, True), (rp.BUCKET_THRESHOLD + 1, False)):
            text = rp.render_html(make_report(rounds=make_rounds(n)))
            drawn = len(re.findall(r'<line class="bar(?:-na)?"', text))
            if per_round:
                self.assertEqual(drawn, n)
                self.assertNotIn("每格代表", text)
            else:
                self.assertEqual(drawn, 0)
                self.assertIn("每格代表 3 輪，共 2001 輪", text)


class SourceColumnTest(unittest.TestCase):
    """四個值各不相同，哪一欄寫成別人的值都看得出來（AC-13 的證據）。"""

    VALUES = ["On", "Off", "Transition", "NA"]   # IPMI、Redfish、實際電源、PWROK

    def setUp(self) -> None:
        self.raw = {k: f"原始 {k}" for k in ("ipmi", "redfish", "power", "pwrok")}
        self.r = Round(0, 1000.0, 1000.3, *map(State, self.VALUES), self.raw)
        self.w = Window(WindowKind.MISMATCH, 1000.0, 1000.3, (self.r,))
        self.rep = make_report(rounds=[self.r], windows=[self.w])
        self.c = rp._Ctx(self.rep)

    def test_csv(self) -> None:
        [row] = csv.DictReader(io.StringIO(rp.render_timeline_csv(self.rep)))
        self.assertEqual([row[k] for k in ("ipmi", "redfish", "power", "pwrok")], self.VALUES)
        self.assertEqual({k: row[f"raw_{k}"] for k in self.raw}, self.raw)

    def test_round_title(self) -> None:
        self.assertIn("IPMI=On（原始 ipmi）｜Redfish=Off（原始 redfish）｜實際電源=Transition（原始 power）"
                      "｜PWROK=NA（原始 pwrok）", rp._round_title(self.c, self.r))

    def test_slowest_rounds(self) -> None:
        self.assertIn("IPMI=On／Redfish=Off", rp._timeline_section(self.c))

    def test_round_row_matches_its_head(self) -> None:
        self.assertEqual(dict(zip(rp._ROUND_HEAD[2:], rp._round_row(self.c, self.r)[2:])),
                         dict(zip(["IPMI", "Redfish", "實際電源", "PWROK"], self.VALUES)))

    def test_window_summary(self) -> None:
        self.assertIn("IPMI=On；Redfish=Off；實際電源=Transition；PWROK=NA", rp._windows_table(self.c, [self.w]))

    def test_chart_lanes(self) -> None:
        svg = rp._state_chart(self.c, [self.r], [], 1000.0, 1000.3)
        self.assertEqual(re.findall(r'class="lane"[^>]*>([^<]+)<', svg)[:4], ["IPMI", "Redfish", "實際電源", "PWROK"])
        self.assertEqual(re.findall(r'class="s-(\w+)"', svg), [v.lower() for v in self.VALUES])


class TruncationTest(unittest.TestCase):
    def _report_with_commands(self, n: int) -> RunReport:
        cmds = [CommandRecord(1000.0 + i, 0.1, "ipmi", f"cmd-{i}", f"resp-{i}", "t") for i in range(n)]
        return make_report([tr("t", Status.FAIL, reason="x")], commands=cmds)

    def test_over_30_rows_keeps_first_and_last_15(self) -> None:
        text = rp.render_html(self._report_with_commands(40))
        self.assertIn("… 省略 10 列 …", text)
        self.assertIn("cmd-14<", text.replace("</span>", "<"))
        self.assertNotIn("cmd-15<", text.replace("</span>", "<"))
        self.assertIn("cmd-25<", text.replace("</span>", "<"))
        self.assertNotIn("cmd-24<", text.replace("</span>", "<"))

    def test_30_rows_not_truncated(self) -> None:
        text = rp.render_html(self._report_with_commands(30))
        self.assertNotIn("省略", text)

    def test_long_cell_clipped(self) -> None:
        cmds = [CommandRecord(1001.0, 0.1, "ipmi", "r", "Z" * 5000, "t")]
        text = rp.render_html(make_report([tr("t", Status.FAIL)], commands=cmds))
        self.assertNotIn("Z" * 700, text)
        self.assertIn("省略 4400 字元", text)

    def test_clipped_note_matches_what_is_logged(self) -> None:
        """commands.jsonl 裡的回應也是截斷過的，報告不可以說那裡有完整內容。"""
        logged = []
        recorder = CommandRecorder(FakeRedactor(), logged.append)
        recorder.set_test("t")   # 歸到測項，報告才會列出這個指令
        recorder.record("ipmi", "r", "Z" * 5000, 1001.0, 0.1)
        rep = make_report([tr("t", Status.FAIL)], commands=logged)
        text = rp.render_html(rep)
        self.assertNotIn("完整內容", text)
        self.assertIn("每筆回應也只記錄前 2000 字元", text)
        self.assertIn("每筆回應只記錄前 2000 字元", text)   # 原始檔案那一節
        kept = json.loads(rp.render_commands_jsonl(rep))["response"]
        self.assertEqual(kept.count("Z"), 2000)

    def test_window_samples_truncated(self) -> None:
        rounds = make_rounds(80)
        w = Window(WindowKind.MISMATCH, rounds[0].start, rounds[60].start, tuple(rounds[:60]))
        text = rp.render_html(make_report([tr("t", Status.PASS, 1000.0, 1040.0)], rounds=rounds, windows=[w]))
        self.assertIn("… 省略 30 列 …", text)


class LargeReportTest(unittest.TestCase):
    N = 30000

    @classmethod
    def setUpClass(cls) -> None:
        slow = {12345: 8.123, 20000: 2.5, 100: 1.7}
        rounds = make_rounds(cls.N, slow=slow)
        for i in (777, 778, 779):  # 含 NA 的輪次
            r = rounds[i]
            rounds[i] = Round(i, r.start, r.end, State.NA, State.On, State.On, State.On, r.raw)
        windows = [Window(WindowKind.NO_DATA, rounds[777].start, rounds[780].start, tuple(rounds[777:780]))]
        cycles = [CycleStat(i, i != 7, 4.0, 5.0, 1.0, 12.0 + (i == 3) * 5, "" if i != 7 else "逾時") for i in range(1, 11)]
        results = [tr("info_x", Status.PASS, 1000.0, 1100.0),
                   tr("stress_power_cycle", Status.FAIL, 1100.0, 1000.0 + cls.N * 0.5, reason="第 7 次失敗")]
        cls.rep = make_report(results, rounds=rounds, windows=windows, cycles=cycles)
        t = time.perf_counter()
        with tempfile.TemporaryDirectory() as d:
            res = rp.write_report(cls.rep, d)
            cls.elapsed = time.perf_counter() - t
            cls.res = res
            cls.html = (Path(d) / "report.html").read_text(encoding="utf-8")
            cls.csv_lines = (Path(d) / "timeline.csv").read_text(encoding="utf-8").count("\n")
            cls.html_size = (Path(d) / "report.html").stat().st_size

    def test_fast_and_ok(self) -> None:
        self.assertTrue(all(v is None for v in self.res.values()), self.res)
        self.assertLess(self.elapsed, 2.5)  # 規格上限 5 秒，留一半餘裕給慢機器

    def test_size_reasonable(self) -> None:
        self.assertLess(self.html_size, 3_000_000)

    def test_csv_not_reduced(self) -> None:
        self.assertEqual(self.csv_lines, self.N + 1)

    def test_bucketed_and_slowest_kept(self) -> None:
        self.assertIn(f"每格代表 30 輪，共 {self.N} 輪", self.html)
        self.assertIn("最大 8.123s", self.html)       # 整體統計
        self.assertIn("最大 8.123s", self.html)
        m = re.search(r"最慢的 10 輪.*?</table>", self.html, re.S)
        self.assertTrue(m)
        rows = re.findall(r"<tr><td[^>]*>(\d+)</td>", m.group(0))
        self.assertEqual(len(rows), 10)
        self.assertEqual(rows[:3], ["12345", "20000", "100"])  # 由慢到快
        self.assertIn("8.123s", m.group(0))
        # 那一格的範圍最高點也在圖的提示文字裡
        self.assertIn("最大 8.123s", self.html)

    def test_na_bucket_colored(self) -> None:
        self.assertIn('class="rng-na"', self.html)

    def test_cycle_detail_for_failed_and_slowest(self) -> None:
        self.assertIn("失敗與最慢 3 次循環的逐輪圖", self.html)
        self.assertIn("第 7 次循環（失敗", self.html)
        self.assertIn("第 3 次循環（最慢 3 次之一", self.html)
        self.assertIn("推估", self.html)


if __name__ == "__main__":
    unittest.main()
