"""共用型別、例外、介面和 exit code 計算。

其他任務只用不改。時間一律是 time.monotonic() 的值（秒，浮點數）；
RunReport.wall_start 加上 (t - RunReport.mono_start) 可換算成牆上時間。
"""
from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Any, ContextManager, Optional, Protocol, runtime_checkable


# ---------------------------------------------------------------- 列舉

class State(enum.StrEnum):
    """一方回報的電源（或腳位）狀態。"""
    On = "On"
    Off = "Off"
    Transition = "Transition"  # 轉換中（例如 Redfish 的 PoweringOn／PoweringOff）
    NA = "NA"                  # 這一輪拿不到值（逾時、連不上、遲到被丟棄）


class Status(enum.StrEnum):
    """測項結果。"""
    PASS = "pass"
    FAIL = "fail"
    KNOWN = "known"      # 失敗，但符合已知發現
    BLOCKED = "blocked"  # 無法執行（無法判斷）
    OBSERVE = "observe"  # 只是觀察，不影響 exit code


class Outcome(enum.StrEnum):
    """一次執行的結局。"""
    COMPLETED = "completed"
    INTERRUPTED = "interrupted"  # Ctrl+C 或訊號
    NOT_READY = "not_ready"      # BMC 沒有在期限內就緒


class WindowKind(enum.StrEnum):
    MISMATCH = "mismatch"  # 兩個拿得到的值不同，或有轉換中
    NO_DATA = "no_data"    # 整段只有 NA，其他值一致；報告標成「無法取得」


class EventKind(enum.StrEnum):
    """主機板模擬器事件種類。"""
    POWER_ON = "power_on"
    POWER_OFF = "power_off"        # detail: soft | forced | fault
    RESET_PULSE = "reset_pulse"
    POST_COMPLETE = "post_complete"
    QEMU_RESET = "qemu_reset"      # BMC 自己重置（QMP RESET 事件）
    GUARD_END = "guard_end"        # 重置後的保護期結束


def _coerce(enum_type: type, value: Any) -> Any:
    """字串或列舉都收，不合法的值丟 ValueError（抓打錯字）。"""
    return enum_type(value)


def _set(obj: Any, name: str, value: Any) -> None:
    object.__setattr__(obj, name, value)  # frozen dataclass 的初始化用


# ---------------------------------------------------------------- 資料型別

@dataclass(frozen=True)
class Round:
    """一輪查詢（每 0.5 秒一輪，上限 0.9 秒）。"""
    seq: int          # 輪次編號，從 0 開始
    start: float      # 開始時間（monotonic 秒）
    end: float        # 結束時間（monotonic 秒），耗時 = end - start
    ipmi: State       # IPMI 回報的電源
    redfish: State    # Redfish 回報的 PowerState
    power: State      # 模擬器的實際電源
    pwrok: State      # BMC 端 PWROK 腳位（高電位 = On）
    raw: dict[str, str] = field(default_factory=dict)
    # 三方原始值，鍵為 "ipmi"／"redfish"／"power"／"pwrok"；NA 時為空字串

    def __post_init__(self) -> None:
        for name in ("ipmi", "redfish", "power", "pwrok"):
            _set(self, name, _coerce(State, getattr(self, name)))

    @property
    def duration(self) -> float:
        return self.end - self.start


@dataclass(frozen=True)
class Window:
    """時間窗註記（只是註記，不影響通過與否）。"""
    kind: WindowKind          # mismatch 或 no_data
    start: float              # 第一個符合的輪次的開始時間
    end: float                # 下一個三方都拿得到且一致的輪次的開始時間
    samples: tuple[Round, ...] = ()  # 窗內每一輪（三方值和耗時）

    def __post_init__(self) -> None:
        _set(self, "kind", _coerce(WindowKind, self.kind))
        _set(self, "samples", tuple(self.samples))

    @property
    def length(self) -> float:
        return self.end - self.start


