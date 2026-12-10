import os
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path

from bmclab.config import Config
from bmclab.qemu import (Qemu, QemuError, RunDir, build_argv, defer_signals,
                         qemu_version)

IGNORE_TERM = ("import signal,sys,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);"
               "print('ready',flush=True);time.sleep(60)")
SLEEP = "import time;print('ready',flush=True);time.sleep(60)"


def make_cfg(data_dir):
    return Config(data_dir=data_dir, image_name="img.mtd", image_sha256="0" * 64, image_url="",
                  https_port=12443, ipmi_port=12623, known_findings={}, user="u", password="p")


def wait_for(path, text, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if text in Path(path).read_text():
                return
        except OSError:
            pass
        time.sleep(0.01)
    raise AssertionError(f"{path} 沒出現 {text!r}")


class TmpCase(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.base = Path(t.name)
        self.orig = self.base / "img.mtd"
        self.orig.write_bytes(b"ORIGINAL")

    def fake(self, code, **kw):
        log = self.base / "out.log"
        q = Qemu([sys.executable, "-c", code], log_path=log, **kw)
        self.addCleanup(q.stop)
        return q


class RunDirTest(TmpCase):
    def test_建立複製和刪除(self):
        r = RunDir(self.base, pid=4242)
        r.create(self.orig, b"FRU")
        self.assertEqual(r.path, self.base / "run-4242")
        self.assertEqual(r.image_copy.read_bytes(), b"ORIGINAL")
        self.assertEqual(r.fru_path.read_bytes(), b"FRU")
        self.assertNotEqual(os.stat(r.image_copy).st_ino, os.stat(self.orig).st_ino)  # 不是硬連結
        self.assertFalse(r.image_copy.is_symlink())
        r.image_copy.write_bytes(b"CHANGED")  # 改副本不影響原檔
        self.assertEqual(self.orig.read_bytes(), b"ORIGINAL")
        r.remove()
        self.assertFalse(r.path.exists())
        self.assertEqual(self.orig.read_bytes(), b"ORIGINAL")
        r.remove()  # 重複呼叫安全

    def test_沒建立過就不刪(self):
        r = RunDir(self.base, pid=1)
        r.path.mkdir()
        (r.path / "keep").write_text("x")
        r.remove()
        self.assertTrue((r.path / "keep").exists())

    def test_目錄已存在時不動它(self):
        r = RunDir(self.base, pid=2)
        r.path.mkdir()
        (r.path / "keep").write_text("x")
        with self.assertRaises(QemuError):
            r.create(self.orig, b"")
        r.remove()
        self.assertTrue((r.path / "keep").exists())

    def test_預設用目前pid(self):
        self.assertEqual(RunDir(self.base).path.name, f"run-{os.getpid()}")

    def test_目錄被換成符號連結時拒絕刪除(self):
        r = RunDir(self.base, pid=3)
        r.create(self.orig, b"")
        other = self.base / "elsewhere"
        other.mkdir()
        (other / "precious").write_text("x")
        import shutil
        shutil.rmtree(r.path)
        r.path.symlink_to(other, target_is_directory=True)
        with self.assertRaises(QemuError):
            r.remove()
        self.assertTrue((other / "precious").exists())

    def test_目錄名被改掉時拒絕刪除(self):
        r = RunDir(self.base, pid=5)
        r.create(self.orig, b"")
        r.path = self.base  # 模擬 bug：路徑指到父目錄
        with self.assertRaises(QemuError):
            r.remove()
        self.assertTrue(self.orig.exists())

    def test_原始映像檔在執行目錄內時拒絕(self):
        r = RunDir(self.base, pid=6)
        inner = r.path / "img.mtd"
        # 先讓目錄不存在，create 會自己建；原檔路徑落在即將建立的目錄內
        with self.assertRaises((QemuError, FileNotFoundError)):
            r.create(inner, b"")
        r.remove()


class ArgvTest(TmpCase):
    def test_參數照設計(self):
        r = RunDir(self.base, pid=7)
        a = build_argv(make_cfg(self.base), r)
        self.assertEqual(a[0], "qemu-system-arm")
        j = " ".join(a)
        for want in ("-m 512", "-M ast2500-evb", "-display none",
                     f"file={r.image_copy},format=raw,if=mtd",
                     f"file={r.fru_path},format=raw,if=none,id=fru",
                     "at24c-eeprom,bus=aspeed.i2c.bus.3,address=0x57,rom-size=16384,drive=fru",
                     "tmp421,id=mbtemp,bus=aspeed.i2c.bus.1,address=0x4c",
                     f"-serial file:{r.console_log}",
                     f"-qmp unix:{r.qmp_sock},server=on,wait=off"):
            self.assertIn(want, j)

    def test_埠轉發只綁127_0_0_1(self):
        a = build_argv(make_cfg(self.base), RunDir(self.base, pid=8))
        nic = a[a.index("-nic") + 1]
        self.assertIn("hostfwd=tcp:127.0.0.1:12443-:443", nic)
        self.assertIn("hostfwd=udp:127.0.0.1:12623-:623", nic)
        self.assertEqual(nic.count("hostfwd="), 2)  # 不轉發 SSH
        self.assertNotIn("0.0.0.0", " ".join(a))
        self.assertNotIn("hostfwd=tcp::", nic)
        self.assertNotIn("hostfwd=udp::", nic)

    def test_版本查詢(self):
        script = self.base / "fakeqemu"
        script.write_text("#!/bin/sh\necho 'QEMU emulator version 8.2.2 (Debian)'\n")
        script.chmod(0o755)
        self.assertEqual(qemu_version(str(script)), "8.2.2")
        self.assertEqual(qemu_version(str(self.base / "nope")), "")
        bad = self.base / "bad"
        bad.write_text("#!/bin/sh\necho hello\n")
        bad.chmod(0o755)
        self.assertEqual(qemu_version(str(bad)), "")


class QemuProcTest(TmpCase):
    def test_啟動和停止(self):
        q = self.fake(SLEEP)
        q.start()
        self.assertTrue(q.is_running())
        wait_for(q.log_path, "ready")
        self.assertTrue(q.stop())
        self.assertFalse(q.is_running())
        self.assertIsNotNone(q.poll())
        self.assertEqual(q.poll(), -signal.SIGTERM)

    def test_start_new_session(self):
        q = self.fake(SLEEP)
        q.start()
        self.assertEqual(os.getsid(q.pid), q.pid)
        self.assertNotEqual(os.getsid(q.pid), os.getsid(0))

    def test_重複停止安全(self):
        q = self.fake(SLEEP)
        self.assertTrue(q.stop())  # 沒啟動過
        q.start()
        self.assertTrue(q.stop())
        self.assertTrue(q.stop())

    def test_重複啟動丟錯(self):
        q = self.fake(SLEEP)
        q.start()
        with self.assertRaises(QemuError):
            q.start()

    def test_不理terminate就kill(self):
        q = self.fake(IGNORE_TERM, terminate_timeout=0.2, kill_timeout=2)
        q.start()
        wait_for(q.log_path, "ready")
        t0 = time.monotonic()
        self.assertTrue(q.stop())
        self.assertGreaterEqual(time.monotonic() - t0, 0.2)
        self.assertEqual(q.poll(), -signal.SIGKILL)

    def test_預設逾時是5秒(self):
        q = Qemu(["x"], log_path=self.base / "l")
        self.assertEqual((q.terminate_timeout, q.kill_timeout), (5.0, 5.0))

    def test_提早結束拿得到錯誤訊息(self):
        q = self.fake("import sys;sys.stderr.write('qemu: Could not set up host forwarding rule\\n');sys.exit(1)")
        q.start()
        end = time.monotonic() + 3
        while q.poll() is None and time.monotonic() < end:
            time.sleep(0.01)
        msg = q.early_exit_message()
        self.assertIn("提早結束", msg)
        self.assertIn("exit code 1", msg)
        self.assertIn("Could not set up host forwarding rule", msg)

    def test_還在跑沒有提早結束訊息(self):
        q = self.fake(SLEEP)
        self.assertIsNone(q.early_exit_message())
        q.start()
        self.assertIsNone(q.early_exit_message())

    def test_大量輸出不會塞住(self):
        q = self.fake("import sys\nfor i in range(200000): sys.stderr.write('x'*50+'\\n')\nprint('done')")
        q.start()
        end = time.monotonic() + 3
        while q.poll() is None and time.monotonic() < end:
            time.sleep(0.01)
        self.assertEqual(q.poll(), 0)
        self.assertTrue(q.output_tail().endswith("done"))

    def test_預設log放在serial旁邊(self):
        q = Qemu(["qemu", "-serial", f"file:{self.base}/run-1/qemu-console.log"])
        self.assertEqual(q.log_path, self.base / "run-1" / "qemu-stderr.log")


class DeferSignalsTest(unittest.TestCase):
    def setUp(self):
        self.got = []
        self.old = signal.signal(signal.SIGUSR1, lambda s, f: self.got.append(s))
        self.addCleanup(signal.signal, signal.SIGUSR1, self.old)

    def test_區塊內延後_離開才處理(self):
        with defer_signals([signal.SIGUSR1]):
            signal.raise_signal(signal.SIGUSR1)
            self.assertEqual(self.got, [])
        self.assertEqual(self.got, [signal.SIGUSR1])

    def test_沒訊號就不呼叫(self):
        with defer_signals([signal.SIGUSR1]):
            pass
        self.assertEqual(self.got, [])

    def test_離開後處理函式恢復(self):
        with defer_signals([signal.SIGUSR1]):
            pass
        signal.raise_signal(signal.SIGUSR1)
        self.assertEqual(self.got, [signal.SIGUSR1])

    def test_多次訊號只交一次_例外不吞掉(self):
        def raiser(s, f):
            raise KeyboardInterrupt
        signal.signal(signal.SIGUSR1, raiser)
        with self.assertRaises(KeyboardInterrupt):
            with defer_signals([signal.SIGUSR1]):
                signal.raise_signal(signal.SIGUSR1)
                signal.raise_signal(signal.SIGUSR1)
                x = 1  # 區塊內不會中斷
        self.assertEqual(x, 1)

    def test_區塊內例外時仍恢復處理函式(self):
        with self.assertRaises(ValueError):
            with defer_signals([signal.SIGUSR1]):
                raise ValueError
        signal.raise_signal(signal.SIGUSR1)
        self.assertEqual(self.got, [signal.SIGUSR1])

    def test_巢狀時交給外層(self):
        with defer_signals([signal.SIGUSR1]):
            with defer_signals([signal.SIGUSR1]):
                signal.raise_signal(signal.SIGUSR1)
            self.assertEqual(self.got, [])
        self.assertEqual(self.got, [signal.SIGUSR1])

    def test_預設涵蓋INT_TERM_HUP(self):
        seen = {}
        olds = {s: signal.signal(s, lambda *a: None)
                for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        try:
            with defer_signals():
                for s in olds:
                    seen[s] = signal.getsignal(s)
                    self.assertTrue(callable(seen[s]))
                    self.assertEqual(seen[s].__name__, "hold")
        finally:
            for s, o in olds.items():
                signal.signal(s, o)

    def test_start期間的訊號延後到記下程序之後(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        q = Qemu([sys.executable, "-c", SLEEP], log_path=Path(t.name) / "l")
        self.addCleanup(q.stop)
        orig = __import__("subprocess").Popen

        class P(orig):
            def __init__(s, *a, **k):
                super().__init__(*a, **k)
                signal.raise_signal(signal.SIGINT)  # 啟動後、記下程序前
        import bmclab.qemu as m
        old_int = signal.signal(signal.SIGINT, signal.default_int_handler)
        m.subprocess.Popen = P
        try:
            with self.assertRaises(KeyboardInterrupt):
                q.start()
        finally:
            m.subprocess.Popen = orig
            signal.signal(signal.SIGINT, old_int)
        self.assertIsNotNone(q.pid)  # 已經記下，stop 得到
        self.assertTrue(q.stop())


if __name__ == "__main__":
    unittest.main()
