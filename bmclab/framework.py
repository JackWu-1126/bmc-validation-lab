"""情境執行器、等待判定、已知發現。

測項寫法：

    def run(ctx):
        ctx.defer(ctx.board.release_post)          # 先登記清理，再動手
        with ctx.check("power_off_ipmi") as c:     # 正常離開是通過，丟 CheckFailed 是失敗
            ctx.ipmi.chassis("off")
            ctx.wait_power(State.Off)
            c.evidence("補充證據")

    SCENARIO = Scenario("power_off_ipmi", [("power_off_ipmi", "說明", "AC-9")], State.On, run)
"""
from __future__ import annotations

import traceback
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Iterator, Optional, Sequence

from bmclab import types as T
from bmclab.poller import Poller, bmc_na
from bmclab.types import (
    BmcLost, BoardEvent, BoardLost, BoardState, CheckBlocked, CheckFailed, CycleStat,
    KnownFinding, Outcome, ReadError, Round, State, Status, TestResult, TransportError,
)

TICK = 0.1               # 等待時每 0.1 秒檢查一次
CONVERGE_S = 15.0        # 收斂時間
START_STATE_S = 30.0     # 帶到起始狀態的上限
RECOVER_S = 180.0        # 失聯後最多等多久
SETTLE_CAP_S = 12.0      # 等 NA 結束的保險上限：失聯要 10 秒，再加 2 秒餘裕
REDFISH_TIMEOUT_S = 8.0
RESET_PATH = "/redfish/v1/Systems/system/Actions/ComputerSystem.Reset"
_EPS = 1e-6


class ScenarioError(Exception):
    """測項程式寫錯：重複記錄、沒宣告的名稱、巢狀 check。會記成「工具錯誤」。"""


class WaitTimeout(CheckFailed):
    """期限內條件沒有成立。"""


# ---------------------------------------------------------------- 資料

@dataclass(frozen=True)
class Scenario:
    """一次操作，產生一個或多個測項結果。"""
    name: str
    tests: Sequence[tuple[str, str, str]]   # (測項名稱, 說明, AC)
    start_state: Optional[State]            # On／Off／None（不管）
    run: Callable[["Context"], Any]


@dataclass
class Params:
    """測項需要的共用參數，由 session 建立。密碼不會出現在 repr。"""
    cycles: int = 5
    readonly_user: str = ""
    readonly_password: str = field(default="", repr=False)
    wrong_password: str = field(default="", repr=False)


@dataclass
class RunData:
    """測項寫、session 讀，最後填進 RunReport／EnvInfo。"""
    cycles: list[CycleStat] = field(default_factory=list)
    bmc_reset_outage_s: Optional[float] = None
    bmc_version_redfish: Optional[str] = None
    bmc_version_ipmi: Optional[str] = None


class Progress:
    """進度輸出的掛勾，預設什麼都不做。繼承後覆寫需要的。"""

    def test_started(self, name: str, title: str) -> None: ...
    def test_finished(self, result: TestResult) -> None: ...
    def log(self, text: str) -> None: ...


@dataclass(frozen=True)
class View:
    """wait_until 的條件拿到的資料，只含期限內的，期限後就不再變。"""
    rounds: list[Round]         # 指令送出之後、期限之前開始的輪次
    events: list[BoardEvent]    # events_from 到期限之間的模擬器事件
    board: BoardState           # 模擬器狀態

    @property
    def latest(self) -> Optional[Round]:
        return self.rounds[-1] if self.rounds else None


def describe_round(r: Optional[Round]) -> str:
    if r is None:
        return "期限內沒有任何一輪查詢"
    return f"IPMI={r.ipmi}、Redfish={r.redfish}、實際電源={r.power}"


def apply_known_findings(result: TestResult, known_findings: Iterable[KnownFinding],
                         sha_ok: bool) -> TestResult:
    """失敗、測項名稱、發現代碼、sha256 都符合，才改成已知發現。"""
    if result.status is not Status.FAIL:
        return result
    for kf in known_findings:
        if result.name == kf.test and result.finding == kf.finding and sha_ok:
            return replace(result, status=Status.KNOWN, kf=kf.id)
    return result


# ---------------------------------------------------------------- Context