@dataclass(frozen=True)
class BoardEvent:
    """主機板模擬器產生的事件。"""
    t: float              # 發生時間（monotonic 秒）
    kind: EventKind       # 見 EventKind
    detail: str = ""      # power_off 為 soft／forced／fault；其他種類可為空

    def __post_init__(self) -> None:
        _set(self, "kind", _coerce(EventKind, self.kind))


@dataclass(frozen=True)
class BoardState:
    """Board.snapshot() 的回傳值，一個時間點的腳位和狀態。"""
    power: State           # 實際電源，只會是 On 或 Off
    post_done: bool        # POST 腳位：True 表示 POST 完成
    pwrok: bool            # PWROK 腳位（True = 高電位）
    psout: bool            # PSOUT 腳位（True = 高電位，未按下）
    reset: bool            # RESETCON 腳位（True = 高電位，未按下）
    guard: bool            # True 表示在重置後的保護期，不看腳位
    alive: bool            # 模擬器執行緒還活著
    error: Optional[str] = None  # alive 為 False 時的原因

    def __post_init__(self) -> None:
        _set(self, "power", _coerce(State, self.power))


@dataclass(frozen=True)
class CommandRecord:
    """一筆指令紀錄。內容在產生時就已遮蔽密碼。"""
    t: float          # 送出時間（monotonic 秒）
    duration: float   # 耗時（秒）
    channel: str      # "ipmi" 或 "redfish"（Journal 讀取也算 redfish）
    request: str      # 已遮蔽的請求（ipmitool 參數，或 "GET /redfish/v1/..."）
    response: str     # 已遮蔽的回應或錯誤訊息
    test: str         # 當時進行的測項名稱，沒有則為空字串


@dataclass(frozen=True)
class SelEntry:
    """解自 raw 0x0a 0x43 回應位元組的一筆 SEL。"""
    record_id: int     # 紀錄編號
    timestamp: int     # BMC 時鐘的 Unix 秒
    sensor_type: int   # sensor 類型（例如 0x12）
    sensor_num: int    # sensor 編號
    event_type: int    # 事件類型（例如 0x6f）
    data: bytes        # 事件資料 3 位元組


@dataclass(frozen=True)
class JournalEntry:
    """Redfish BMC Journal 的一筆。"""
    id: str         # Redfish 的 Id（base64 的 systemd 游標）
    created: float  # Created 換成 Unix 秒（BMC 時鐘，UTC）；由讀取器負責解析
    message: str    # Message 全文


@dataclass(frozen=True)
class JournalMark:
    """Journal 的讀取標記。"""
    position: int   # 取標記時最後一筆的位置（從 0 起算；沒有任何紀錄為 -1）
    id: str         # 該筆的 Id；沒有紀錄為空字串
    boot_id: str    # 該筆的開機識別碼（游標的 b=）；沒有紀錄為空字串
    seq: int        # 該筆的流水號（游標 i= 的 16 進位值）；沒有紀錄為 -1


@dataclass(frozen=True)
class TestResult:
    """一個測項的結果。每個宣告的測項保證剛好一個。"""
    __test__ = False  # 避免 unittest／pytest 把它當測試類別

    name: str                         # 測項名稱，例如 power_force_off_redfish
    title: str                        # 繁體中文說明：測什麼
    ac: str                           # 對應驗收標準，例如 "AC-9"
    status: Status
    finding: Optional[str] = None     # 發現代碼；只有測項確認了某個發現才有值，例如 power_loss_not_logged
    start: float = 0.0                # 開始時間（monotonic 秒）
    end: float = 0.0                  # 結束時間（monotonic 秒）
    reason: str = ""                  # 失敗或無法執行的原因（已遮蔽）
    expected: str = ""                # 預期（失敗時填）
    actual: str = ""                  # 實際（失敗時填）
    evidence: tuple[str, ...] = ()    # 證據，每項一行文字（已遮蔽）
    kf: Optional[str] = None          # 已知發現 id（status 為 known 時，例如 KF-1）
    extra: dict[str, Any] = field(default_factory=dict)  # 測項專屬資料，不影響判定

    def __post_init__(self) -> None:
        _set(self, "status", _coerce(Status, self.status))
        _set(self, "evidence", tuple(self.evidence))

    @property
    def duration(self) -> float:
        return self.end - self.start


