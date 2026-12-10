"""主機板模擬器：獨佔 QMP，用 GPIO 模擬 x86 主機板的電源腳位和溫度 sensor。

一條 daemon 執行緒每 20 毫秒跑一圈：先處理 QMP 事件，再判斷腳位。
QMP 只接受一個連線，所以所有指令（含 drop_pwrok、set_temperature）都經指令佇列由這條執行緒送出。
"""
from __future__ import annotations

import json
import queue
import re
import select
import socket
import threading
import time
from typing import Any, Optional

from bmclab.types import BoardEvent, BoardLost, BoardState, Clock, EventKind, State

GPIO_PATH = "/machine/soc/gpio"
PSOUT = "gpioD1"       # BMC_PSOUT：電源鍵，低電位有效，BMC -> 主機板
RESETCON = "gpioD3"    # RESETCON：Reset，低電位有效，BMC -> 主機板
PWROK = "gpioH1"       # O_PWROK：高電位有效，主機板 -> BMC
POST_N = "gpioAA7"     # FM_BIOS_POST_CMPLT_N：低電位表示 POST 完成
GPIO_DIR_ADDR = 0x1E780004   # 方向暫存器；bit 25 是 PSOUT、bit 27 是 RESETCON，1 是輸出
PSOUT_DIR_BIT = 25
RESET_DIR_BIT = 27
TEMP_PATH = "/machine/peripheral/mbtemp"
TEMP_PROP = "temperature0"
INITIAL_TEMPERATURE = 30.5


class RealClock:
    """預設的真時鐘（monotonic）。"""

    def now(self) -> float:
        return time.monotonic()

    def sleep(self, s: float) -> None:
        time.sleep(s)


class _QmpFatal(Exception):
    """QMP 連線層的錯誤（斷線、逾時、壞資料）：模擬器要結束。"""


class _QmpReplyError(Exception):
    """QMP 回了 error：這個指令失敗，但連線還能用。"""


class _Qmp:
    """單一執行緒使用的 QMP 用戶端。逾時後不用 makefile，自己累積位元組再切行。"""

    def __init__(self, timeout: float) -> None:
        self.timeout = timeout
        self.sock: Optional[socket.socket] = None
        self.buf = b""
        self.events: list[dict] = []   # 夾在回應中間收到的事件，由呼叫端處理

    def connect(self, path: str) -> None:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock = s
        try:
            s.settimeout(self.timeout)
            s.connect(path)
            self._read_msg()   # 問候語
            self.command("qmp_capabilities")
        except _QmpReplyError as e:
            self.close()
            raise _QmpFatal(f"QMP 握手失敗：{e}") from e
        except (OSError, _QmpFatal):
            self.close()
            raise

    def close(self) -> None:
        s, self.sock = self.sock, None
        if s is None:
            return
        try:
            s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            s.close()
        except OSError:
            pass

    def _recv(self, remaining: float) -> None:
        s = self.sock
        if s is None:
            raise _QmpFatal("QMP 已關閉")
        try:
            s.settimeout(max(remaining, 0.001))
            data = s.recv(65536)
        except socket.timeout as e:
            raise _QmpFatal("QMP 逾時") from e
        except OSError as e:
            raise _QmpFatal(f"QMP 連線錯誤：{e}") from e
        if not data:
            raise _QmpFatal("QMP 連線中斷")
        self.buf += data

    def _read_msg(self) -> dict:
        deadline = time.monotonic() + self.timeout
        while b"\n" not in self.buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _QmpFatal("QMP 逾時")
            self._recv(remaining)
        line, self.buf = self.buf.split(b"\n", 1)
        try:
            msg = json.loads(line)
        except ValueError as e:
            raise _QmpFatal(f"QMP 回應無法解析：{line[:80]!r}") from e
        if not isinstance(msg, dict):
            raise _QmpFatal("QMP 回應不是物件")
        return msg

    def command(self, name: str, **args: Any) -> Any:
        s = self.sock
        if s is None:
            raise _QmpFatal("QMP 已關閉")
        payload = (json.dumps({"execute": name, "arguments": args}) + "\n").encode()
        try:
            s.settimeout(self.timeout)
            s.sendall(payload)
        except socket.timeout as e:
            raise _QmpFatal("QMP 逾時") from e
        except OSError as e:
            raise _QmpFatal(f"QMP 連線錯誤：{e}") from e
        deadline = time.monotonic() + self.timeout
        while True:
            # 整個指令（含夾在中間的事件）共用一個期限
            while b"\n" not in self.buf:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _QmpFatal("QMP 逾時")
                self._recv(remaining)
            msg = self._read_msg()
            if "event" in msg:
                self.events.append(msg)
                continue
            if "error" in msg:
                raise _QmpReplyError(str(msg["error"]))
            if "return" in msg:
                return msg["return"]
            raise _QmpFatal(f"QMP 回應格式不明：{msg}")

    def drain(self) -> None:
        """把已經到達的資料讀進來並解出事件，不等待。"""
        while True:
            s = self.sock
            if s is None:
                raise _QmpFatal("QMP 已關閉")
            try:
                ready, _, _ = select.select([s], [], [], 0)
            except (OSError, ValueError) as e:
                raise _QmpFatal(f"QMP 連線錯誤：{e}") from e
            if not ready:
                break
            self._recv(self.timeout)
        while b"\n" in self.buf:
            msg = self._read_msg()
            if "event" in msg:
                self.events.append(msg)
            # 沒人等的回應不該出現；忽略


