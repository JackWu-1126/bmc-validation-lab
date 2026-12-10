"""流程測試：真的用戶端、執行器、報告，加上假 BMC、假主機板、假時鐘。不開機、不連網。"""
from __future__ import annotations

import base64
import html
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

from bmclab import __main__ as cli
from bmclab import session as S
from bmclab.clients import IpmiClient, RedfishClient
from bmclab.config import Config, PreconditionError
from bmclab.preflight import PreflightResult
from bmclab.qemu import Qemu, RunDir
from bmclab.types import BoardLost

from tests.fakes import SAMPLE_KNOWN_FINDING, FakeBmc, FakeBoard, FakeClock

NASTY = 'p&<"w0rd>\'!zZ9'
KF1 = "fault_pwrok_drop_event_logged"
TOTAL = sum(len(sc.tests) for sc in S.SCENARIOS)


class FakeQemu:
    def __init__(self, run: RunDir, console: str) -> None:
        self.run, self.console = run, console
        self.started = self.stopped = False
        self.exit_message = None
        self.pid = 4242

    def start(self) -> None:
        self.started = True
        self.run.console_log.write_text(self.console, encoding="utf-8")

    def early_exit_message(self):
        return self.exit_message

    def stop(self) -> bool:
        self.stopped = True
        return True


class FakePoll:
    def __init__(self, clock: FakeClock, poller) -> None:
        self.clock, self.poller, self.task = clock, poller, None

    def start(self) -> None:
        self.task = self.clock.every(0.5, self.poller.step, immediate=True)

    def stop(self, timeout: float = 2.0) -> bool:
        self.task.cancel()
        return True


class FakeLab:
    """LiveLab 的替身。"""

    scenarios = S.SCENARIOS

    def __init__(self, config: Config, *, ready_after: float = 50.0) -> None:
        self.config = config
        self.clock = FakeClock()
        self.fake_board = FakeBoard(self.clock, alive=False)
        self.bmc = FakeBmc(self.clock, self.fake_board, config.password,
                           ready_at=self.clock.now() + ready_after)
        self.console = "U-Boot\n"
        self.run = None
        self.the_qemu = None

    def run_dir(self):
        self.run = RunDir(self.config.data_dir)
        return self.run

    def qemu(self, run):
        self.the_qemu = FakeQemu(run, self.console)
        return self.the_qemu

    def qemu_version(self):
        return "8.2.2"

    def board(self, run):
        return self.fake_board

    def ipmi(self, recorder):
        return IpmiClient(self.config.user, self.config.password, recorder, runner=self.bmc.runner)

    def redfish(self, recorder):
        return RedfishClient(2443, self.config.user, self.config.password, recorder, opener=self.bmc)

    def round_source(self, ipmi, redfish, board):
        return self.bmc.round_source()

    def poll_thread(self, poller):
        return FakePoll(self.clock, poller)