class Check:
    """ctx.check() 的 with 變數。"""

    def __init__(self, name: str, start: float) -> None:
        self.name = name
        self.start = start
        self.evidences: list[str] = []
        self.expected = ""
        self.actual = ""
        self.extra: dict[str, Any] = {}

    def evidence(self, text: str) -> None:
        """加一行證據，不論通過或失敗都會留在結果裡。"""
        self.evidences.append(text)


class Context:
    """給測項用的工具。"""

    def __init__(self, runner: "Runner", scenario: Scenario) -> None:
        self._runner = runner
        self._scenario = scenario
        self._names = {t[0] for t in scenario.tests}
        self.board = runner.board
        self.ipmi = runner.ipmi
        self.redfish = runner.redfish
        self.journal = runner.journal
        self.poller = runner.poller
        self.clock = runner.clock
        self.params = runner.params
        self.data = runner.data
        self.started_at = runner.clock.now()   # 帶到起始狀態之後會更新

    # --- 結果
    @contextmanager
    def check(self, name: str, *, start: Optional[float] = None) -> Iterator[Check]:
        """一個測項。正常離開是通過；CheckFailed、ReadError、沒有回應是失敗，
        CheckBlocked 是無法執行，記下後繼續跑 with 後面的程式。其他例外會結束整個情境。"""
        self._need_declared(name)
        runner = self._runner
        if runner.active is not None:
            raise ScenarioError(f"{runner.active.name} 還沒結束，不可以再開始 {name}")
        check = Check(name, self.clock.now() if start is None else start)
        runner.begin(check)
        try:
            yield check
        except CheckFailed as e:
            self._finish(check, Status.FAIL, e)  # 記下後繼續
        except CheckBlocked as e:
            self._finish(check, Status.BLOCKED, e)
        except ReadError as e:
            self._finish(check, Status.FAIL, CheckFailed(f"讀到的資料不完整或無法解析：{e}"))
        except TransportError as e:
            self.settle()  # BMC 失聯時會改丟 BmcLost
            self._finish(check, Status.FAIL, CheckFailed(f"指令沒有回應：{e}"))
        else:
            self._finish(check, Status.PASS, None)

    def _finish(self, check: Check, status: Status, exc: Any) -> None:
        self._runner.record(
            check.name, status, start=check.start, reason=exc.reason if exc else "",
            finding=getattr(exc, "finding", None),
            expected=getattr(exc, "expected", "") or check.expected,
            actual=getattr(exc, "actual", "") or check.actual,
            evidence=check.evidences, extra=check.extra)

    def observe(self, name: str, text: str, *, start: Optional[float] = None,
                evidence: Sequence[str] = (), extra: Optional[dict[str, Any]] = None) -> None:
        """觀察：只記錄，不判對錯。start 沒給就從情境開始算。"""
        self._need_declared(name)
        self._runner.record(name, Status.OBSERVE, reason=text, evidence=evidence, extra=extra,
                            start=self.started_at if start is None else start)

    def block(self, name: str, reason: str) -> None:
        """前一步失敗而做不了，記成無法執行。"""
        self._need_declared(name)
        self._runner.record(name, Status.BLOCKED, reason=reason)

    @contextmanager
    def label(self, name: str) -> Iterator[None]:
        """check 之外送的指令，在報告裡歸到哪個測項。只影響指令紀錄，不影響結果。"""
        self._need_declared(name)
        runner, before = self._runner, self._runner.label
        runner.label = name
        try:
            yield
        finally:
            runner.label = before

    def passed(self, name: str) -> bool:
        """這個測項已經有結果，而且是通過。"""
        self._need_declared(name)
        result = self._runner.result_of(name)
        return result is not None and result.status is Status.PASS

    def defer(self, fn: Callable[[], Any]) -> None:
        """登記清理，情境結束時一定會跑，後登記的先執行。要先登記再動手。"""
        self._runner.deferred.append(fn)

    def log(self, text: str) -> None:
        self._runner.log(text)

    def _need_declared(self, name: str) -> None:
        if name not in self._names:
            raise ScenarioError(f"情境 {self._scenario.name} 沒有宣告測項 {name}")

    # --- 等待
    def ensure_alive(self) -> BoardState:
        """模擬器不在丟 BoardLost，BMC 失聯丟 BmcLost，都正常就回模擬器狀態。"""
        state = self._runner.need_board()
        if self.poller.error:
            raise RuntimeError(self.poller.error)
        lost = self.poller.lost_sources()
        if lost:
            raise BmcLost(f"BMC 失聯：{'、'.join(lost)} 連續 10 秒沒有回應")
        return state

    def sleep(self, s: float) -> None:
        """等 s 秒，期間持續檢查模擬器和失聯。"""
        end = self.clock.now() + s
        while True:
            self.ensure_alive()
            left = end - self.clock.now()
            if left <= _EPS:
                return
            self.clock.sleep(min(TICK, left))

    def wait_until(self, cond: Callable[[View], Any], timeout: Optional[float] = None, *,
                   deadline: Optional[float] = None, since: Optional[float] = None,
                   events_from: Optional[float] = None, expected: str = "",
                   describe: Optional[Callable[[View], str]] = None) -> Any:
        """等到 cond(view) 成立，回傳它的值；期限到了丟 WaitTimeout（CheckFailed）。

        期限用 timeout（從 since 起算）或 deadline（絕對時間）指定其中一個。
        since：指令送出完成的時間，只看這之後開始的輪次，預設是現在。
        events_from：從什麼時候的模擬器事件開始看，預設同 since；
                     指令送出期間就可能發生事件時，給送出前的時間。
        cond 只能看 view，不要自己去讀 BMC；要讀 BMC 用 wait_read。
        """
        since, deadline = self._deadline(timeout, deadline, since)
        events_from = since if events_from is None else events_from
        snapshot: Optional[BoardState] = None

        def view() -> View:
            rounds = [r for r in self.poller.rounds_since(since) if r.start <= deadline + _EPS]
            events = [e for e in self.board.events_since(events_from) if e.t <= deadline + _EPS]
            return View(rounds, events, snapshot)

        while True:
            state = self.ensure_alive()
            if snapshot is None or self.clock.now() <= deadline + _EPS:
                snapshot = state
            value = cond(view())
            if value:
                return value
            if self._expired(deadline):
                # 上面看完之後，期限前開始的最後一輪可能剛好回來，再看一次
                last = view()
                value = cond(last)
                if value:
                    return value
                actual = describe(last) if describe else describe_round(last.latest)
                raise WaitTimeout(self._timeout_reason(deadline - since, expected, actual),
                                  expected=expected, actual=actual)
            self._tick(deadline)

    def wait_power(self, state: State, timeout: Optional[float] = None, *,
                   deadline: Optional[float] = None, since: Optional[float] = None) -> Round:
        """等三方都到 state，預設 15 秒，回傳達成的那一輪。"""
        state = State(state)
        if timeout is None and deadline is None:
            timeout = CONVERGE_S

        def reached(v: View) -> Optional[Round]:
            r = v.latest
            return r if r is not None and r.ipmi is r.redfish is r.power is state else None

        return self.wait_until(reached, timeout, deadline=deadline, since=since,
                               expected=f"三方都是 {state}")

    def wait_read(self, read: Callable[[], Any], timeout: Optional[float] = None, *,
                  deadline: Optional[float] = None, since: Optional[float] = None,
                  interval: float = 0.5, expected: str = "",
                  describe: Optional[Callable[[], str]] = None) -> Any:
        """每 interval 秒呼叫一次 read()，直到回傳真值。期限前開始的讀取才算。
        read 丟 TransportError 時當成這次沒讀到；其他例外直接往外丟。"""
        since, deadline = self._deadline(timeout, deadline, since)
        next_read = float("-inf")
        error: Optional[TransportError] = None
        while True:
            self.ensure_alive()
            now = self.clock.now()
            if next_read - _EPS <= now <= deadline + _EPS:
                next_read = now + interval
                try:
                    value = read()
                    error = None
                except TransportError as e:
                    value, error = None, e
                if value:
                    return value
            if self._expired(deadline):
                actual = describe() if describe else ""
                if error is not None:
                    actual = f"指令沒有回應：{error}"
                raise WaitTimeout(self._timeout_reason(deadline - since, expected, actual),
                                  expected=expected, actual=actual)
            self._tick(deadline)

    def settle(self) -> None:
        """指令沒有回應之後呼叫：看是不是 BMC 失聯。

        失聯丟 BmcLost；輪詢正常就返回（呼叫端判失敗）。預期斷線的區塊內立刻返回。
        只看呼叫之後才開始的輪次，剛斷線時舊的輪次還是正常的。
        """
        t = self.clock.now()
        while True:
            self.ensure_alive()
            if self.poller.outage_expected:
                return
            r = self.poller.latest()
            if r is not None and r.start > t and not bmc_na(r):
                return
            if self.clock.now() >= t + SETTLE_CAP_S:
                raise BmcLost("BMC 失聯：IPMI 或 Redfish 斷斷續續超過 10 秒")
            self.clock.sleep(TICK)

    def _deadline(self, timeout: Optional[float], deadline: Optional[float],
                  since: Optional[float]) -> tuple[float, float]:
        if (timeout is None) == (deadline is None):
            raise ScenarioError("timeout 和 deadline 要剛好給一個")
        since = self.clock.now() if since is None else since
        return since, since + timeout if deadline is None else deadline

    def _expired(self, deadline: float) -> bool:
        """要不要判逾時。期限到了但最近一輪是 NA，先不判，等 NA 結束或失聯。"""
        now = self.clock.now()
        if now < deadline - _EPS:
            return False
        if self.poller.outage_expected:
            return True
        pending = self.poller.pending_start()
        latest = self.poller.latest()
        in_flight = pending is not None and pending <= deadline + _EPS
        if not in_flight and not (latest is not None and bmc_na(latest)):
            return True
        if now >= deadline + SETTLE_CAP_S:
            # 兩個來源輪流 NA，永遠湊不滿失聯的 10 秒
            raise BmcLost("BMC 失聯：IPMI 或 Redfish 斷斷續續超過 10 秒")
        return False

    def _tick(self, deadline: float) -> None:
        left = deadline - self.clock.now()
        self.clock.sleep(min(TICK, left) if left > _EPS else TICK)

    @staticmethod
    def _timeout_reason(seconds: float, expected: str, actual: str) -> str:
        text = f"逾時：{round(seconds, 1):g} 秒內沒有達成"
        if expected:
            text += f"「{expected}」"
        return f"{text}，最後是 {actual}" if actual else text

    # --- 電源
    def reset(self, reset_type: str) -> tuple[int, Any]:
        """送 Redfish ComputerSystem.Reset，回 (HTTP 狀態碼, json)。不重送。"""
        return self.redfish.post(RESET_PATH, {"ResetType": reset_type}, REDFISH_TIMEOUT_S)

    def ensure_power(self, state: State) -> None:
        """帶到起始狀態：三方一致、腳位都沒按下、On 時 POST 完成，最多 30 秒。
        帶不到丟 CheckBlocked。壓力測試某次失敗後帶回 On 也用這個。"""
        state = State(state)
        deadline = self.clock.now() + START_STATE_S
        what = f"起始狀態 {state} 帶不到"
        if self.ensure_alive().power is not state:
            try:
                code, _ = self.reset("On" if state is State.On else "ForceOff")
            except TransportError as e:
                self.settle()
                raise CheckBlocked(f"{what}：指令沒有回應：{e}") from e
            if not 200 <= code < 300:
                raise CheckBlocked(f"{what}：Redfish 回 HTTP {code}")

        def ready(v: View) -> bool:
            r, b = v.latest, v.board
            return (r is not None and r.ipmi is r.redfish is r.power is state
                    and b.power is state and b.psout and b.reset and not b.guard
                    and (b.post_done or state is State.Off))

        def describe(v: View) -> str:
            b = v.board
            return (f"{describe_round(v.latest)}、POST={'完成' if b.post_done else '未完成'}、"
                    f"PSOUT={int(b.psout)}、RESETCON={int(b.reset)}、保護期={'是' if b.guard else '否'}")

        try:
            self.wait_until(ready, deadline=deadline, describe=describe,
                            expected=f"三方都是 {state}、腳位未按下")
        except WaitTimeout as e:
            raise CheckBlocked(f"{what}：{e.reason}") from e


