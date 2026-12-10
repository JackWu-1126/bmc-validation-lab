"""一次執行的流程：開機、等就緒、跑測項、清理、寫報告。

順序和保證（細節見設計文件「訊號和清理」）：
- 建執行目錄、開機、等就緒、測試都在同一個 try 裡，所以任何時候按 Ctrl+C 都會清理並寫報告。
- 清理的每一步都有時間上限，任何一步失敗或卡住都不會擋住停 QEMU。
- 印出的文字和寫進報告的文字都先經過 Redactor。
"""
from __future__ import annotations

import signal
import threading
import time
import traceback
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from bmclab.board import Board
from bmclab.cases import fault, info, power, sensor, stress
from bmclab.clients import CommandRecorder, IpmiClient, RedfishClient, RedfishJournalReader
from bmclab.config import Config
from bmclab.framework import Params, Progress, Runner, Scenario
from bmclab.fru import build_fru
from bmclab.poller import SYSTEM_PATH, LiveRoundSource, Poller, PollThread, RealClock
from bmclab.preflight import PreflightResult
from bmclab.qemu import Qemu, QemuError, RunDir, build_argv, defer_signals, qemu_version
from bmclab.redact import Redactor, generate_password
from bmclab.report import STATUS_LABEL, write_report
from bmclab.types import (
    EXIT_MEANINGS, BoardEvent, BoardLost, CommandRecord, EnvInfo, Outcome, ReadError, RunReport,
    Status, TestResult, TransportError, exit_code,
)

SCENARIOS: list[Scenario] = [
    *info.SCENARIOS, *sensor.SCENARIOS, *power.SCENARIOS, *fault.SCENARIOS, *stress.SCENARIOS]

READY_S = 300.0            # 等 BMC 就緒的上限
READY_QUERY_S = 3.0        # 等就緒時，單次查詢的逾時
BOARD_START_S = 10.0       # QEMU 啟動後多久內要連上 QMP
CLEANUP_STEP_S = 3.0       # 停輪詢、停模擬器、取模擬器事件，各自的時間上限
READONLY_USER = "bmclabro"
POLL_LABEL = "poll"        # 輪詢指令在 commands.jsonl 的 test 欄位，和測項自己的指令分開
CONSOLE_LOG_IN_REPORT = "logs/qemu-console.log"


# ---------------------------------------------------------------- 訊號

class Signals:
    """SIGINT、SIGTERM、SIGHUP：第一次丟 KeyboardInterrupt，之後一律忽略。

    disarm() 之後不會再丟任何例外，ignore() 之後連處理函式都不進。離開 with 時還原。
    """

    def __init__(self) -> None:
        self.received = False
        self._armed = False
        self._old: dict[int, Any] = {}

    def __enter__(self) -> "Signals":
        for name in ("SIGINT", "SIGTERM", "SIGHUP"):
            if hasattr(signal, name):
                num = getattr(signal, name)
                self._old[num] = signal.signal(num, self._handle)
        self._armed = True
        return self

    def _handle(self, signum: int, frame: object) -> None:
        if self.received or not self._armed:
            return
        self.received = True
        raise KeyboardInterrupt

    def disarm(self) -> None:
        self._armed = False

    def ignore(self) -> None:
        for num in self._old:
            signal.signal(num, signal.SIG_IGN)

    def __exit__(self, *exc: object) -> None:
        for num, old in self._old.items():
            signal.signal(num, old)


# ---------------------------------------------------------------- 真的環境