class Case(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.image = self.dir / "image.mtd"
        self.image.write_bytes(b"original image")
        self.report = self.dir / "report"
        self.lines: list[str] = []
        self.before = signal.getsignal(signal.SIGINT)

    def tearDown(self) -> None:
        self.assertIs(signal.getsignal(signal.SIGINT), self.before, "訊號處理沒有還原")

    def config(self, password: str = NASTY) -> Config:
        return Config(self.dir, "image.mtd", "ab" * 32, "http://x", 2443, 2623,
                      {"KF-1": SAMPLE_KNOWN_FINDING}, "root", password)

    def session(self, *, sha_ok=True, cycles=2, **kw) -> S.Session:
        config = self.config()
        self.lab = FakeLab(config, **kw)
        warnings = () if sha_ok else ("映像檔 sha256 和設定不同：照常執行，但不套用已知發現",)
        pre = PreflightResult(self.image, "cd" * 32, sha_ok, warnings)
        return S.Session(config, pre, cycles, self.report, lab=self.lab, out=self.lines.append)

    def ctrl_c_at(self, seconds: float, num: int = signal.SIGINT) -> None:
        self.lab.clock.after(seconds, lambda: os.kill(os.getpid(), num))

    # --- 讀結果
    @property
    def out(self) -> str:
        return "\n".join(self.lines)

    def suite(self) -> ET.Element:
        return ET.parse(self.report / "junit.xml").getroot()

    def _messages(self, tag: str) -> dict[str, str]:
        return {tc.get("name"): tc.find(tag).get("message")
                for tc in self.suite().iter("testcase") if tc.find(tag) is not None}

    def failures(self) -> dict[str, str]:
        return self._messages("failure")

    def skipped(self) -> dict[str, str]:
        return self._messages("skipped")

    def html(self) -> str:
        return (self.report / "report.html").read_text(encoding="utf-8")

    def console_log(self) -> str:
        return (self.report / "logs/qemu-console.log").read_text(encoding="utf-8")

    def assert_cleaned(self) -> None:
        self.assertTrue(self.lab.the_qemu.stopped, "QEMU 沒有停")
        self.assertFalse(self.lab.run.path.exists(), "執行目錄沒有刪")
        self.assertEqual(self.image.read_bytes(), b"original image")


class FullRunTests(Case):
    def test_default_run_only_kf1(self):
        """AC-1：全流程，只有 KF-1 是已知發現，exit 3。"""
        self.assertEqual(self.session().run(), 3)
        self.assertEqual(list(self.failures()), [KF1])
        self.assertTrue(self.failures()[KF1].startswith("[已知發現 KF-1]"))
        self.assertEqual(self.skipped(), {})
        names = [tc.get("name") for tc in self.suite().iter("testcase")]
        self.assertEqual(names, [t[0] for sc in S.SCENARIOS for t in sc.tests])
        self.assertEqual(len(names), TOTAL)
        for f in ("report.html", "junit.xml", "commands.jsonl", "timeline.csv", "logs/board.log",
                  "logs/qemu-console.log"):
            self.assertGreater((self.report / f).stat().st_size, 0, f)
        self.assert_cleaned()
        self.assertIn("3.2.0-dev", self.html())
        first = (self.report / "timeline.csv").read_text(encoding="utf-8").splitlines()[1].split(",")
        self.assertAlmostEqual(float(first[2]), 50, delta=10)   # 時間從執行開始起算
        self.assertNotIn("警告", self.out)

    def test_scenario_order(self):
        names = [sc.name for sc in S.SCENARIOS]
        self.assertEqual(names[:5], ["info", "auth_wrong", "auth_readonly", "sensor_temperature",
                                     "power_on_redfish"])
        self.assertEqual(names[-4:], ["fault_pwrok", "fault_post", "fault_bmc_reset", "stress_power_cycle"])

    def test_console_output(self):
        """AC-28：每個測項的開始和結果、各種數量、報告位置、exit code 的意思。"""
        self.session().run()
        for sc in S.SCENARIOS:
            for name, *_ in sc.tests:
                started = [i for i, t in enumerate(self.lines) if t.endswith(f"開始 {name}")]
                finished = [i for i, t in enumerate(self.lines)
                            if re.search(rf"(通過|已知發現|觀察).* {name}（", t)]
                self.assertEqual((len(started), len(finished)), (1, 1), name)
                self.assertLess(started[0], finished[0])
        tail = self.lines[-3:]
        self.assertIn(f"結果：通過 {TOTAL - 2}、失敗 0、已知發現 1、無法執行 0、觀察 1（共 {TOTAL} 項", tail[0])
        self.assertIn(str(self.report / "report.html"), tail[1])
        self.assertIn("exit code 3：失敗都是已知發現", tail[2])

    def test_no_failure_is_0(self):
        s = self.session()
        self.lab.bmc.log_power_loss = True
        self.assertEqual(s.run(), 0)
        self.assertEqual(self.failures(), {})

    def test_failure_continues_and_exit_1(self):
        """AC-22：中間失敗照樣跑完，exit code 反映全部結果。"""
        s = self.session()
        self.lab.bmc.ignore.add("ForceRestart")
        self.assertEqual(s.run(), 1)
        self.assertEqual(set(self.failures()), {"power_force_restart_redfish", "power_reset_ipmi", KF1})
        self.assertEqual(self.skipped(), {})
        self.assertIn("exit code 1", self.lines[-1])

    def test_sha_mismatch(self):
        """AC-27：命令列和報告都有警告，不套用已知發現，exit 1。"""
        self.assertEqual(self.session(sha_ok=False).run(), 1)
        self.assertEqual(list(self.failures()), [KF1])
        self.assertNotIn("已知發現", self.failures()[KF1])
        self.assertIn("警告：映像檔 sha256 和設定不同", self.out)
        self.assertIn("映像檔 sha256 和設定不同", self.html())
        self.assertIn("和設定檔的預期值不符", self.html())

    def test_cycles(self):
        self.session(cycles=3).run()
        self.assertIn("3 / 3", self.html())

    def test_commands_labelled(self):
        """測項的指令歸到測項。錯誤密碼 IPMI 和 Redfish 各只試一次。"""
        self.session().run()
        lines = (self.report / "commands.jsonl").read_text(encoding="utf-8").splitlines()
        tests = {json.loads(x)["test"] for x in lines}
        self.assertIn("power_off_ipmi", tests)
        self.assertIn("power_cycle_when_off_redfish", tests)   # 觀察項沒有用 check
        self.assertEqual(len(self.lab.bmc.wrong_passwords), 2)
        self.assertNotIn("沒有記錄到屬於這個測項的指令", self.html())

    def test_commands_outside_check_are_labelled(self):
        """掉電前的基準、POST 卡住期間的 Journal、建立唯讀帳號，都要歸到測項。"""
        s = self.session()
        s.run()
        sent = [(c.test, c.request) for c in s.commands]

        def count(test, text):
            return sum(1 for t, request in sent if t == test and text in request)
        self.assertEqual(count("auth_readonly_read", "POST /redfish/v1/AccountService/Accounts"), 1)
        self.assertEqual(count("auth_valid_after_wrong_password", "chassis power status"), 2)
        self.assertEqual(count(KF1, "EventLog/Entries"), 2)          # 掉電前、後各一次
        self.assertEqual(count(KF1, "raw 0x0a 0x43"), 3)             # 再加截止點
        self.assertGreaterEqual(count(KF1, "Journal/Entries"), 1)
        self.assertGreaterEqual(count("fault_post_hold_reported_incomplete", "Journal/Entries"), 2)
        # 開始測試之後，沒歸到測項的只能是帶到起始狀態的電源指令
        first = next(i for i, (t, _) in enumerate(sent) if t)
        rest = {request.split(" {")[0] for t, request in sent[first:] if not t}
        self.assertEqual(rest, {"POST " + FakeBmc.RESET})

    def test_poll_commands_have_their_own_label(self):
        s = self.session()
        s._poll_recorder.record("ipmi", "x", "y", 0, 0)
        self.assertEqual(s.commands[-1].test, S.POLL_LABEL)

    def test_two_runs_independent(self):
        """AC-2：每次都從原始映像檔重新複製。"""
        copies = []
        for _ in range(2):
            s = self.session()
            real = FakeQemu.start

            def start(q):
                copies.append(q.run.image_copy.read_bytes())
                q.run.image_copy.write_bytes(b"dirty")
                real(q)
            with mock.patch.object(FakeQemu, "start", start):
                self.assertEqual(s.run(), 3)
            self.assert_cleaned()
        self.assertEqual(copies, [b"original image"] * 2)


class SecretTests(Case):
    def test_no_password_anywhere(self):
        """AC-6：BMC 密碼、唯讀帳號密碼、錯誤密碼，都不出現在任何產出和命令列。"""
        s = self.session()
        secrets = [NASTY, s.params.readonly_password, s.params.wrong_password]
        basic = [base64.b64encode(f"{u}:{p}".encode()).decode()
                 for u, p in zip(("root", S.READONLY_USER, "root"), secrets)]
        leak = " ".join([*secrets, *basic])
        self.lab.bmc.echo = leak
        self.lab.console = f"login: {leak}\n"
        self.lab.clock.after(130, lambda: self.lab.fake_board.die(f"QMP 壞了 {leak}"))   # 讓原因也帶密碼
        s.say(f"traceback {leak}")
        self.assertEqual(s.run(), 1)
        self.assertEqual(self.lab.bmc.accounts[S.READONLY_USER], secrets[1])   # 真的有用到
        forms = set(basic)
        for x in secrets:
            forms |= {x, html.escape(x), html.escape(x, quote=False), json.dumps(x)[1:-1],
                      base64.b64encode(x.encode()).decode(), x.replace("&", "&amp;").replace("<", "&lt;")}
        files = [p for p in self.report.rglob("*") if p.is_file()]
        self.assertEqual(len(files), 6)
        for p in files:
            text = p.read_text(encoding="utf-8")
            for form in forms:
                self.assertNotIn(form, text, p.name)
        for form in forms:
            self.assertNotIn(form, self.out)
        self.assertIn("***", self.console_log())
        self.assertIn("***", self.html())
        self.assertNotIn(NASTY, repr(s.config))
        self.assertNotIn(secrets[1], repr(s.params))

    def test_warnings_are_redacted(self):
        s = self.session()
        s.warnings.append(f"壞了 {NASTY}")
        s.run()
        self.assertIn("壞了 ***", self.html())

    def test_passwords_differ_each_run(self):
        a, b = self.session(), self.session()
        self.assertEqual(len({a.params.readonly_password, a.params.wrong_password,
                              b.params.readonly_password, b.params.wrong_password}), 4)


class NotReadyTests(Case):
    def test_not_ready(self):
        """AC-26：300 秒沒就緒，不跑測試，仍產生報告，exit 2。"""
        s = self.session(ready_after=10_000)
        self.lab.console = "Kernel panic\n"
        t0 = self.lab.clock.now()
        self.assertEqual(s.run(), 2)
        self.assertGreaterEqual(self.lab.clock.now() - t0, 300)
        self.assertLess(self.lab.clock.now() - t0, 310)
        self.assertEqual(self.suite().get("tests"), "0")
        self.assertIn("300 秒內沒有就緒", self.out)
        self.assertIn("300 秒內沒有就緒", self.html())
        self.assertIn("Kernel panic", self.console_log())
        self.assertIn("exit code 2", self.lines[-1])
        self.assert_cleaned()

    def test_ready_just_in_time(self):
        self.assertEqual(self.session(ready_after=299).run(), 3)

    def test_only_one_side_is_not_ready(self):
        for side in ("ipmi", "redfish"):
            with self.subTest(side):
                s = self.session()
                if side == "ipmi":
                    s.ipmi.runner = lambda *a: (1, "", "Unable to establish session")
                else:
                    s.redfish.opener = mock.Mock(open=mock.Mock(side_effect=OSError("refused")))
                self.assertEqual(s.run(), 2)

    def test_redfish_http_error_is_not_ready(self):
        for code in (401, 404, 503):
            with self.subTest(code):
                s = self.session()
                s.redfish.get = lambda *a, **kw: (code, {})
                self.assertEqual(s.run(), 2)
                self.assertIn(f"HTTP {code}", self.out)

    def test_qemu_exits_early(self):
        s = self.session()
        self.lab.clock.after(5, lambda: setattr(self.lab.the_qemu, "exit_message",
                                                "QEMU 提早結束（exit code 1）：埠被佔用"))
        self.assertEqual(s.run(), 2)
        self.assertIn("埠被佔用", self.out)
        self.assert_cleaned()


class InterruptTests(Case):
    def test_ctrl_c_during_tests(self):
        """AC-3：測試中 Ctrl+C，沒做完的標無法執行，有報告，exit 1。"""
        s = self.session()
        self.ctrl_c_at(130)
        self.assertEqual(s.run(), 1)
        skipped = self.skipped()
        self.assertIn("stress_power_cycle", skipped)
        self.assertEqual(set(skipped.values()), {"被 Ctrl+C 中斷"})
        self.assertNotIn("info_firmware_version", skipped)
        self.assertEqual(int(self.suite().get("tests")), TOTAL)
        self.assertIn("exit code 1", self.lines[-1])
        self.assert_cleaned()

    def test_sigterm_and_sighup(self):
        for num in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(num):
                s = self.session()
                self.ctrl_c_at(130, num)
                self.assertEqual(s.run(), 1)
                self.assert_cleaned()

    def test_ctrl_c_during_boot(self):
        """AC-3：等 BMC 就緒時 Ctrl+C，全部無法執行，有報告，QEMU 有停。"""
        s = self.session()
        self.ctrl_c_at(20)
        self.assertEqual(s.run(), 1)
        self.assertEqual(len(self.skipped()), TOTAL)
        self.assertEqual(set(self.skipped().values()), {"被 Ctrl+C 中斷"})
        self.assertTrue((self.report / "report.html").exists())
        self.assert_cleaned()

    def test_ctrl_c_while_starting_qemu(self):
        """啟動 QEMU 的途中收到訊號：延後到記下程序之後，所以停得掉。"""
        s = self.session()
        real = FakeQemu.start

        def start(q):
            os.kill(os.getpid(), signal.SIGINT)
            real(q)
        with mock.patch.object(FakeQemu, "start", start):
            self.assertEqual(s.run(), 1)
        self.assertTrue(self.lab.the_qemu.started)
        self.assertEqual(len(self.skipped()), TOTAL)
        self.assert_cleaned()

    def test_ctrl_c_while_copying_image(self):
        s = self.session()
        real = RunDir.create

        def create(run, *a):
            os.kill(os.getpid(), signal.SIGINT)
            real(run, *a)
        with mock.patch.object(RunDir, "create", create):
            self.assertEqual(s.run(), 1)
        self.assertFalse(self.lab.run.path.exists())

    def test_signals_during_cleanup_ignored(self):
        for interrupted in (True, False):   # 先按過 Ctrl+C／正常跑完
            with self.subTest(interrupted=interrupted):
                s = self.session()
                if interrupted:
                    self.ctrl_c_at(130)
                real = self.lab.fake_board.stop

                def stop():
                    for num in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                        os.kill(os.getpid(), num)
                    real()
                self.lab.fake_board.stop = stop
                try:
                    code = s.run()
                except KeyboardInterrupt:
                    self.fail("清理途中被訊號打斷")
                self.assertEqual(code, 1 if interrupted else 3)
                self.assertTrue((self.report / "report.html").exists())
                self.assert_cleaned()

    def test_second_ctrl_c_during_scenario_cleanup(self):
        """Ctrl+C 之後，情境的清理途中再按一次：清理照樣做完。"""
        s = self.session()
        seen: list[float] = []
        real = self.lab.fake_board.set_temperature

        def set_temperature(celsius):
            seen.append(celsius)
            if 54.5 in seen:
                os.kill(os.getpid(), signal.SIGINT)   # 54.5 那次是第一次，清理設回 30.5 時是第二次
            real(celsius)
        self.lab.fake_board.set_temperature = set_temperature
        self.assertEqual(s.run(), 1)
        self.assertEqual(seen[-2:], [54.5, 30.5])
        self.assertEqual(self.lab.fake_board.temperature, 30.5)
        self.assertIn("sensor_temperature_warning", self.skipped())
        self.assert_cleaned()


class BrokenTests(Case):
    def test_board_dies_midway(self):
        """AC-23：模擬器中途結束，剩下的標無法執行並寫明原因，exit 1。"""
        s = self.session()
        self.lab.clock.after(130, lambda: self.lab.fake_board.die("QMP 斷線"))
        self.assertEqual(s.run(), 1)
        self.assertEqual(self.skipped()["stress_power_cycle"], "主機板模擬器中途結束：QMP 斷線")
        self.assertNotIn("info_firmware_version", self.skipped())
        self.assert_cleaned()

    def test_board_dies_during_boot(self):
        s = self.session()
        self.lab.clock.after(10, lambda: self.lab.fake_board.die("QMP 斷線"))
        self.assertEqual(s.run(), 1)
        self.assertEqual(len(self.skipped()), TOTAL)
        self.assertIn("QMP 斷線", next(iter(self.skipped().values())))
        self.assert_cleaned()

    def test_board_never_starts(self):
        s = self.session()
        self.lab.fake_board.fail("start", BoardLost("無法啟動"), None)
        self.assertEqual(s.run(), 1)
        self.assertEqual(len(self.skipped()), TOTAL)
        self.assert_cleaned()

    def test_board_start_retried(self):
        s = self.session()
        self.lab.fake_board.fail("start", BoardLost("還沒好"), 3)
        self.assertEqual(s.run(), 3)

    def test_bmc_lost_midway(self):
        """AC-23：BMC 中途連不上，等 180 秒，剩下的無法執行，exit 1。"""
        s = self.session()
        self.lab.clock.after(130, lambda: setattr(self.lab.bmc, "down", True))
        self.assertEqual(s.run(), 1)
        self.assertIn("等了 180 秒沒有恢復", self.skipped()["stress_power_cycle"])
        self.assert_cleaned()

    def test_board_stuck_still_stops_qemu(self):
        """AC-3：模擬器卡住不停，仍停掉 QEMU（這裡用真的子程序）並寫報告。"""
        gate = threading.Event()
        self.addCleanup(gate.set)
        s = self.session()
        procs = []

        def qemu(run):
            procs.append(Qemu([sys.executable, "-c", "import time; time.sleep(60)"], log_path=run.stderr_log))
            return procs[0]
        self.lab.qemu = qemu
        self.lab.scenarios = []
        self.lab.fake_board.stop = gate.wait
        self.lab.fake_board.events_since = lambda t: gate.wait()
        with mock.patch.object(S, "CLEANUP_STEP_S", 0.1):
            s.run()
        self.addCleanup(procs[0].stop)
        self.assertIsNotNone(procs[0].pid)
        self.assertFalse(procs[0].is_running())
        self.assertIn("停止主機板模擬器超過", self.out)
        self.assertTrue((self.report / "report.html").exists())
        self.assertFalse(self.lab.run.path.exists())

    def test_every_cleanup_step_failing_still_reports(self):
        s = self.session()
        self.lab.fake_board.fail("stop", RuntimeError("boom"), None)
        with mock.patch.object(FakePoll, "stop", side_effect=RuntimeError("boom")), \
                mock.patch.object(RunDir, "remove", side_effect=OSError("boom")), \
                mock.patch.object(S.Session, "_copy_console_log", side_effect=OSError("boom")):
            s.run()
        self.assertTrue(self.lab.the_qemu.stopped)
        self.assertTrue((self.report / "junit.xml").exists())
        self.assertEqual(self.out.count("boom"), 4)

    def test_qemu_not_stopping_is_reported(self):
        s = self.session()
        with mock.patch.object(FakeQemu, "stop", return_value=False):
            s.run()
        self.assertIn("pid 4242", self.out)
        self.assertIn("pid 4242", self.html())

    def test_unexpected_error(self):
        s = self.session()
        self.lab.round_source = mock.Mock(side_effect=ValueError("boom"))
        self.assertEqual(s.run(), 1)
        self.assertEqual(len(self.skipped()), TOTAL)
        self.assertIn("boom", self.html())
        self.assert_cleaned()

    def test_run_dir_already_exists(self):
        s = self.session()
        existing = self.dir / f"run-{os.getpid()}"
        existing.mkdir()
        self.assertEqual(s.run(), 2)
        self.assertTrue(existing.exists())
        self.assertIn("已經存在", self.out)

    def test_report_write_error_is_printed_and_not_success(self):
        s = self.session()
        with mock.patch("bmclab.report.render_html", side_effect=RuntimeError("壞了")):
            self.assertEqual(s.run(), 1)
        self.assertIn("報告檔案 report.html 沒有寫成功：RuntimeError: 壞了", self.out)

    def test_broken_stdout_does_not_matter(self):
        s = self.session()
        s._out = mock.Mock(side_effect=OSError("EIO"))
        self.assertEqual(s.run(), 3)
        self.assert_cleaned()


class CommandLineTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        config = Config(self.dir, "missing.mtd", "ab" * 32, "http://x", 2443, 2623, {}, "root", "pw")
        for target, kw in (("load_config", {"return_value": config}), ("Session", {})):
            p = mock.patch.object(cli, target, **kw)
            setattr(self, target, p.start())
            self.addCleanup(p.stop)
        self.Session.return_value.run.return_value = 3

    def main(self, *argv: str):
        with tempfile.TemporaryFile("w+", encoding="utf-8") as err, mock.patch("sys.stderr", err):
            try:
                code = cli.main(list(argv))
            except SystemExit as e:
                code = e.code
            err.seek(0)
            return code, err.read()

    def test_precondition_lists_everything_and_exits_2(self):
        """AC-4：全部問題都印出來，不開機、不留報告資料夾，exit 2。"""
        target = self.dir / "out"
        code, err = self.main("run", "--cycles", "0", "--report-dir", str(target))
        self.assertEqual(code, 2)
        for text in ("壓力回歸次數", "映像檔不存在", "處理方式"):
            self.assertIn(text, err)
        self.Session.assert_not_called()
        self.assertFalse(target.exists())

    def test_existing_report_dir_is_kept(self):
        target = self.dir / "out"
        target.mkdir()
        self.assertEqual(self.main("run", "--cycles", "x", "--report-dir", str(target))[0], 2)
        self.assertTrue(target.exists())

    def test_config_error_exits_2(self):
        self.load_config.side_effect = PreconditionError.one("沒有 BMC 帳密", "設定它")
        code, err = self.main("run")
        self.assertEqual(code, 2)
        self.assertIn("沒有 BMC 帳密", err)

    def test_bad_arguments_exit_2(self):
        for argv in ((), ("nope",), ("run", "--what")):
            self.assertEqual(self.main(*argv)[0], 2)

    def test_exit_code_and_parameters_passed(self):
        with mock.patch.object(cli, "run_preflight") as pre:
            self.assertEqual(self.main("run", "--cycles", "20", "--report-dir", str(self.dir / "r"))[0], 3)
            self.assertEqual(self.Session.call_args.args[1:], (pre.return_value, 20, self.dir / "r"))
            self.main("run")
            args = self.Session.call_args.args
            self.assertEqual(args[2], 5)
            self.assertEqual(args[3].parent, cli.PROJECT_DIR / "reports")

    def test_process_exit_code(self):
        """python -m bmclab 的結束碼真的是 main 的回傳值。"""
        p = subprocess.run([sys.executable, "-B", "-m", "bmclab", "run", "--cycles", "0",
                            "--report-dir", str(self.dir / "r")], cwd=cli.PROJECT_DIR, capture_output=True,
                           text=True, env={**os.environ, "BMCLAB_USER": "u", "BMCLAB_PASSWORD": "p"})
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("1～1000", p.stderr)


if __name__ == "__main__":
    unittest.main()
