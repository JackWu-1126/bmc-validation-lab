"""測試用假物件，全部用 FakeClock 驅動，不開執行緒、不開機、不連網。

T0 之後不給平行的任務改；只有自己用得到的假物件寫在自己的測試檔裡。
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Any, Callable, Optional, Union

from bmclab.types import (
    BoardEvent, BoardState, CommandRecord, CycleStat, EnvInfo, EventKind,
    JournalEntry, JournalMark, JournalRotated, KnownFinding, Outcome,
    Round, RunReport, SelEntry, State, Status, TestResult,
    Window, WindowKind, EXIT_MEANINGS, exit_code,
)

__all__ = [
    "FakeClock", "FakeBoard", "FakeIpmi", "FakeRedfish", "FakeJournalReader",
    "FakeRedactor", "FakeRoundSource", "RoundSpec", "make_journal_id",
    "make_sample_report", "SAMPLE_KNOWN_FINDING",
]


# ---------------------------------------------------------------- 時鐘

class _Task:
    def __init__(self, fn: Callable[[], Any], first: float, interval: Optional[float]) -> None:
        self.fn = fn
        self.first = first
        self.interval = interval  # None 表示只跑一次
        self.count = 0            # 已執行次數；下一次時間 = first + count * interval，不累積誤差
        self.cancelled = False
        self.done = False

    @property
    def due(self) -> float:
        return self.first + self.count * (self.interval or 0.0)

    def cancel(self) -> None:
        self.cancelled = True


class FakeClock:
    """假時鐘：sleep 一格一格往前走，到時間就在同一條執行緒呼叫登記的函式。

    登記的函式裡不可以再呼叫 sleep（丟 RuntimeError）。同一時間點的函式照登記順序執行。
    """

    def __init__(self, start: float = 1000.0) -> None:
        self._now = float(start)
        self._tasks: list[_Task] = []
        self._in_callback = False
        self.sleeps: list[float] = []  # 每次 sleep 的秒數，方便檢查

    def now(self) -> float:
        return self._now

    def every(self, interval: float, fn: Callable[[], Any], *, immediate: bool = False) -> _Task:
        """每 interval 秒呼叫 fn。第一次在登記後 interval 秒（immediate=True 則在登記當下的時間點）。
        回傳的物件有 cancel()。"""
        if interval <= 0:
            raise ValueError("interval 必須大於 0")
        task = _Task(fn, self._now if immediate else self._now + interval, interval)
        self._tasks.append(task)
        return task

    def after(self, delay: float, fn: Callable[[], Any]) -> _Task:
        """delay 秒後呼叫 fn 一次（FakeBoard 的 POST 計時用）。回傳的物件有 cancel()。"""
        if delay < 0:
            raise ValueError("delay 不可為負")
        task = _Task(fn, self._now + delay, None)
        self._tasks.append(task)
        return task

    def sleep(self, s: float) -> None:
        if self._in_callback:
            raise RuntimeError("登記的函式裡不可以呼叫 sleep")
        if s < 0:
            raise ValueError("sleep 不可為負")
        self.sleeps.append(s)
        target = self._now + s
        while True:
            pending = [t for t in self._tasks if not t.cancelled and not t.done and t.due <= target]
            if not pending:
                break
            task = min(pending, key=lambda t: t.due)  # min 取最早；同時間取先登記的
            self._now = max(self._now, task.due)
            task.count += 1
            if task.interval is None:
                task.done = True
            self._in_callback = True
            try:
                task.fn()
            finally:
                self._in_callback = False
            self._tasks = [t for t in self._tasks if not t.cancelled and not t.done]
        self._now = max(self._now, target)


# ---------------------------------------------------------------- 共用：紀錄呼叫和注入錯誤

class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self._errors: dict[str, list] = {}

    def fail(self, method: str, exc: BaseException, times: Optional[int] = 1) -> None:
        """讓 method 接下來 times 次呼叫丟 exc；times=None 表示永遠。"""
        self._errors[method] = [exc, times]

    def _enter(self, method: str, *args: Any) -> None:
        self.calls.append((method, *args))
        item = self._errors.get(method)
        if item:
            exc, times = item
            if times is not None:
                item[1] -= 1
                if item[1] <= 0:
                    del self._errors[method]
            raise exc

    def calls_of(self, method: str) -> list[tuple]:
        return [c for c in self.calls if c[0] == method]


# ---------------------------------------------------------------- Board

class FakeBoard(_Recorder):
    """假主機板模擬器。POST 計時用 FakeClock.after 登記。"""

    def __init__(self, clock: FakeClock, *, power: State = State.Off,
                 post_delay: float = 3.0, alive: bool = True) -> None:
        super().__init__()
        self.clock = clock
        self.post_delay = post_delay
        self._power = State(power)
        self._post_done = self._power is State.On
        self._pwrok = self._power is State.On
        self._guard = False
        self._alive = alive
        self._error: Optional[str] = None
        self._held = False
        self._post_task: Optional[_Task] = None
        self.events: list[BoardEvent] = []
        self.temperature = 30.5
        self.temperatures: list[float] = []  # set_temperature 的歷史

    # --- Board 介面
    def snapshot(self) -> BoardState:
        self._enter("snapshot")
        return BoardState(power=self._power, post_done=self._post_done, pwrok=self._pwrok,
                          psout=True, reset=True, guard=self._guard, alive=self._alive,
                          error=self._error)

    def events_since(self, t: float) -> list[BoardEvent]:
        self._enter("events_since", t)
        return [e for e in self.events if e.t >= t]

    def drop_pwrok(self) -> None:
        self._enter("drop_pwrok")
        self._pwrok = False
        self._set_off("fault")

    def hold_post(self) -> None:
        self._enter("hold_post")
        self._held = True

    def release_post(self) -> None:
        self._enter("release_post")
        self._held = False
        if self._power is State.On and not self._post_done and self._post_task is None:
            self._schedule_post()

    def set_temperature(self, celsius: float) -> None:
        self._enter("set_temperature", celsius)
        self.temperature = celsius
        self.temperatures.append(celsius)

    def start(self) -> None:
        self._enter("start")
        self._alive = True
        self._error = None

    def stop(self) -> None:
        self._enter("stop")
        self._alive = False

    # --- 測試用的劇本操作（不屬於 Board 介面）
    def _event(self, kind: EventKind, detail: str = "") -> None:
        self.events.append(BoardEvent(self.clock.now(), kind, detail))

    def _schedule_post(self) -> None:
        self._post_task = self.clock.after(self.post_delay, self._post_complete)

    def _post_complete(self) -> None:
        self._post_task = None
        if self._power is State.On and not self._held:
            self._post_done = True
            self._event(EventKind.POST_COMPLETE)
        # 被 hold 時不完成；release_post 會重新排程

    def _set_off(self, detail: str) -> None:
        if self._post_task is not None:
            self._post_task.cancel()
            self._post_task = None
        was_on = self._power is State.On
        self._power = State.Off
        self._post_done = False
        self._pwrok = False
        if was_on:
            self._event(EventKind.POWER_OFF, detail)

    def simulate_power_on(self) -> None:
        """模擬按下電源鍵開機：電源 On、PWROK 高，POST 在 post_delay 秒後完成（被 hold 則等放行）。"""
        if self._power is State.On:
            return
        self._power = State.On
        self._pwrok = True
        self._post_done = False
        self._event(EventKind.POWER_ON)
        if not self._held:
            self._schedule_post()

    def simulate_power_off(self, kind: str = "soft") -> None:
        """kind：soft／forced／fault。"""
        self._set_off(kind)

    def simulate_reset(self) -> None:
        """模擬 Reset 脈衝：電源維持，POST 重新完成。"""
        if self._power is not State.On:
            return
        self._event(EventKind.RESET_PULSE)
        if self._post_task is not None:
            self._post_task.cancel()
            self._post_task = None
        self._post_done = False
        if not self._held:
            self._schedule_post()

    def simulate_qemu_reset(self) -> None:
        """模擬 BMC 重置：進入保護期（呼叫 end_guard 結束）。"""
        self._event(EventKind.QEMU_RESET)
        self._guard = True

    def end_guard(self) -> None:
        self._guard = False
        self._event(EventKind.GUARD_END)

    def die(self, error: str = "QMP 斷線") -> None:
        """模擬模擬器故障：alive=False。"""
        self._alive = False
        self._error = error


# ---------------------------------------------------------------- IPMI

class FakeIpmi(_Recorder):
    """假 IPMI 用戶端。power 屬性是 power_status 回傳值；注入錯誤用 fail()。"""

    def __init__(self, *, power: Union[State, Callable[[], State]] = State.Off,
                 sel: Optional[list[SelEntry]] = None, mc_info_text: str = "",
                 valid_password: str = "good-pass") -> None:
        super().__init__()
        self.power = power
        self.sel = list(sel or [])
        self.mc_info_text = mc_info_text or "Firmware Revision         : 2.13\n"
        self.valid_password = valid_password
        self.on_chassis: Optional[Callable[[str], None]] = None  # chassis 被呼叫時的連動，例如驅動 FakeBoard

    def power_status(self, timeout: float) -> State:
        self._enter("power_status", timeout)
        return self.power() if callable(self.power) else State(self.power)

    def chassis(self, op: str) -> str:
        self._enter("chassis", op)
        if self.on_chassis:
            self.on_chassis(op)
        return f"Chassis Power Control: {op}"

    def sel_entries(self) -> list[SelEntry]:
        self._enter("sel_entries")
        return list(self.sel)

    def sel_last_id(self) -> Optional[int]:
        self._enter("sel_last_id")
        return self.sel[-1].record_id if self.sel else None

    def mc_info(self) -> str:
        self._enter("mc_info")
        return self.mc_info_text

    def cold_reset(self) -> None:
        self._enter("cold_reset")

    def try_password(self, pw: str) -> bool:
        self._enter("try_password", pw)
        return pw == self.valid_password


# ---------------------------------------------------------------- Redfish

Route = Union[tuple[int, Any], Callable[[str, str, Any, Any], tuple[int, Any]]]


class FakeRedfish(_Recorder):
    """假 Redfish 用戶端。routes 把路徑對應到 (code, json)，或 fn(method, path, body, auth)。
    沒有登記的路徑回 (404, {})。注入連線錯誤用 fail('get', TransportError(...))。"""

    def __init__(self, routes: Optional[dict[str, Route]] = None) -> None:
        super().__init__()
        self.routes: dict[str, Route] = dict(routes or {})

    def _dispatch(self, method: str, path: str, body: Any, auth: Any) -> tuple[int, Any]:
        route = self.routes.get(path)
        if route is None:
            return 404, {}
        if callable(route):
            return route(method, path, body, auth)
        return route

    def get(self, path: str, timeout: float, auth: Optional[tuple[str, str]] = None) -> tuple[int, Any]:
        self._enter("get", path, timeout, auth)
        return self._dispatch("GET", path, None, auth)

    def post(self, path: str, body: Any, timeout: float,
             auth: Optional[tuple[str, str]] = None) -> tuple[int, Any]:
        self._enter("post", path, body, timeout, auth)
        return self._dispatch("POST", path, body, auth)


# ---------------------------------------------------------------- Journal

def make_journal_id(seq: int, boot_id: str = "boot0") -> str:
    """產生和實測相同格式的 Id：base64 的 systemd 游標 s=…;i=<16 進位>;b=…;m=…;t=…;x=…"""
    cursor = f"s=abc;i={seq:x};b={boot_id};m=0;t=0;x=0"
    return base64.b64encode(cursor.encode()).decode()


class FakeJournalReader(_Recorder):
    """假 Journal 讀取器。append() 加紀錄；rotate() 之後舊標記讀取會丟 JournalRotated。"""

    def __init__(self, boot_id: str = "boot0") -> None:
        super().__init__()
        self.boot_id = boot_id
        self.entries: list[JournalEntry] = []
        self._seqs: list[int] = []
        self._next_seq = 1
        self._rotated_before = 0  # 位置小於這個值的紀錄已被輪替掉

    def append(self, message: str, created: float = 0.0, *, boot_id: Optional[str] = None,
               seq: Optional[int] = None) -> JournalEntry:
        seq = self._next_seq if seq is None else seq
        self._next_seq = max(self._next_seq, seq) + 1
        entry = JournalEntry(make_journal_id(seq, boot_id or self.boot_id), created, message)
        self.entries.append(entry)
        self._seqs.append(seq)
        return entry

    def rotate(self, keep_last: int = 0) -> None:
        """丟掉舊紀錄，只留最後 keep_last 筆。"""
        drop = max(0, len(self.entries) - keep_last)
        self.entries = self.entries[drop:]
        self._seqs = self._seqs[drop:]
        self._rotated_before += drop

    def mark(self) -> JournalMark:
        self._enter("mark")
        if not self.entries:
            return JournalMark(position=self._rotated_before - 1, id="", boot_id="", seq=-1)
        last = self.entries[-1]
        return JournalMark(position=self._rotated_before + len(self.entries) - 1, id=last.id,
                           boot_id=self.boot_id, seq=self._seqs[-1])

    def read_since(self, mark: JournalMark, before: int = 0) -> list[JournalEntry]:
        self._enter("read_since", mark, before)
        if mark.position >= 0 and mark.position < self._rotated_before:
            raise JournalRotated("標記已被輪替掉")
        start = mark.position + 1 - self._rotated_before
        start = max(0, start - before)
        return list(self.entries[start:])


class FakeRedactor:
    """假遮蔽器：登記過的字串換成 ***。"""

    def __init__(self) -> None:
        self.secrets: list[str] = []

    def add(self, secret: str) -> None:
        if secret:
            self.secrets.append(secret)

    def redact(self, text: str) -> str:
        for s in sorted(self.secrets, key=len, reverse=True):
            text = text.replace(s, "***")
        return text


# ---------------------------------------------------------------- RoundSource

@dataclass
class RoundSpec:
    """劇本裡一輪的內容。NA 的值用 State.NA。duration 是這一輪花的秒數。"""
    ipmi: State = State.On
    redfish: State = State.On
    power: State = State.On
    pwrok: State = State.On
    duration: float = 0.3


Script = Union[RoundSpec, Callable[[int, float], RoundSpec]]


class FakeRoundSource:
    """照劇本回值，不 sleep（Poller.step 在 FakeClock 的登記函式裡，不可呼叫 sleep）。
    script：{輪次編號: RoundSpec}；沒有登記的輪次用 default
    （RoundSpec，或 fn(seq, now) -> RoundSpec，可以依時間變化）。"""

    def __init__(self, clock: FakeClock, default: Optional[Script] = None,
                 script: Optional[dict[int, RoundSpec]] = None) -> None:
        self.clock = clock
        self.default: Script = default or RoundSpec()
        self.script: dict[int, RoundSpec] = dict(script or {})
        self.reads: list[int] = []

    def read(self, seq: int) -> Round:
        self.reads.append(seq)
        now = self.clock.now()
        if seq in self.script:
            spec = self.script[seq]
        elif callable(self.default):
            spec = self.default(seq, now)
        else:
            spec = self.default
        raw = {k: ("" if v is State.NA else str(v)) for k, v in
               (("ipmi", spec.ipmi), ("redfish", spec.redfish), ("power", spec.power), ("pwrok", spec.pwrok))}
        return Round(seq, now, now + spec.duration, spec.ipmi, spec.redfish, spec.power, spec.pwrok, raw)


# ---------------------------------------------------------------- 範例 RunReport

SAMPLE_KNOWN_FINDING = KnownFinding("KF-1", "fault_pwrok_drop_event_logged", "power_loss_not_logged")

_NASTY = '<script>alert("x&y")</script> & "引號" 中文'


def make_sample_report() -> RunReport:
    """填滿的範例：五種狀態、兩種時間窗、壓力統計、含 <&" 和中文的文字。每次呼叫回傳新物件。
    outcome 是 completed；因為有 fail 和 blocked，exit_code 是 1。"""
    t0 = 1000.0
    rounds: list[Round] = []
    for i in range(40):
        t = t0 + i * 0.5
        ipmi = State.On if i < 20 else State.Off
        redfish = State.Off if 10 <= i < 14 else (State.On if i < 20 else State.Off)
        if 10 <= i < 14:
            redfish, ipmi = State.Off, State.On  # 不一致：Redfish 已 Off，IPMI 還是 On
        power = State.On if i < 10 else State.Off
        if i >= 20:
            power = State.Off
        pwrok = State.On if i < 10 else State.Off
        if 30 <= i < 33:
            ipmi = State.NA  # 無法取得
        dur = 0.35 + (i % 5) * 0.05
        raw = {"ipmi": "" if ipmi is State.NA else f"Chassis Power is {str(ipmi).lower()}",
               "redfish": str(redfish), "power": str(power), "pwrok": str(pwrok)}
        rounds.append(Round(i, t, t + dur, ipmi, redfish, power, pwrok, raw))

    windows = [
        Window(WindowKind.MISMATCH, rounds[10].start, rounds[14].start, tuple(rounds[10:14])),
        Window(WindowKind.NO_DATA, rounds[30].start, rounds[33].start, tuple(rounds[30:33])),
    ]
    board_events = [
        BoardEvent(t0 + 0.0, EventKind.POWER_ON),
        BoardEvent(t0 + 3.1, EventKind.POST_COMPLETE),
        BoardEvent(t0 + 5.0, EventKind.POWER_OFF, "forced"),
        BoardEvent(t0 + 6.0, EventKind.POWER_OFF, "soft"),
        BoardEvent(t0 + 7.0, EventKind.POWER_OFF, "fault"),
        BoardEvent(t0 + 8.0, EventKind.RESET_PULSE),
        BoardEvent(t0 + 9.0, EventKind.QEMU_RESET),
        BoardEvent(t0 + 10.0, EventKind.GUARD_END),
    ]
    commands = [
        CommandRecord(t0 + 1.0, 0.13, "ipmi", "ipmitool -I lanplus -H 127.0.0.1 chassis power status",
                      "Chassis Power is on", "power_on_ipmi"),
        CommandRecord(t0 + 2.0, 0.2, "redfish", "POST /redfish/v1/Systems/system/Actions/ComputerSystem.Reset",
                      '{"error": "<&\\"> 失敗 中文"}', "power_force_off_redfish"),
        CommandRecord(t0 + 3.0, 0.1, "redfish", 'GET /redfish/v1/?a=<&">', _NASTY, ""),
    ]
    results = [
        TestResult("info_firmware_version", "BMC 韌體版本可讀取", "AC-18", Status.PASS,
                   start=t0, end=t0 + 1.0),
        TestResult("power_force_off_redfish", "Redfish ForceOff 後三方都 Off", "AC-9", Status.FAIL,
                   start=t0 + 1.0, end=t0 + 16.0, reason=f"逾時：{_NASTY}",
                   expected="三方 Off", actual="IPMI 仍是 On",
                   evidence=(f"證據一：{_NASTY}", "證據二：IPMI 一直回報 On"),
                   extra={"note": "<&\">"}),
        TestResult("fault_pwrok_drop_event_logged", "PWROK 掉電後 SEL 或 EventLog 有紀錄", "AC-15",
                   Status.KNOWN, finding="power_loss_not_logged", start=t0 + 16.0, end=t0 + 32.0,
                   reason="15 秒內沒有新增任何紀錄", expected="有新增紀錄", actual="沒有新增",
                   evidence=("新增的 SEL：無",), kf="KF-1"),
        TestResult("fault_bmc_reset_recovery", "BMC 重開後恢復", "AC-17", Status.BLOCKED,
                   start=t0 + 32.0, end=t0 + 40.0, reason=f"BMC 失聯：{_NASTY}"),
        TestResult("power_cycle_when_off_redfish", "關機時送 PowerCycle（觀察）", "AC-12", Status.OBSERVE,
                   start=t0 + 40.0, end=t0 + 50.0, reason="BMC 回成功但電源沒有動作"),
    ]
    cycles = [
        CycleStat(1, True, 4.0, 5.3, 1.2, 12.4),
        CycleStat(2, True, 4.1, 5.2, 1.0, 12.3),
        CycleStat(3, False, 4.0, None, None, 30.0, f"逾時：{_NASTY}"),
    ]
    env = EnvInfo("e3c246d4i.static.mtd", "d58b9b1a95b9655197928b8aacc7b8ac615b8ac59bdc82036fbd7bb8f6607b1d",
                  True, "8.2.2", "2.13.0", "2.13")
    code = exit_code(Outcome.COMPLETED, results)
    return RunReport(
        wall_start=1_790_000_000.0, duration=120.5, outcome=Outcome.COMPLETED, exit_code=code,
        exit_meaning=EXIT_MEANINGS[code], env=env, results=results, rounds=rounds, windows=windows,
        board_events=board_events, commands=commands, cycles=cycles, bmc_reset_outage_s=61.4,
        console_log_path="logs/qemu-console.log",
        warnings=[f"警告：{_NASTY}"], mono_start=t0,
    )
