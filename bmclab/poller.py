"""輪詢、時間窗、失聯。

判斷全部在 Poller.step()，同步、自己不開執行緒：
- 正式執行：PollThread 每 0.5 秒呼叫一次 step()。
- 單元測試：FakeClock.every(0.5, poller.step)。

正式執行的組法：
    source = LiveRoundSource(ipmi, redfish, board)
    poller = Poller(source)
    thread = PollThread(poller); thread.start()
    ...
    thread.stop()      # 最多等 2 秒，回傳有沒有停下來
"""
from __future__ import annotations

import threading
import time
from bisect import bisect_right
from contextlib import contextmanager
from typing import Callable, Iterable, Iterator, Optional

from bmclab import types as T
from bmclab.types import Round, State, TransportError, Window, WindowKind

ROUND_INTERVAL = 0.5   # 每 0.5 秒開始一輪
ROUND_LIMIT = 0.9      # 一輪的硬上限，也是單一請求的逾時
LOST_AFTER = 10.0      # 任一來源連續 10 秒 NA 就是失聯
SYSTEM_PATH = "/redfish/v1/Systems/system"

SOURCES = {"ipmi": "IPMI", "redfish": "Redfish"}

REDFISH_STATES = {
    "On": State.On, "Off": State.Off,
    "PoweringOn": State.Transition, "PoweringOff": State.Transition,
}


class RealClock:
    """正式執行用的時鐘。"""

    def now(self) -> float:
        return time.monotonic()

    def sleep(self, s: float) -> None:
        time.sleep(s)


# ---------------------------------------------------------------- 一輪的判斷

def bmc_na(r: Round) -> bool:
    """這一輪有沒有 BMC 來源拿不到值。"""
    return r.ipmi is State.NA or r.redfish is State.NA


def classify_round(r: Round) -> Optional[WindowKind]:
    """三方都拿得到且一致回 None，否則回這一輪屬於哪種時間窗。PWROK 腳位不算三方。"""
    values = (r.ipmi, r.redfish, r.power)
    got = {v for v in values if v is not State.NA}
    if State.Transition in got or len(got) > 1:
        return WindowKind.MISMATCH
    if State.NA in values:
        return WindowKind.NO_DATA
    return None


def compute_windows(rounds: Iterable[Round], end: Optional[float] = None) -> list[Window]:
    """從輪次算出時間窗。最後一段還沒結束時，用 end（沒給就用最後一輪的結束時間）收尾。"""
    out: list[Window] = []
    samples: list[Round] = []

    def close(t: float) -> None:
        mismatch = any(classify_round(s) is WindowKind.MISMATCH for s in samples)
        kind = WindowKind.MISMATCH if mismatch else WindowKind.NO_DATA
        out.append(Window(kind, samples[0].start, t, tuple(samples)))
        samples.clear()

    for r in rounds:
        if classify_round(r) is not None:
            samples.append(r)
        elif samples:
            close(r.start)
    if samples:
        close(samples[-1].end if end is None else end)
    return out


# ---------------------------------------------------------------- Poller

class Poller:
    """輪次時間軸和失聯判斷。step() 由一條執行緒呼叫，其他方法任何執行緒都可以讀。"""

    def __init__(self, source: T.RoundSource, clock: Optional[T.Clock] = None) -> None:
        self._source = source
        self._clock = clock or RealClock()
        self._lock = threading.Lock()
        self._rounds: list[Round] = []
        self._seq = 0
        self._pending: Optional[float] = None
        self._na_since: dict[str, float] = {}   # 來源 → 這串 NA 的第一輪開始時間
        self._na_last: dict[str, float] = {}    # 來源 → 這串 NA 的最後一輪開始時間
        self._outages = 0
        self._count_from = float("-inf")        # 這個時間之前開始的 NA 不計入失聯
        self.error: Optional[str] = None        # 輪詢執行緒自己壞掉的原因

    def step(self) -> None:
        """同步的一輪：讀一輪、寫進時間軸、更新失聯。"""
        with self._lock:
            seq = self._seq
            self._seq += 1
            self._pending = self._clock.now()
        try:
            r = self._source.read(seq)
        except BaseException:
            with self._lock:
                self._pending = None
            raise
        with self._lock:
            self._pending = None
            self._rounds.append(r)
            for name in SOURCES:
                if getattr(r, name) is not State.NA:
                    self._na_since.pop(name, None)
                    self._na_last.pop(name, None)
                elif self._outages == 0 and r.start >= self._count_from:
                    self._na_since.setdefault(name, r.start)
                    self._na_last[name] = r.start

    # --- 讀取
    def rounds(self) -> list[Round]:
        with self._lock:
            return list(self._rounds)

    def rounds_since(self, t: float) -> list[Round]:
        """t 之後（不含）才開始的輪次。"""
        with self._lock:
            return self._rounds[bisect_right(self._rounds, t, key=lambda r: r.start):]

    def latest(self) -> Optional[Round]:
        with self._lock:
            return self._rounds[-1] if self._rounds else None

    def pending_start(self) -> Optional[float]:
        """正在查、還沒結果的那一輪的開始時間；沒有就是 None。"""
        with self._lock:
            return self._pending

    def windows(self, start: float = float("-inf"), end: Optional[float] = None) -> list[Window]:
        """時間窗。給 start、end（測項的起訖）就只算那段時間，跨測項的會被切開。"""
        rounds = [r for r in self.rounds() if r.start >= start and (end is None or r.start < end)]
        return compute_windows(rounds, end)

    # --- 失聯
    def lost_sources(self) -> list[str]:
        """失聯的來源顯示名稱。停用失聯時一律是空的。"""
        with self._lock:
            if self._outages:
                return []
            return [label for name, label in SOURCES.items()
                    if name in self._na_since
                    and self._na_last[name] - self._na_since[name] >= LOST_AFTER - 1e-6]

    def lost(self) -> bool:
        return bool(self.lost_sources())

    @property
    def outage_expected(self) -> bool:
        with self._lock:
            return self._outages > 0

    @contextmanager
    def expected_outage(self) -> Iterator[None]:
        """區塊內不判失聯。離開時（不論原因）重新啟用，10 秒從離開時重新算起。"""
        with self._lock:
            self._outages += 1
            self._na_since.clear()
            self._na_last.clear()
        try:
            yield
        finally:
            with self._lock:
                self._outages -= 1
                self._count_from = self._clock.now()


