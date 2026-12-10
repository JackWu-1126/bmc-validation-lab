"""bmclab.board 的單元測試：用假 QMP 伺服器（unix socket，放在 /tmp）和可手動撥動的時鐘。

不開 QEMU、不連網。時間相關的等待（POST 3 秒、按住 4 秒）靠 ManualClock，不真的等。
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock

from bmclab.board import (Board, GPIO_DIR_ADDR, POST_N, PSOUT, PWROK, RESETCON,
                          RealClock)
from bmclab.types import Board as BoardProtocol
from bmclab.types import BoardLost, EventKind, State

DIR_BOTH = (1 << 25) | (1 << 27)


class ManualClock:
    """時間由測試撥動；sleep 只讓出一小段真實時間。"""

    def __init__(self) -> None:
        self.t = 1000.0

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        time.sleep(0.001)

    def advance(self, s: float) -> None:
        self.t += s


def wait_until(pred, timeout: float = 2.0, what: str = "條件") -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return
        time.sleep(0.002)
    raise AssertionError(f"等不到：{what}")


class FakeQmpServer:
    """只接受一個連線的假 QMP 伺服器。腳位、方向暫存器、溫度都在記憶體裡。"""

    def __init__(self, path: str) -> None:
        self.path = path
        self.lock = threading.RLock()
        self.pins = {PSOUT: False, RESETCON: False, PWROK: False, POST_N: True}
        self.direction = 0
        self.stuck_low: set[str] = {PSOUT, RESETCON}   # 還是輸入時，寫入沒有作用
        self.sets: list[tuple] = []
        self.false_reads = {PSOUT: 0, RESETCON: 0}
        self.dir_reads = 0
        self.gets = 0
        self.mute = False            # 收到指令不回
        self.fragment = False        # 回應拆成小段送
        self.pending_events: list[str] = []   # 在下一個回應之前先送出的事件
        self.conn: socket.socket | None = None
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(path)
        self.srv.listen(1)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    # --- 測試用的操作
    def press(self, pin: str, reads: int = 2) -> None:
        """按下（拉低），等到模擬器完整處理過這個值。"""
        with self.lock:
            self.pins[pin] = False
            base = self.false_reads[pin]
        wait_until(lambda: self.false_reads[pin] >= base + reads, what=f"{pin} 被讀到低電位")

    def release(self, pin: str) -> None:
        with self.lock:
            self.pins[pin] = True

    def bmc_takes_control(self, bits: int = DIR_BOTH) -> None:
        with self.lock:
            self.direction = bits
            if bits == DIR_BOTH:
                self.stuck_low.clear()
                self.pins[PSOUT] = True
                self.pins[RESETCON] = True

    def qemu_reset(self) -> None:
        """整台機器重置：腳位變 0、方向變輸入，然後送 RESET 事件。"""
        with self.lock:
            self.pins[PSOUT] = False
            self.pins[RESETCON] = False
            self.pins[PWROK] = False
            self.direction = 0
            self.stuck_low = {PSOUT, RESETCON}
            self._send({"event": "RESET", "data": {"guest": True}})

    def reads_total(self) -> int:
        return self.gets + self.dir_reads

    def close(self) -> None:
        for s in (self.conn, self.srv):
            if s is not None:
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                s.close()

    # --- 伺服器內部
    def _send(self, obj: dict) -> None:
        data = (json.dumps(obj) + "\n").encode()
        if self.fragment:
            for i in range(0, len(data), 5):
                self.conn.sendall(data[i:i + 5])
                time.sleep(0.001)
        else:
            self.conn.sendall(data)

    def _serve(self) -> None:
        try:
            self.conn, _ = self.srv.accept()
            self._send({"QMP": {"version": {}, "capabilities": []}})
            f = self.conn.makefile("rb")
            for line in f:
                req = json.loads(line)
                with self.lock:
                    if self.mute:
                        continue
                    self._handle(req)
        except OSError:
            pass

    def _handle(self, req: dict) -> None:
        name, args = req["execute"], req.get("arguments", {})
        for ev in self.pending_events:
            self._send({"event": ev})
        self.pending_events.clear()
        if name == "qmp_capabilities":
            ret = {}
        elif name == "qom-get":
            pin = args["property"]
            ret = self.pins[pin]
            self.gets += pin in self.false_reads   # PWROK 不算，一圈的讀取次數才不變
            if pin in self.false_reads and not ret:
                self.false_reads[pin] += 1
        elif name == "qom-set":
            self.sets.append((args["path"], args["property"], args["value"]))
            pin = args["property"]
            if pin in self.pins and pin not in self.stuck_low:
                self.pins[pin] = args["value"]
            elif pin in self.pins and pin in self.stuck_low and pin == PSOUT:
                pass
            ret = {}
        elif name == "human-monitor-command":
            assert f"0x{GPIO_DIR_ADDR:x}" in args["command-line"]
            self.dir_reads += 1
            ret = f"{GPIO_DIR_ADDR:016x}: 0x{self.direction:08x}\r\n"
        else:
            self._send({"error": {"class": "CommandNotFound", "desc": name}})
            return
        self._send({"return": ret})


class BoardTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="bmclab-test-")   # WSL 的 /tmp；/mnt/c 不能建 unix socket
        self.path = os.path.join(self.dir, "qmp.sock")
        self.server = FakeQmpServer(self.path)
        self.clock = ManualClock()
        self.boards: list[Board] = []

    def tearDown(self) -> None:
        for b in self.boards:
            b.stop()
        self.server.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def make(self, **kw) -> Board:
        kw.setdefault("qmp_timeout", 1.0)
        b = Board(self.path, self.clock, **kw)
        self.boards.append(b)
        return b

    def started(self, **kw) -> Board:
        """啟動並讓 BMC 接手腳位（保護期結束），回到可以按鍵的狀態。"""
        b = self.make(**kw)
        b.start()
        self.server.bmc_takes_control()
        wait_until(lambda: not b.snapshot().guard, what="保護期結束")
        return b

    def kinds(self, b: Board) -> list[EventKind]:
        return [e.kind for e in b.events_since(0)]

    def power_on(self, b: Board) -> None:
        self.server.press(PSOUT)
        self.server.release(PSOUT)
        wait_until(lambda: b.snapshot().power is State.On, what="開機")
        self.settle()   # power 先變 On 才寫腳位，等這一圈做完

    def settle(self, n: int = 4) -> None:
        """讓模擬器多跑幾圈。"""
        base = self.server.reads_total()
        wait_until(lambda: self.server.reads_total() >= base + n, what="模擬器多跑幾圈")


class InterfaceTests(BoardTestCase):
    def test_符合_Board_介面(self) -> None:
        self.assertIsInstance(self.make(), BoardProtocol)

    def test_預設用真時鐘(self) -> None:
        b = Board(self.path)
        self.assertIsInstance(b._clock, RealClock)

    def test_啟動前_alive_False(self) -> None:
        self.assertFalse(self.make().snapshot().alive)

    def test_啟動寫入初始溫度和腳位(self) -> None:
        b = self.make()
        b.start()
        self.assertTrue(b.snapshot().alive)
        self.assertIn(("/machine/peripheral/mbtemp", "temperature0", 30500), self.server.sets)
        self.assertIn((("/machine/soc/gpio"), PWROK, False), self.server.sets)
        self.assertIn(("/machine/soc/gpio", POST_N, True), self.server.sets)

    def test_連不上_start_丟_BoardLost(self) -> None:
        b = Board(os.path.join(self.dir, "none.sock"), self.clock, qmp_timeout=0.2)
        with self.assertRaises(BoardLost):
            b.start()
        self.assertFalse(b.snapshot().alive)


class GuardTests(BoardTestCase):
    def test_重置後腳位為0不觸發按鍵(self) -> None:
        b = self.make()
        b.start()
        self.assertTrue(b.snapshot().guard)
        self.settle(10)
        s = b.snapshot()
        self.assertEqual(s.power, State.Off)
        self.assertTrue(s.guard)
        self.assertEqual(self.kinds(b), [])
        # 運轉後再來一次整機重置，腳位同樣讀到 0
        self.server.bmc_takes_control()
        wait_until(lambda: not b.snapshot().guard)
        self.power_on(b)
        self.server.qemu_reset()
        wait_until(lambda: EventKind.QEMU_RESET in self.kinds(b))
        self.settle(10)
        self.assertEqual(b.snapshot().power, State.On)   # 沒有被當成「按住電源鍵」關機
        self.assertNotIn(EventKind.POWER_OFF, self.kinds(b))

    def test_方向變輸出才結束保護期(self) -> None:
        b = self.make()
        b.start()
        self.settle(6)
        self.assertTrue(b.snapshot().guard)
        self.server.bmc_takes_control(1 << 25)   # 只有 PSOUT
        self.settle(6)
        self.assertTrue(b.snapshot().guard)
        self.assertNotIn(EventKind.GUARD_END, self.kinds(b))
        self.server.bmc_takes_control()
        wait_until(lambda: not b.snapshot().guard, what="保護期結束")
        self.assertIn(EventKind.GUARD_END, self.kinds(b))

    def test_保護期沒有秒數上限(self) -> None:
        b = self.make()
        b.start()
        self.clock.advance(1000)
        self.settle(6)
        self.assertTrue(b.snapshot().guard)

    def test_重置事件重新寫回電源和_POST_狀態(self) -> None:
        b = self.started()
        self.power_on(b)
        self.clock.advance(3.1)
        wait_until(lambda: b.snapshot().post_done)
        self.server.sets.clear()
        self.server.qemu_reset()
        wait_until(lambda: (("/machine/soc/gpio", PWROK, True) in self.server.sets
                            and ("/machine/soc/gpio", POST_N, False) in self.server.sets),
                   what="寫回 PWROK 和 POST")
        self.assertIn(("/machine/soc/gpio", PSOUT, True), self.server.sets)
        self.assertIn(("/machine/soc/gpio", RESETCON, True), self.server.sets)
        self.assertTrue(b.snapshot().guard)

    def test_重置事件夾在回應前_這一圈的低電位不算按鍵(self) -> None:
        b = self.started()
        self.power_on(b)
        with self.server.lock:   # 事件排在下一個回應之前，同時腳位已經是 0
            self.server.pins[PSOUT] = False
            self.server.pins[RESETCON] = False
            self.server.direction = 0
            self.server.stuck_low = {PSOUT, RESETCON}
            self.server.pending_events.append("RESET")
        wait_until(lambda: EventKind.QEMU_RESET in self.kinds(b))
        self.clock.advance(10)   # 就算被當成按住，也要超過 4 秒才會出事
        self.settle(10)
        self.server.bmc_takes_control()   # BMC 接手後腳位回到高電位：被誤記的「按下」會在這時變成一次按鍵
        wait_until(lambda: not b.snapshot().guard, what="保護期結束")
        self.settle(10)
        self.assertEqual(b.snapshot().power, State.On)
        self.assertNotIn(EventKind.POWER_OFF, self.kinds(b))

    def test_重置清掉進行中的按鍵計時(self) -> None:
        b = self.started()
        self.power_on(b)
        self.server.press(PSOUT)   # 按著時整機重置
        self.server.qemu_reset()
        wait_until(lambda: EventKind.QEMU_RESET in self.kinds(b))
        self.settle(6)
        self.server.bmc_takes_control()
        wait_until(lambda: not b.snapshot().guard, what="保護期結束")
        self.settle(10)
        self.assertEqual(b.snapshot().power, State.On)   # 重置前的按下不能在放開時變成關機
        self.assertNotIn(EventKind.POWER_OFF, self.kinds(b))


class PwrokPinTests(BoardTestCase):
    """snapshot().pwrok 是真的讀腳位，和實際電源分開。"""

    def set_pin(self, value: bool) -> None:
        with self.server.lock:
            self.server.pins[PWROK] = value

    def test_腳位和實際電源不同時照腳位回報(self) -> None:
        b = self.started()
        self.power_on(b)
        events = self.kinds(b)
        self.set_pin(False)
        wait_until(lambda: not b.snapshot().pwrok, what="pwrok 跟著腳位變 0")
        self.settle(10)
        self.assertFalse(b.snapshot().pwrok)
        self.assertEqual(b.snapshot().power, State.On)   # 實際電源不看腳位
        self.set_pin(True)
        wait_until(lambda: b.snapshot().pwrok, what="pwrok 跟著腳位變 1")
        self.assertEqual(self.kinds(b), events)

    def test_保護期內也讀腳位(self) -> None:
        b = self.make()
        b.start()
        self.assertTrue(b.snapshot().guard)
        self.set_pin(True)
        wait_until(lambda: b.snapshot().pwrok, what="pwrok 跟著腳位變 1")
        self.assertEqual((b.snapshot().guard, b.snapshot().power), (True, State.Off))

    def test_重置當下的腳位記在事件裡_之後寫回(self) -> None:
        b = self.started()
        self.power_on(b)
        self.server.qemu_reset()
        wait_until(lambda: EventKind.QEMU_RESET in self.kinds(b))
        [e] = [e for e in b.events_since(0) if e.kind is EventKind.QEMU_RESET]
        self.assertEqual(e.detail, "當下 PWROK 腳位=0")
        wait_until(lambda: b.snapshot().pwrok, what="寫回後 pwrok 變 1")
        self.assertEqual(b.snapshot().power, State.On)


class PowerTests(BoardTestCase):
    def test_短按開機_POST_三秒後完成(self) -> None:
        b = self.started()
        self.power_on(b)
        s = b.snapshot()
        self.assertTrue(s.pwrok)
        self.assertFalse(s.post_done)
        self.assertTrue(self.server.pins[PWROK])
        self.assertTrue(self.server.pins[POST_N])
        self.clock.advance(2.9)
        self.settle()
        self.assertFalse(b.snapshot().post_done)
        self.clock.advance(0.2)
        wait_until(lambda: b.snapshot().post_done, what="POST 完成")
        self.settle()
        self.assertFalse(self.server.pins[POST_N])
        self.assertEqual(self.kinds(b), [EventKind.GUARD_END, EventKind.POWER_ON, EventKind.POST_COMPLETE])

    def test_開著時短按是軟關機(self) -> None:
        b = self.started()
        self.power_on(b)
        self.server.press(PSOUT)
        self.server.release(PSOUT)
        wait_until(lambda: b.snapshot().power is State.Off, what="關機")
        self.settle()
        e = [e for e in b.events_since(0) if e.kind is EventKind.POWER_OFF]
        self.assertEqual([x.detail for x in e], ["soft"])
        self.assertFalse(self.server.pins[PWROK])
        self.assertTrue(self.server.pins[POST_N])

    def test_按住超過4秒強制關機_放開不算按鍵(self) -> None:
        b = self.started()
        self.power_on(b)
        self.server.press(PSOUT)
        self.clock.advance(3.9)
        self.settle()
        self.assertEqual(b.snapshot().power, State.On)
        self.clock.advance(0.2)
        wait_until(lambda: b.snapshot().power is State.Off, what="強制關機")
        e = [e for e in b.events_since(0) if e.kind is EventKind.POWER_OFF]
        self.assertEqual([x.detail for x in e], ["forced"])
        self.server.release(PSOUT)
        self.settle(8)
        self.assertEqual(b.snapshot().power, State.Off)   # 放開沒有再開機
        self.assertEqual(self.kinds(b).count(EventKind.POWER_ON), 1)

    def test_強制關機後立刻放開_下一次按鍵照算(self) -> None:
        """BMC 看到 PWROK 掉了就放開，可能快到下一圈就已經放開（實跑發現的）。"""
        b = self.make()
        with mock.patch.object(b, "_put"):
            for pressed, seconds in ((True, 0.2), (False, 1), (True, 4.1), (True, 0.02), (False, 1)):
                b._judge(not pressed, True)
                self.clock.advance(seconds)
            self.assertEqual(b.snapshot().power, State.Off)
            b._judge(False, True)
            b._judge(True, True)
        self.assertEqual(self.kinds(b), [EventKind.POWER_ON, EventKind.POWER_OFF, EventKind.POWER_ON])

    def test_關著時按住很久放開才開機(self) -> None:
        b = self.started()
        self.server.press(PSOUT)
        self.clock.advance(10)
        self.settle()
        self.assertEqual(b.snapshot().power, State.Off)
        self.server.release(PSOUT)
        wait_until(lambda: b.snapshot().power is State.On)

    def test_保護期後的_Reset_脈衝有效(self) -> None:
        b = self.started()
        self.power_on(b)
        self.clock.advance(3.1)
        wait_until(lambda: b.snapshot().post_done)
        self.server.press(RESETCON)
        self.assertTrue(b.snapshot().post_done)   # 脈衝還沒放開
        self.server.release(RESETCON)
        wait_until(lambda: EventKind.RESET_PULSE in self.kinds(b), what="Reset 脈衝")
        self.settle()
        s = b.snapshot()
        self.assertFalse(s.post_done)
        self.assertEqual(s.power, State.On)
        self.assertTrue(self.server.pins[POST_N])
        self.clock.advance(3.1)
        wait_until(lambda: b.snapshot().post_done, what="POST 重新完成")
        self.assertEqual(self.kinds(b).count(EventKind.POST_COMPLETE), 2)

    def test_關機時_Reset_脈衝無效(self) -> None:
        b = self.started()
        self.server.press(RESETCON)
        self.server.release(RESETCON)
        self.settle(8)
        self.assertNotIn(EventKind.RESET_PULSE, self.kinds(b))

    def test_hold_post_不完成_release_後完成(self) -> None:
        b = self.started()
        b.hold_post()
        self.power_on(b)
        self.clock.advance(10)
        self.settle(8)
        self.assertFalse(b.snapshot().post_done)
        self.assertNotIn(EventKind.POST_COMPLETE, self.kinds(b))
        b.release_post()
        self.clock.advance(3.1)
        wait_until(lambda: b.snapshot().post_done, what="放行後 POST 完成")

    def test_drop_pwrok_產生_fault_關機(self) -> None:
        b = self.started()
        self.power_on(b)
        self.clock.advance(3.1)
        wait_until(lambda: b.snapshot().post_done)
        b.drop_pwrok()
        s = b.snapshot()
        self.assertEqual(s.power, State.Off)
        self.assertFalse(s.pwrok)
        self.assertFalse(self.server.pins[PWROK])
        self.assertTrue(self.server.pins[POST_N])
        e = [e for e in b.events_since(0) if e.kind is EventKind.POWER_OFF]
        self.assertEqual([x.detail for x in e], ["fault"])

    def test_events_since_含邊界(self) -> None:
        b = self.started()
        self.power_on(b)
        t = [e for e in b.events_since(0) if e.kind is EventKind.POWER_ON][0].t
        self.assertTrue(any(e.kind is EventKind.POWER_ON for e in b.events_since(t)))
        self.assertFalse(any(e.kind is EventKind.POWER_ON for e in b.events_since(t + 0.001)))


class TemperatureTests(BoardTestCase):
    def test_溫度用毫度寫入(self) -> None:
        b = self.started()
        b.set_temperature(54.5)
        b.set_temperature(60.5)
        temps = [s[2] for s in self.server.sets if s[1] == "temperature0"]
        self.assertEqual(temps, [30500, 54500, 60500])
        self.assertTrue(all(s[0] == "/machine/peripheral/mbtemp"
                            for s in self.server.sets if s[1] == "temperature0"))


class QmpFramingTests(BoardTestCase):
    def test_分段回應和夾在中間的事件(self) -> None:
        self.server.fragment = True
        b = self.make()
        b.start()
        self.server.bmc_takes_control()
        wait_until(lambda: not b.snapshot().guard, what="保護期結束")
        self.power_on(b)
        self.server.pending_events.append("RESET")   # 事件排在下一個回應之前
        self.server.pins[PSOUT] = False
        wait_until(lambda: EventKind.QEMU_RESET in self.kinds(b))
        self.assertTrue(b.snapshot().alive)
        b.set_temperature(41.5)   # 指令回應也是分段的
        self.assertEqual([s[2] for s in self.server.sets if s[1] == "temperature0"][-1], 41500)

    def test_QMP_回_error_只讓指令失敗(self) -> None:
        b = self.started()
        orig = self.server._handle

        def bad(req):
            if req["execute"] == "qom-set" and req["arguments"]["property"] == "temperature0":
                self.server._send({"error": {"class": "GenericError", "desc": "no device"}})
            else:
                orig(req)
        self.server._handle = bad
        with self.assertRaises(BoardLost):
            b.set_temperature(50.5)
        self.assertTrue(b.snapshot().alive)


class FailureTests(BoardTestCase):
    def test_斷線_alive_False_並記下原因(self) -> None:
        b = self.started()
        self.server.conn.shutdown(socket.SHUT_RDWR)
        wait_until(lambda: not b.snapshot().alive, what="alive=False")
        self.assertRegex(b.snapshot().error or "", "中斷|Broken pipe|reset by peer")   # 斷在讀或寫，訊息不同
        with self.assertRaises(BoardLost):
            b.drop_pwrok()
        with self.assertRaises(BoardLost):
            b.set_temperature(40.5)

    def test_QMP_不回應_逾時_alive_False_且不卡住(self) -> None:
        b = self.started(qmp_timeout=0.2, command_timeout=0.5)
        t0 = time.monotonic()
        self.server.mute = True
        wait_until(lambda: not b.snapshot().alive, timeout=1.5, what="alive=False")
        self.assertIn("逾時", b.snapshot().error or "")
        with self.assertRaises(BoardLost):
            b.set_temperature(40.5)
        b.stop()
        self.assertLess(time.monotonic() - t0, 1.5)

    def test_指令等不到處理_2秒上限(self) -> None:
        b = self.started(qmp_timeout=5.0, command_timeout=0.2, stop_timeout=0.1)
        self.server.mute = True
        wait_until(lambda: self.server.reads_total() > 0)
        t0 = time.monotonic()
        with self.assertRaises(BoardLost):
            b.set_temperature(40.5)
        self.assertLess(time.monotonic() - t0, 1.0)

    def test_stop_卡住的執行緒會關_socket_且可重複呼叫(self) -> None:
        b = self.started(qmp_timeout=10.0, stop_timeout=0.2)
        self.server.mute = True
        time.sleep(0.05)   # 讓執行緒卡進 recv
        t0 = time.monotonic()
        b.stop()
        b.stop()
        self.assertLess(time.monotonic() - t0, 0.5)   # stop_timeout 0.2；關 socket 後立刻醒來
        self.assertFalse(b._thread.is_alive())
        self.assertIsNone(b._qmp.sock)
        self.assertFalse(b.snapshot().alive)

    def test_stop_正常結束_沒有錯誤(self) -> None:
        b = self.started()
        b.stop()
        s = b.snapshot()
        self.assertFalse(s.alive)
        self.assertIsNone(s.error)
        with self.assertRaises(BoardLost):
            b.drop_pwrok()

    def test_stop_沒啟動過也能呼叫(self) -> None:
        b = self.make()
        b.stop()
        b.stop()


if __name__ == "__main__":
    unittest.main()