@dataclass(frozen=True)
class KnownFinding:
    """設定檔裡的已知發現（bmclab.toml 的 [known_findings.<id>]）。"""
    id: str       # 例如 KF-1
    test: str     # 綁定的測項名稱
    finding: str  # 綁定的發現代碼


@dataclass(frozen=True)
class CycleStat:
    """壓力回歸一次電源循環的統計。"""
    index: int                 # 第幾次，從 1 起算
    ok: bool                   # 這次是否通過
    off_s: Optional[float]     # 到 Off 的秒數；沒量到為 None
    on_s: Optional[float]      # Off 之後到 On 的秒數；沒量到為 None
    converge_s: Optional[float]  # 三方一致的收斂秒數；沒量到為 None
    total_s: Optional[float]   # 整次循環秒數；沒量到為 None
    reason: str = ""           # 失敗原因，成功為空字串


@dataclass(frozen=True)
class EnvInfo:
    """環境資訊。"""
    image_name: str                       # 映像檔檔名
    image_sha256: str                     # 實際算出的 sha256
    sha_ok: bool                          # 是否等於設定檔的預期值；False 時不套用已知發現
    qemu_version: str                     # 例如 8.2.2；不明為空字串
    bmc_version_redfish: Optional[str] = None  # Redfish 讀到的韌體版本；沒讀到為 None
    bmc_version_ipmi: Optional[str] = None     # mc info 讀到的韌體版本；沒讀到為 None


@dataclass
class RunReport:
    """report.py 的唯一輸入。"""
    wall_start: float                 # 開始的牆上時間（Unix 秒）
    duration: float                   # 總耗時（秒）
    outcome: Outcome                  # completed／interrupted／not_ready
    exit_code: int                    # 0／1／2／3，由 exit_code() 算出
    exit_meaning: str                 # exit code 的中文說明
    env: EnvInfo
    results: list[TestResult] = field(default_factory=list)
    rounds: list[Round] = field(default_factory=list)          # 全部輪次，依時間排序
    windows: list[Window] = field(default_factory=list)        # 全部時間窗，依時間排序
    board_events: list[BoardEvent] = field(default_factory=list)
    commands: list[CommandRecord] = field(default_factory=list)
    cycles: list[CycleStat] = field(default_factory=list)      # 壓力回歸，沒跑為空
    bmc_reset_outage_s: Optional[float] = None  # AC-17 的無法連線時間；沒量到為 None
    console_log_path: Optional[str] = None      # 主控台 log 在報告資料夾內的相對路徑
    warnings: list[str] = field(default_factory=list)          # 例如 sha256 不符警告
    mono_start: float = 0.0           # wall_start 對應的 monotonic 值，換算牆上時間用

    def __post_init__(self) -> None:
        self.outcome = _coerce(Outcome, self.outcome)


# ---------------------------------------------------------------- 例外