class LiveLab:
    """會碰到外面的東西都從這裡建立，單元測試換成假的。"""

    scenarios: Sequence[Scenario] = SCENARIOS

    def __init__(self, config: Config) -> None:
        self.config = config
        self.clock = RealClock()

    def run_dir(self) -> RunDir:
        return RunDir(self.config.data_dir)

    def qemu(self, run: RunDir) -> Qemu:
        return Qemu(build_argv(self.config, run))

    def qemu_version(self) -> str:
        return qemu_version()

    def board(self, run: RunDir) -> Any:
        return Board(str(run.qmp_sock))

    def ipmi(self, recorder: CommandRecorder) -> IpmiClient:
        return IpmiClient(self.config.user, self.config.password, recorder, port=self.config.ipmi_port)

    def redfish(self, recorder: CommandRecorder) -> RedfishClient:
        return RedfishClient(self.config.https_port, self.config.user, self.config.password, recorder)

    def round_source(self, ipmi: Any, redfish: Any, board: Any) -> Any:
        return LiveRoundSource(ipmi, redfish, board)

    def poll_thread(self, poller: Poller) -> Any:
        return PollThread(poller)


# ---------------------------------------------------------------- 進度

class ConsoleProgress(Progress):
    def __init__(self, say: Callable[[str], None], total: int) -> None:
        self._say = say
        self._total = total
        self._started = 0

    def test_started(self, name: str, title: str) -> None:
        self._started += 1
        self._say(f"[{self._started:>2}/{self._total}] 開始 {name}")

    def test_finished(self, result: TestResult) -> None:
        label = STATUS_LABEL[result.status][2]
        kf = f" {result.kf}" if result.kf else ""
        reason = f"：{result.reason}" if result.reason else ""
        self._say(f"        {label}{kf} {result.name}（{result.duration:.1f} 秒）{reason}")

    def log(self, text: str) -> None:
        self._say(f"        {text}")


# ---------------------------------------------------------------- Session

class _NotReady(Exception):
    """BMC 沒有就緒，或 QEMU 在就緒前結束。"""