# ---------------------------------------------------------------- Runner

class Runner:
    """依序跑情境。每個宣告的測項保證剛好一個結果。

        runner = Runner(scenarios, board=…, ipmi=…, redfish=…, journal=…, poller=…, clock=…,
                        params=…, known_findings=…, sha_ok=…, redactor=…, progress=…)
        outcome = runner.run()     # Ctrl+C 不會往外丟，回 Outcome.INTERRUPTED
        runner.results             # 依宣告順序
        runner.data                # RunData：壓力統計、無法連線時間、韌體版本
        runner.current_test        # 目前的測項名稱，給 CommandRecord.test 用
    """

    def __init__(self, scenarios: Sequence[Scenario], *, board: T.Board, ipmi: T.Ipmi,
                 redfish: T.Redfish, journal: T.JournalReader, poller: Poller, clock: T.Clock,
                 params: Optional[Params] = None, known_findings: Iterable[KnownFinding] = (),
                 sha_ok: bool = False, redactor: Optional[T.Redactor] = None,
                 progress: Optional[Progress] = None) -> None:
        self.scenarios = list(scenarios)
        self._declared: dict[str, tuple[str, str]] = {}
        for sc in self.scenarios:
            for name, title, ac in sc.tests:
                if name in self._declared:
                    raise ScenarioError(f"測項名稱重複：{name}")
                self._declared[name] = (title, ac)
        self.board, self.ipmi, self.redfish, self.journal = board, ipmi, redfish, journal
        self.poller, self.clock = poller, clock
        self.params = params or Params()
        self.data = RunData()
        self.active: Optional[Check] = None
        self.deferred: list[Callable[[], Any]] = []
        self._known = list(known_findings)
        self._sha_ok = sha_ok
        self._redactor = redactor
        self._progress = progress or Progress()
        self._results: dict[str, TestResult] = {}
        self._started: set[str] = set()
        self._bmc_lost = False
        self.label = ""   # check 之外的指令歸到哪個測項，用 Context.label() 設定
        self._solo = ""   # 正在跑的情境只有一個測項時，那個測項的名稱

    @property
    def results(self) -> list[TestResult]:
        return [self._results[n] for n in self._declared if n in self._results]

    @property
    def current_test(self) -> str:
        return self.active.name if self.active else self.label or self._solo

    def result_of(self, name: str) -> Optional[TestResult]:
        return self._results.get(name)

    # --- 執行
    def run(self) -> Outcome:
        """跑全部情境。任何情況下都會補齊結果並跑完清理。"""
        reason = "工具錯誤，沒有執行到"
        try:
            self._run_all()
            return Outcome.COMPLETED
        except KeyboardInterrupt:
            reason = "被 Ctrl+C 中斷"
            return Outcome.INTERRUPTED
        finally:
            self._drain()  # 補跑被 Ctrl+C 打斷的清理；第二次起的訊號由 session 忽略
            self.block_all(reason)

    def _run_all(self) -> None:
        for scenario in self.scenarios:
            try:
                self._ready_for_next()
            except (BmcLost, BoardLost) as e:
                self.block_all(str(e))
                return
            self._run_scenario(scenario)

    def block_all(self, reason: str) -> None:
        """還沒有結果的測項全部標無法執行。開機階段就被中斷時，session 也用這個。"""
        self._fill(self._declared, reason)

    def _ready_for_next(self) -> None:
        """模擬器要在；失聯時最多等 180 秒，兩個來源同一輪都恢復才繼續。"""
        start = self.clock.now()
        if not (self._bmc_lost or self.poller.lost()):
            self.need_board()
            return
        self.log(f"BMC 失聯，最多等 {RECOVER_S:g} 秒恢復")
        while True:
            self.need_board()
            r = self.poller.latest()
            if r is not None and r.start > start and not bmc_na(r):
                self._bmc_lost = False
                self.log("BMC 已恢復，繼續下一個情境")
                return
            if self.clock.now() >= start + RECOVER_S - _EPS:
                raise BmcLost(f"BMC 失聯，等了 {RECOVER_S:g} 秒沒有恢復")
            self.clock.sleep(TICK)

    def need_board(self) -> BoardState:
        state = self.board.snapshot()
        if not state.alive:
            raise BoardLost(f"主機板模擬器中途結束：{state.error or '原因不明'}")
        return state

    def _run_scenario(self, scenario: Scenario) -> None:
        ctx = Context(self, scenario)
        names = [t[0] for t in scenario.tests]
        try:
            try:
                if scenario.start_state is not None:
                    ctx.ensure_power(scenario.start_state)
                    ctx.started_at = self.clock.now()
                self._solo = names[0] if len(names) == 1 else ""
                scenario.run(ctx)
            except TransportError as e:
                ctx.settle()
                raise CheckFailed(f"指令沒有回應：{e}") from e
            except ReadError as e:
                raise CheckFailed(f"讀到的資料不完整或無法解析：{e}") from e
            missing = [n for n in names if n not in self._results]
            if missing:
                raise ScenarioError(f"情境結束時沒有記錄結果：{'、'.join(missing)}")
        except BmcLost as e:
            self._bmc_lost = True
            self._fill(names, str(e))
        except BoardLost as e:
            self._fill(names, str(e))
        except CheckBlocked as e:
            self._fill(names, e.reason)
        except CheckFailed as e:
            # 在 check 外面丟的，不知道屬於哪個測項，finding 不採計
            self._fail_current(names, e.reason, [])
        except Exception as e:
            lines = traceback.format_exc().strip().splitlines()
            self._fail_current(names, f"工具錯誤：{type(e).__name__}: {e}", lines[-12:])
        finally:
            self._solo = ""
            self._drain()

    def _fail_current(self, names: Sequence[str], reason: str, evidence: Sequence[str]) -> None:
        """進行中的測項記失敗（沒有就算第一個還沒結果的），其餘無法執行。"""
        missing = [n for n in names if n not in self._results]
        active = self.active
        if active is not None and active.name in missing:
            name = active.name
        elif missing:
            name = missing[0]
        else:
            # 全部都有結果了才出錯：不可以讓錯誤消失，把最後一項改成失敗
            name = names[-1]
            self.log(f"{name} 已經有結果，但之後發生錯誤，改記失敗：{reason}")
            start = self._results.pop(name).start
            self.record(name, Status.FAIL, reason=reason, evidence=evidence, start=start)
            return
        mine = active if active is not None and active.name == name else None
        self.record(name, Status.FAIL, reason=reason,
                    evidence=[*(mine.evidences if mine else []), *evidence],
                    start=mine.start if mine else None)
        self._fill(names, f"前面的步驟出錯：{reason}")

    def _fill(self, names: Iterable[str], reason: str) -> None:
        active = self.active
        for name in names:
            if name not in self._results:
                mine = active if active is not None and active.name == name else None
                self.record(name, Status.BLOCKED, reason=reason,
                            evidence=mine.evidences if mine else (),
                            start=mine.start if mine else None)
        self.active = None

    def _drain(self) -> None:
        """跑完登記的清理，後登記的先執行。做完才移除，被 Ctrl+C 打斷時會重跑那一項。"""
        while self.deferred:
            i = len(self.deferred) - 1
            try:
                self.deferred[i]()  # 執行清理
            except Exception as e:
                self.log(f"清理失敗：{type(e).__name__}: {e}")
            del self.deferred[i]

    # --- 記錄（測項請用 Context 的方法）
    def begin(self, check: Check) -> None:
        if check.name in self._results:
            raise ScenarioError(f"測項 {check.name} 重複記錄")
        self.active = check
        self._announce(check.name)

    def _announce(self, name: str) -> None:
        if name not in self._started:
            self._started.add(name)
            self._notify(self._progress.test_started, name, self._declared[name][0])

    def record(self, name: str, status: Status, *, start: Optional[float] = None, reason: str = "",
               finding: Optional[str] = None, expected: str = "", actual: str = "",
               evidence: Sequence[str] = (), extra: Optional[dict[str, Any]] = None) -> None:
        if name in self._results:
            raise ScenarioError(f"測項 {name} 重複記錄")
        self._announce(name)
        title, ac = self._declared[name]
        now = self.clock.now()
        result = TestResult(
            name=name, title=title, ac=ac, status=status, finding=finding,
            start=now if start is None else start, end=now,
            reason=self._redact(reason), expected=self._redact(expected),
            actual=self._redact(actual), evidence=tuple(self._redact(e) for e in evidence),
            extra=self._redact(extra or {}))
        result = apply_known_findings(result, self._known, self._sha_ok)
        self._results[name] = result
        if self.active is not None and self.active.name == name:
            self.active = None
        self._notify(self._progress.test_finished, result)

    def log(self, text: str) -> None:
        self._notify(self._progress.log, self._redact(text))

    def _redact(self, value: Any) -> Any:
        if self._redactor is None:
            return value
        if isinstance(value, str):
            return self._redactor.redact(value)
        if isinstance(value, dict):
            return {self._redact(k): self._redact(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._redact(v) for v in value]
        return value

    @staticmethod
    def _notify(fn: Callable[..., Any], *args: Any) -> None:
        try:
            fn(*args)
        except Exception:
            pass  # 印進度出錯（例如輸出被關掉）不可以影響測試結果