class CheckFailed(Exception):
    """測項判定失敗。"""

    def __init__(self, reason: str, finding: Optional[str] = None,
                 expected: str = "", actual: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.finding = finding    # 只有確認了某個發現才給
        self.expected = expected
        self.actual = actual


class CheckBlocked(Exception):
    """測項無法判斷，記成無法執行。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class TransportError(Exception):
    """連不上或逾時，沒有回應。"""


class ReadError(Exception):
    """有回應，但內容不完整或解析不了。"""


class JournalRotated(ReadError):
    """Journal 標記已被輪替掉。"""


class BmcLost(Exception):
    """BMC 失聯。"""


class BoardLost(Exception):
    """主機板模擬器不在了。"""


# ---------------------------------------------------------------- exit code

EXIT_MEANINGS: dict[int, str] = {
    0: "沒有失敗、已知發現和無法執行",
    1: "有失敗或無法執行的測項（含被中斷、模擬器中途結束）",
    2: "前置條件不符、參數錯誤，或 BMC 沒有在期限內就緒",
    3: "失敗都是已知發現，沒有其他失敗或無法執行",
}


def exit_code(outcome: Any, results: Any) -> int:
    """依規格算 exit code。

    not_ready 是 2；interrupted 是 1；completed 時：
    有失敗或無法執行是 1；只有已知發現是 3；其餘是 0（觀察不影響）。
    補充規則：completed 但完全沒有結果（沒跑任何測項）算 1，
    因為「全部通過」不能建立在什麼都沒測上。
    """
    outcome = Outcome(outcome)
    if outcome is Outcome.NOT_READY:
        return 2
    if outcome is Outcome.INTERRUPTED:
        return 1
    statuses = {Status(r.status) for r in results}
    if not statuses:
        return 1
    if Status.FAIL in statuses or Status.BLOCKED in statuses:
        return 1
    if Status.KNOWN in statuses:
        return 3
    return 0


# ---------------------------------------------------------------- 介面

@runtime_checkable
class Board(Protocol):
    """主機板模擬器。"""
    def snapshot(self) -> BoardState: ...
    def events_since(self, t: float) -> list[BoardEvent]:
        """回傳 t >= 給定值（含）的事件，依時間排序。"""
        ...
    def drop_pwrok(self) -> None: ...
    def hold_post(self) -> None: ...
    def release_post(self) -> None: ...
    def set_temperature(self, celsius: float) -> None: ...
    def start(self) -> None: ...
    def stop(self) -> None: ...


@runtime_checkable
class Ipmi(Protocol):
    """IPMI 用戶端（ipmitool）。連不上或逾時丟 TransportError。"""
    def power_status(self, timeout: float) -> State:
        """chassis power status；只會回 On 或 Off。"""
        ...
    def chassis(self, op: str) -> str:
        """chassis power <op>（on／off／soft／reset／cycle），回傳輸出文字。不自動重送。"""
        ...
    def sel_entries(self) -> list[SelEntry]: ...
    def sel_last_id(self) -> Optional[int]:
        """最後一筆 SEL 的紀錄編號；清單是空的回 None。"""
        ...
    def mc_info(self) -> str:
        """mc info 的輸出文字。"""
        ...
    def cold_reset(self) -> None: ...
    def try_password(self, pw: str) -> bool:
        """用給定密碼連線一次。True 表示被接受，False 表示被拒（RAKP 2 HMAC is invalid）。"""
        ...


@runtime_checkable
class Redfish(Protocol):
    """Redfish 用戶端。有 HTTP 回應一律回傳 (code, json)；連不上才丟 TransportError。"""
    def get(self, path: str, timeout: float,
            auth: Optional[tuple[str, str]] = None) -> tuple[int, Any]: ...
    def post(self, path: str, body: Any, timeout: float,
             auth: Optional[tuple[str, str]] = None) -> tuple[int, Any]: ...


@runtime_checkable
class JournalReader(Protocol):
    """BMC Journal 讀取器。可能丟 TransportError、ReadError、JournalRotated。"""
    def mark(self) -> JournalMark: ...
    def read_since(self, mark: JournalMark, before: int = 0) -> list[JournalEntry]:
        """標記之後新增的紀錄；before > 0 時再多帶標記之前（含）的 before 筆。"""
        ...


@runtime_checkable
class Redactor(Protocol):
    def add(self, secret: str) -> None: ...
    def redact(self, text: str) -> str: ...


@runtime_checkable
class Clock(Protocol):
    def now(self) -> float: ...
    def sleep(self, s: float) -> None: ...


@runtime_checkable
class RoundSource(Protocol):
    def read(self, seq: int) -> Round:
        """查一輪，含 0.9 秒上限和丟棄遲到的值。"""
        ...


@runtime_checkable
class Poller(Protocol):
    def step(self) -> None:
        """同步的一輪：讀一輪、寫進時間軸、更新失聯和時間窗。"""
        ...
    def rounds(self) -> list[Round]: ...
    def lost(self) -> bool: ...
    def expected_outage(self) -> ContextManager[None]: ...