class Session:
    """跑一次，run() 回傳 exit code。前置檢查要先通過。"""

    def __init__(self, config: Config, preflight: PreflightResult, cycles: int, report_dir: Path,
                 lab: Optional[Any] = None, out: Callable[[str], Any] = print) -> None:
        self.config = config
        self.preflight = preflight
        self.report_dir = Path(report_dir)
        self.lab = lab or LiveLab(config)
        self.clock = self.lab.clock
        self._out = out
        self.wall_start, self.mono_start = time.time(), self.clock.now()
        self.warnings = list(preflight.warnings)
        self.commands: list[CommandRecord] = []

        # 密碼在產生任何紀錄之前就登記
        self.redactor = Redactor()
        self.params = Params(cycles=cycles, readonly_user=READONLY_USER,
                             readonly_password=generate_password(), wrong_password=generate_password())
        for secret in (config.password, self.params.readonly_password, self.params.wrong_password):
            self.redactor.add(secret)

        recorder = CommandRecorder(self.redactor, self._record, self.clock.now)
        self.ipmi = self.lab.ipmi(recorder)
        self.redfish = self.lab.redfish(recorder)
        self._poll_recorder = CommandRecorder(self.redactor, self.commands.append, self.clock.now)
        self._poll_recorder.set_test(POLL_LABEL)

        self.run_dir: Optional[RunDir] = None
        self.qemu: Any = None
        self.qemu_version = ""
        self.board: Any = None
        self.poller: Optional[Poller] = None
        self.poll_thread: Any = None
        self.runner: Optional[Runner] = None

    # --- 輸出
    def say(self, text: str) -> None:
        try:
            self._out(self.redactor.redact(text))
        except Exception:
            pass  # 終端機關掉了也要把清理和報告做完

    def _record(self, rec: CommandRecord) -> None:
        test = self.runner.current_test if self.runner else ""
        self.commands.append(replace(rec, test=test))

    # --- 主流程
    def run(self) -> int:
        with Signals() as signals:
            outcome = Outcome.INTERRUPTED
            try:
                try:
                    outcome = self._execute()
                finally:
                    signals.disarm()   # 之後不會再丟 KeyboardInterrupt
            except KeyboardInterrupt:
                self.say("收到中斷，停止測試並清理")
            except Exception as e:
                outcome = Outcome.COMPLETED   # 沒跑到的測項會補成無法執行，exit code 1
                self.warnings.append(f"工具錯誤：{type(e).__name__}: {e}")
                self.say(traceback.format_exc())
            finally:
                signals.ignore()
                self._stop_everything()
            if signals.received:
                outcome = Outcome.INTERRUPTED
            return self._finish(outcome)

    def _execute(self) -> Outcome:
        for text in self.warnings:
            self.say(f"警告：{text}")
        self.qemu_version = self.lab.qemu_version()
        try:
            self._boot()
            self._wait_ready()
        except (_NotReady, QemuError) as e:
            self.warnings.append(str(e))
            self.say(str(e))
            return Outcome.NOT_READY
        self.poll_thread = self.lab.poll_thread(self.poller)
        self.poll_thread.start()
        return self.runner.run()

    def _boot(self) -> None:
        self.say("開機 QEMU")
        self.run_dir = self.lab.run_dir()
        with defer_signals():
            self.run_dir.create(self.preflight.image_path, build_fru())
        self.qemu = self.lab.qemu(self.run_dir)
        with defer_signals():
            self.qemu.start()
        self._booted_at = self.clock.now()
        self._start_board()
        source = self.lab.round_source(self.lab.ipmi(self._poll_recorder),
                                       self.lab.redfish(self._poll_recorder), self.board)
        self.poller = Poller(source, self.clock)
        self.runner = self._make_runner()

    def _make_runner(self) -> Runner:
        total = sum(len(sc.tests) for sc in self.lab.scenarios)
        return Runner(
            self.lab.scenarios, board=self.board, ipmi=self.ipmi, redfish=self.redfish,
            journal=RedfishJournalReader(self.redfish), poller=self.poller, clock=self.clock,
            params=self.params, known_findings=self.config.known_findings.values(),
            sha_ok=self.preflight.sha_ok, redactor=self.redactor,
            progress=ConsoleProgress(self.say, total))

    def _check_qemu(self) -> None:
        message = self.qemu.early_exit_message()
        if message:
            raise _NotReady(message)

    def _start_board(self) -> None:
        """連上 QMP。連不上時模擬器是停止狀態，之後的測項會全部標成無法執行。"""
        deadline = self._booted_at + BOARD_START_S
        while True:
            self._check_qemu()
            self.board = self.lab.board(self.run_dir)   # 失敗過的 Board 不能重用
            try:
                self.board.start()
                return
            except BoardLost as e:
                if self.clock.now() >= deadline:
                    self.say(str(e))
                    return
            self.clock.sleep(0.2)

    def _wait_ready(self) -> None:
        self.say(f"等 BMC 就緒（最多 {READY_S:g} 秒）")
        deadline = self._booted_at + READY_S
        while True:
            self._check_qemu()
            if not self.board.snapshot().alive:
                return   # 執行器會把測項全部標成無法執行
            problem = self._not_ready_reason()
            if self.clock.now() > deadline:
                raise _NotReady(f"BMC 在 {READY_S:g} 秒內沒有就緒：{problem or '太晚才回應'}")
            if not problem:
                self.say(f"BMC 就緒（開機後 {self.clock.now() - self._booted_at:.0f} 秒）")
                return
            self.clock.sleep(1.0)

    def _not_ready_reason(self) -> str:
        """IPMI 和 Redfish 都能回應時回空字串。"""
        try:
            code, _ = self.redfish.get(SYSTEM_PATH, READY_QUERY_S)
            if code != 200:
                return f"Redfish 回 HTTP {code}"
            self.ipmi.power_status(READY_QUERY_S)
        except (TransportError, ReadError) as e:
            return str(e)
        return ""

    # --- 清理
    def _stop_everything(self) -> None:
        try:
            if self.poll_thread is not None:
                self._bounded("停止輪詢", lambda: self.poll_thread.stop(2.0))
            if self.board is not None:
                self._bounded("停止主機板模擬器", self.board.stop)
        finally:
            if self.qemu is not None:
                self._guarded("停止 QEMU", self._stop_qemu)

    def _stop_qemu(self) -> None:
        if not self.qemu.stop():
            raise RuntimeError(f"QEMU（pid {self.qemu.pid}）停不掉，請自己結束它")

    def _guarded(self, what: str, fn: Callable[[], Any]) -> Any:
        """做一步，出錯只記警告。"""
        try:
            return fn()
        except Exception as e:
            self._problem(f"{what}失敗：{type(e).__name__}: {e}")
            return None

    def _bounded(self, what: str, fn: Callable[[], Any]) -> Any:
        """在另一條執行緒做，超過時間上限就放棄，不等它。"""
        box: dict[str, Any] = {}
        t = threading.Thread(target=lambda: box.update(value=self._guarded(what, fn)), daemon=True)
        t.start()
        t.join(CLEANUP_STEP_S)
        if t.is_alive():
            self._problem(f"{what}超過 {CLEANUP_STEP_S:g} 秒，放棄等待")
        return box.get("value")

    def _problem(self, text: str) -> None:
        self.warnings.append(text)
        self.say(f"警告：{text}")

    # --- 報告
    def _finish(self, outcome: Outcome) -> int:
        results: list[TestResult] = []
        if outcome is not Outcome.NOT_READY:
            runner = self.runner or self._make_runner()   # 開機途中就被中斷時還沒有 runner
            runner.block_all("被 Ctrl+C 中斷" if outcome is Outcome.INTERRUPTED else "工具錯誤，沒有執行到")
            results = runner.results
        events: list[BoardEvent] = []
        if self.board is not None:
            events = self._bounded("讀取模擬器事件",
                                   lambda: self.board.events_since(float("-inf"))) or []
        console = self._guarded("複製主控台 log", self._copy_console_log)
        if self.run_dir is not None:
            self._guarded("刪除執行目錄", self.run_dir.remove)

        code = exit_code(outcome, results)
        data = self.runner.data if self.runner else None
        report = RunReport(
            wall_start=self.wall_start, duration=self.clock.now() - self.mono_start,
            outcome=outcome, exit_code=code, exit_meaning=EXIT_MEANINGS[code],
            env=EnvInfo(self.config.image_name, self.preflight.image_sha256, self.preflight.sha_ok,
                        self.qemu_version, data.bmc_version_redfish if data else None,
                        data.bmc_version_ipmi if data else None),
            results=results,
            rounds=self.poller.rounds() if self.poller else [],
            windows=self.poller.windows() if self.poller else [],
            board_events=events, commands=list(self.commands),
            cycles=list(data.cycles) if data else [],
            bmc_reset_outage_s=data.bmc_reset_outage_s if data else None,
            console_log_path=console,
            warnings=[self.redactor.redact(w) for w in self.warnings], mono_start=self.mono_start)
        errors = {k: v for k, v in write_report(report, self.report_dir).items() if v}
        self._summary(report, errors)
        # 報告沒寫成功時，不可以用代表正常的 0 或 3 結束
        return 1 if errors and code in (0, 3) else code

    def _copy_console_log(self) -> Optional[str]:
        """主控台 log 遮蔽密碼後複製到報告資料夾。"""
        if self.run_dir is None or not self.run_dir.console_log.exists():
            return None
        text = self.run_dir.console_log.read_bytes().decode("utf-8", "replace")
        target = self.report_dir / CONSOLE_LOG_IN_REPORT
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.redactor.redact(text), encoding="utf-8")
        return CONSOLE_LOG_IN_REPORT

    def _summary(self, report: RunReport, errors: dict[str, str]) -> None:
        counts = {s: sum(1 for r in report.results if r.status is s) for s in Status}
        self.say("")
        self.say("結果：" + "、".join(f"{STATUS_LABEL[s][2]} {n}" for s, n in counts.items())
                 + f"（共 {len(report.results)} 項，耗時 {report.duration:.0f} 秒）")
        for name, error in errors.items():
            self.say(f"警告：報告檔案 {name} 沒有寫成功：{error}")
        self.say(f"報告：{self.report_dir / 'report.html'}")
        self.say(f"exit code {report.exit_code}：{report.exit_meaning}")