class _Cmd:
    def __init__(self, kind: str, arg: Any = None) -> None:
        self.kind = kind
        self.arg = arg
        self.done = threading.Event()
        self.exc: Optional[BaseException] = None
        self.cancelled = False


class Board:
    """主機板模擬器（實作 bmclab.types.Board）。"""

    POLL = 0.02

    def __init__(self, qmp_path: str, clock: Optional[Clock] = None, *,
                 post_delay: float = 3.0, force_off_hold: float = 4.0,
                 qmp_timeout: float = 2.0, command_timeout: float = 2.0,
                 stop_timeout: float = 2.0) -> None:
        self._path = qmp_path
        self._clock: Clock = clock if clock is not None else RealClock()
        self._post_delay = post_delay
        self._force_hold = force_off_hold
        self._command_timeout = command_timeout
        self._stop_timeout = stop_timeout
        self._qmp = _Qmp(qmp_timeout)

        self._lock = threading.Lock()
        self._events: list[BoardEvent] = []
        self._on = False
        self._post_done = False
        self._pwrok = False
        self._psout = True
        self._reset_pin = True
        self._guard = False
        self._held = False
        self._error: Optional[str] = None
        self._press_start: Optional[float] = None
        self._forced = False
        self._reset_start: Optional[float] = None
        self._post_at: Optional[float] = None

        self._cmds: "queue.Queue[_Cmd]" = queue.Queue()
        self._cmd_lock = threading.Lock()
        self._cmds_closed = False
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------ 介面

    def snapshot(self) -> BoardState:
        with self._lock:
            return BoardState(
                power=State.On if self._on else State.Off,
                post_done=self._post_done, pwrok=self._pwrok,
                psout=self._psout, reset=self._reset_pin,
                guard=self._guard, alive=self._is_alive(), error=self._error)

    def events_since(self, t: float) -> list[BoardEvent]:
        with self._lock:
            return [e for e in self._events if e.t >= t]

    def drop_pwrok(self) -> None:
        self._submit("drop_pwrok")

    def hold_post(self) -> None:
        with self._lock:
            self._held = True

    def release_post(self) -> None:
        with self._lock:
            self._held = False
            if self._on and not self._post_done and self._post_at is None:
                self._post_at = self._clock.now() + self._post_delay

    def set_temperature(self, celsius: float) -> None:
        self._submit("temp", celsius)

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("Board 已經啟動過")
        try:
            self._qmp.connect(self._path)
            self._set_temperature(INITIAL_TEMPERATURE)
            self._enter_guard()   # 剛啟動和重置走同一段
        except (_QmpFatal, _QmpReplyError, OSError) as e:
            self._qmp.close()
            self._fail(str(e))
            self._close_cmds()
            raise BoardLost(f"主機板模擬器無法啟動：{e}") from e
        t = threading.Thread(target=self._run, name="board-sim", daemon=True)
        self._thread = t
        t.start()

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(self._stop_timeout)
            if t.is_alive():
                self._qmp.close()   # 卡在 QMP 上：關 socket 讓它醒來
                t.join(0.5)
        self._qmp.close()
        self._close_cmds()

    # ------------------------------------------------------------ 內部：狀態

    def _is_alive(self) -> bool:
        t = self._thread
        return (t is not None and t.is_alive() and not self._stop.is_set()
                and self._error is None)

    def _fail(self, msg: str) -> None:
        with self._lock:
            if self._error is None:
                self._error = msg

    def _event(self, kind: EventKind, detail: str = "") -> None:
        self._events.append(BoardEvent(self._clock.now(), kind, detail))

    def _submit(self, kind: str, arg: Any = None) -> None:
        cmd = _Cmd(kind, arg)
        with self._cmd_lock:
            if self._cmds_closed or not self._is_alive():
                raise BoardLost(f"主機板模擬器已停止：{self._error or '未執行'}")
            self._cmds.put(cmd)
        if not cmd.done.wait(self._command_timeout):
            cmd.cancelled = True
            raise BoardLost(f"主機板模擬器 {self._command_timeout} 秒內沒有處理 {kind}")
        if cmd.exc is not None:
            raise cmd.exc

    def _close_cmds(self) -> None:
        with self._cmd_lock:
            self._cmds_closed = True
            while True:
                try:
                    cmd = self._cmds.get_nowait()
                except queue.Empty:
                    break
                cmd.exc = BoardLost(f"主機板模擬器已停止：{self._error or '已停止'}")
                cmd.done.set()

    # ------------------------------------------------------------ 內部：QMP 寫入

    def _put(self, prop: str, value: bool) -> None:
        self._qmp.command("qom-set", path=GPIO_PATH, property=prop, value=value)

    def _get(self, prop: str) -> bool:
        return bool(self._qmp.command("qom-get", path=GPIO_PATH, property=prop))

    def _set_temperature(self, celsius: float) -> None:
        self._qmp.command("qom-set", path=TEMP_PATH, property=TEMP_PROP,
                          value=int(round(celsius * 1000)))

    def _read_dir(self) -> int:
        out = self._qmp.command("human-monitor-command",
                                **{"command-line": f"xp /1wx 0x{GPIO_DIR_ADDR:x}"})
        m = re.search(r":\s*0x([0-9a-fA-F]+)", str(out))
        if not m:
            raise _QmpFatal(f"方向暫存器讀值無法解析：{out!r}")
        return int(m.group(1), 16)

    def _write_board_pins(self) -> None:
        with self._lock:
            pwrok, post_done = self._on, self._post_done
        self._put(PWROK, pwrok)
        self._put(POST_N, not post_done)   # 低電位表示 POST 完成

    # ------------------------------------------------------------ 內部：執行緒

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                self._serve_commands()
                self._tick()
                self._clock.sleep(self.POLL)
        except Exception as e:  # 任何例外都讓模擬器結束，記下原因
            if not self._stop.is_set():
                self._fail(str(e) or repr(e))
        finally:
            self._qmp.close()
            self._close_cmds()

    def _serve_commands(self) -> None:
        while True:
            try:
                cmd = self._cmds.get_nowait()
            except queue.Empty:
                return
            if cmd.cancelled:
                continue
            try:
                if cmd.kind == "drop_pwrok":
                    self._power_off("fault", force_write=True)
                elif cmd.kind == "temp":
                    self._set_temperature(cmd.arg)
            except _QmpReplyError as e:
                cmd.exc = BoardLost(f"QMP 指令失敗：{e}")
            except BaseException as e:
                cmd.exc = BoardLost(f"主機板模擬器故障：{e}")
                cmd.done.set()
                raise
            cmd.done.set()

    def _handle_events(self) -> bool:
        """處理收到的 QMP 事件。有 RESET 事件回傳 True（這一圈不判斷腳位）。"""
        reset = False
        events, self._qmp.events = self._qmp.events, []
        for ev in events:
            if ev.get("event") == "RESET":
                reset = True
                self._read_pwrok()   # 寫回之前先讀，重置把腳位清成 0 才看得到
                with self._lock:
                    self._event(EventKind.QEMU_RESET, f"當下 PWROK 腳位={int(self._pwrok)}")
                self._enter_guard()
        return reset

    def _enter_guard(self) -> None:
        """重置處理：進保護期、清按鍵計時，寫回上拉和主機板狀態。"""
        with self._lock:
            self._guard = True
            self._press_start = None
            self._reset_start = None
            self._forced = False
        self._put(PSOUT, True)
        self._put(RESETCON, True)
        self._write_board_pins()
        with self._lock:
            self._psout = True
            self._reset_pin = True

    def _read_pwrok(self) -> None:
        """讀 BMC 端的 PWROK 腳位。只給 snapshot().pwrok 和事件細節用，不影響實際電源。"""
        value = self._get(PWROK)
        with self._lock:
            self._pwrok = value

    def _tick(self) -> None:
        self._qmp.drain()
        if self._handle_events():
            return
        if self._guard:
            val = self._read_dir()
            if self._handle_events():
                return
            if (val >> PSOUT_DIR_BIT) & 1 and (val >> RESET_DIR_BIT) & 1:
                with self._lock:
                    self._guard = False
                    self._event(EventKind.GUARD_END)
        else:
            psout = self._get(PSOUT)
            reset = self._get(RESETCON)
            if self._handle_events():
                return   # 重置後的低電位不是按鍵：丟掉這一圈的讀值
            self._judge(psout, reset)
        self._check_post()
        self._read_pwrok()

    def _judge(self, psout: bool, reset: bool) -> None:
        now = self._clock.now()
        action: Optional[str] = None
        reset_pulse = False
        with self._lock:
            self._psout, self._reset_pin = psout, reset
            pressed = not psout
            if pressed and self._press_start is None:
                self._press_start = now
            elif not pressed:
                if self._press_start is not None and not self._forced:
                    action = "off" if self._on else "on"
                self._press_start = None
                self._forced = False   # 強制關機後放開不算一次按鍵，下一次按的就要算
            if pressed and self._on and self._press_start is not None \
                    and now - self._press_start > self._force_hold:
                self._forced = True
                self._press_start = None
                action = "forced"
            rst = not reset
            if rst and self._reset_start is None:
                self._reset_start = now
            elif not rst and self._reset_start is not None:
                self._reset_start = None
                reset_pulse = self._on
        if action == "on":
            self._power_on()
        elif action == "off":
            self._power_off("soft")
        elif action == "forced":
            self._power_off("forced")
        if reset_pulse:
            with self._lock:
                self._post_done = False
                self._post_at = now + self._post_delay
                self._event(EventKind.RESET_PULSE)
            self._put(POST_N, True)

    def _power_on(self) -> None:
        with self._lock:
            self._on = True
            self._pwrok = True   # 先填要寫的值，同一圈結束前會換成真的讀到的
            self._post_done = False
            self._post_at = self._clock.now() + self._post_delay
            self._event(EventKind.POWER_ON)
        self._write_board_pins()

    def _power_off(self, detail: str, force_write: bool = False) -> None:
        with self._lock:
            was_on = self._on
            self._on = False
            self._pwrok = False
            self._post_done = False
            self._post_at = None
            if was_on:
                self._event(EventKind.POWER_OFF, detail)
        if was_on or force_write:
            self._write_board_pins()

    def _check_post(self) -> None:
        with self._lock:
            due = self._post_at is not None and self._clock.now() >= self._post_at
            if not due:
                return
            self._post_at = None
            if not self._on or self._held:
                return   # 被 hold 時不完成；release_post 會重新排程
            self._post_done = True
            self._event(EventKind.POST_COMPLETE)
        self._put(POST_N, False)