# ---------------------------------------------------------------- 執行緒

def next_delay(start: float, now: float, interval: float = ROUND_INTERVAL) -> float:
    """上一輪在 start 開始，現在是 now，還要等幾秒才開始下一輪。超過就立刻開始，
    所以間隔最多是一輪的上限 0.9 秒，不會超過 1 秒。"""
    return max(0.0, start + interval - now)


class PollThread:
    """很薄的執行緒：step()，再等到下一個 0.5 秒。"""

    def __init__(self, poller: Poller, interval: float = ROUND_INTERVAL) -> None:
        self._poller = poller
        self._interval = interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="bmclab-poller", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            start = time.monotonic()
            try:
                self._poller.step()
            except Exception as e:
                # 不可以安靜地停掉：執行器看到 error 會當成工具錯誤
                self._poller.error = f"輪詢執行緒出錯：{type(e).__name__}: {e}"
                return
            self._stop.wait(next_delay(start, time.monotonic(), self._interval))

    def stop(self, timeout: float = 2.0) -> bool:
        """叫執行緒停，最多等 timeout 秒。回傳有沒有停下來。沒啟動過也可以呼叫。"""
        self._stop.set()
        if self._thread.ident is not None:
            self._thread.join(timeout)
        return not self._thread.is_alive()


class LiveRoundSource:
    """真的查一輪：IPMI、Redfish 各一條工作執行緒同時查，超過上限就不等。

    每個請求帶輪次編號；該輪關閉後才回來的值丟掉。前一個請求還沒回來時不送新的，記 NA。
    """

    def __init__(self, ipmi: T.Ipmi, redfish: T.Redfish, board: T.Board, *,
                 limit: float = ROUND_LIMIT, clock: Optional[T.Clock] = None) -> None:
        self.limit = limit
        self._board = board
        self._clock = clock or RealClock()
        self._cond = threading.Condition()
        self._open_seq: Optional[int] = None
        self._jobs: dict[str, Optional[int]] = {"ipmi": None, "redfish": None}  # None 表示閒著
        self._values: dict[str, tuple[State, str]] = {}
        self.last_errors: dict[str, str] = {}   # 來源 → 最近一次拿不到值的原因，除錯用
        readers: dict[str, Callable[[], tuple[State, str]]] = {
            "ipmi": lambda: self._read_ipmi(ipmi),
            "redfish": lambda: self._read_redfish(redfish),
        }
        for name, reader in readers.items():
            threading.Thread(target=self._worker, args=(name, reader),
                             name=f"bmclab-{name}", daemon=True).start()

    def _read_ipmi(self, ipmi: T.Ipmi) -> tuple[State, str]:
        state = State(ipmi.power_status(self.limit))
        return state, "" if state is State.NA else str(state)

    def _read_redfish(self, redfish: T.Redfish) -> tuple[State, str]:
        code, body = redfish.get(SYSTEM_PATH, self.limit)
        value = body.get("PowerState") if isinstance(body, dict) else None
        if code != 200 or value not in REDFISH_STATES:
            raise TransportError(f"HTTP {code}，PowerState={value!r}")
        return REDFISH_STATES[value], value

    def _worker(self, name: str, reader: Callable[[], tuple[State, str]]) -> None:
        while True:
            with self._cond:
                self._cond.wait_for(lambda: self._jobs[name] is not None)
                seq = self._jobs[name]
            try:
                value, error = reader(), ""
            except Exception as e:
                value, error = (State.NA, ""), f"{type(e).__name__}: {e}"
            with self._cond:
                self._jobs[name] = None
                if error:
                    self.last_errors[name] = error
                if seq == self._open_seq:  # 遲到的值丟棄
                    self._values[name] = value
                self._cond.notify_all()

    def busy(self, name: str) -> bool:
        """這個來源的請求還沒回來。"""
        with self._cond:
            return self._jobs[name] is not None

    def read(self, seq: int) -> Round:
        start = self._clock.now()
        power = pwrok = State.NA
        try:
            st = self._board.snapshot()
            if st.alive:
                power, pwrok = st.power, State.On if st.pwrok else State.Off
        except Exception as e:
            self.last_errors["board"] = f"{type(e).__name__}: {e}"
        with self._cond:
            self._values = {}
            self._open_seq = seq
            sent = [name for name, job in self._jobs.items() if job is None]
            for name in sent:
                self._jobs[name] = seq
            self._cond.notify_all()
            remaining = self.limit - (self._clock.now() - start)
            self._cond.wait_for(lambda: all(n in self._values for n in sent), max(0.0, remaining))
            self._open_seq = None
            values = dict(self._values)
        ipmi, redfish = (values.get(n, (State.NA, "")) for n in ("ipmi", "redfish"))
        raw = {"ipmi": ipmi[1], "redfish": redfish[1],
               "power": "" if power is State.NA else str(power),
               "pwrok": "" if pwrok is State.NA else str(pwrok)}
        return Round(seq, start, self._clock.now(), ipmi[0], redfish[0], power, pwrok, raw)
