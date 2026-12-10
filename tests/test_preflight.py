import hashlib
import socket
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path

from bmclab.config import Config, PreconditionError
from bmclab.preflight import (check_cycles, run_preflight, tcp_port_problem,
                              udp_port_problem)

IMG = b"fake image bytes"
SHA = hashlib.sha256(IMG).hexdigest()


def free_port(kind=socket.SOCK_STREAM):
    s = socket.socket(socket.AF_INET, kind)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def have_all(name):
    return "/usr/bin/" + name


class PortTest(unittest.TestCase):
    def test_TCP空閒埠沒問題(self):
        self.assertIsNone(tcp_port_problem(free_port()))

    def test_TCP有人在聽就失敗(self):
        s = socket.socket()
        self.addCleanup(s.close)
        s.bind(("127.0.0.1", 0))
        s.listen()
        p = tcp_port_problem(s.getsockname()[1])
        self.assertIsNotNone(p)
        self.assertIn(str(s.getsockname()[1]), p.reason)
        self.assertIn("TCP", p.reason)
        self.assertTrue(p.remedy)

    @staticmethod
    def _wait_time_wait(port):
        """等 /proc/net/tcp 出現這個本機埠的 TIME_WAIT（狀態 06）。"""
        suffix = ":%04X" % port
        end = time.monotonic() + 2
        while time.monotonic() < end:
            with open("/proc/net/tcp") as f:
                for line in f.read().splitlines()[1:]:
                    cols = line.split()
                    if cols[1].endswith(suffix) and cols[3] == "06":
                        return
            time.sleep(0.01)
        raise AssertionError("沒有進入 TIME_WAIT")

    def test_TCP的TIME_WAIT不誤報(self):
        srv = socket.socket()
        # QEMU 的監聽埠有設 SO_REUSEADDR；Linux 的 TIME_WAIT 會繼承這個旗標
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen()
        port = srv.getsockname()[1]
        cli = socket.create_connection(("127.0.0.1", port))
        conn, _ = srv.accept()
        conn.close()  # 伺服器端先關，進入 TIME_WAIT
        cli.recv(1)
        cli.close()
        srv.close()
        self._wait_time_wait(port)
        # 確認環境真的有 TIME_WAIT：不設 SO_REUSEADDR 會綁不上
        plain = socket.socket()
        self.addCleanup(plain.close)
        with self.assertRaises(OSError):
            plain.bind(("127.0.0.1", port))
        self.assertIsNone(tcp_port_problem(port))

    def test_UDP被佔用就失敗(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(s.close)
        s.bind(("127.0.0.1", 0))
        p = udp_port_problem(s.getsockname()[1])
        self.assertIsNotNone(p)
        self.assertIn("UDP", p.reason)

    def test_UDP被設了REUSEADDR的程式佔用仍然失敗(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(s.close)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0))
        self.assertIsNotNone(udp_port_problem(s.getsockname()[1]))

    def test_UDP空閒沒問題(self):
        self.assertIsNone(udp_port_problem(free_port(socket.SOCK_DGRAM)))

    def test_檢查完立刻釋放(self):
        port = free_port()
        tcp_port_problem(port)
        s = socket.socket()
        self.addCleanup(s.close)
        s.bind(("127.0.0.1", port))  # 沒被留住
        uport = free_port(socket.SOCK_DGRAM)
        udp_port_problem(uport)
        u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(u.close)
        u.bind(("127.0.0.1", uport))


class CyclesTest(unittest.TestCase):
    def test_合法值(self):
        for v, n in ((1, 1), (5, 5), (1000, 1000), ("20", 20)):
            self.assertEqual(check_cycles(v), n)

    def test_不合法值(self):
        for v in (0, 1001, -1, 2.5, "abc", "", "1.5", "-3", True, None, "٣"):
            with self.subTest(v=v):
                with self.assertRaises(PreconditionError) as cm:
                    check_cycles(v)
                self.assertIn("1～1000", cm.exception.problems[0].reason)
                self.assertTrue(cm.exception.problems[0].remedy)


class PreflightTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = Path(t.name)
        self.data = self.tmp / "data"
        self.data.mkdir()
        (self.data / "img.mtd").write_bytes(IMG)
        self.cfg = Config(
            data_dir=self.data, image_name="img.mtd", image_sha256=SHA,
            image_url="https://example.invalid/img.mtd",
            https_port=free_port(), ipmi_port=free_port(socket.SOCK_DGRAM),
            known_findings={}, user="u", password="p")
        self.report = self.tmp / "reports" / "r1"

    def run_pf(self, cfg=None, cycles=5, which=have_all, report=None):
        return run_preflight(cfg or self.cfg, cycles, report or self.report, which=which)

    def reasons(self, cm):
        return "\n".join(p.reason for p in cm.exception.problems)

    def test_全部正常(self):
        r = self.run_pf()
        self.assertTrue(r.sha_ok)
        self.assertEqual(r.image_sha256, SHA)
        self.assertEqual(r.warnings, ())
        self.assertTrue(self.report.is_dir())
        self.assertEqual(list(self.report.iterdir()), [])  # 試寫的暫存檔已清掉

    def test_sha不符只警告不擋(self):
        cfg = replace(self.cfg, image_sha256="0" * 64)
        r = self.run_pf(cfg)
        self.assertFalse(r.sha_ok)
        self.assertEqual(r.image_sha256, SHA)
        self.assertEqual(len(r.warnings), 1)
        self.assertIn("sha256", r.warnings[0])
        self.assertIn("不套用已知發現", r.warnings[0])

    def test_映像檔不存在(self):
        (self.data / "img.mtd").unlink()
        with self.assertRaises(PreconditionError) as cm:
            self.run_pf()
        p = cm.exception.problems[0]
        self.assertIn(str(self.data / "img.mtd"), p.reason)
        self.assertIn("映像檔不存在", p.reason)
        self.assertIn("https://example.invalid/img.mtd", p.remedy)

    def test_程式沒安裝(self):
        for missing, hint in (("qemu-system-arm", "apt install qemu-system-arm"),
                              ("ipmitool", "apt install ipmitool")):
            with self.subTest(missing=missing):
                with self.assertRaises(PreconditionError) as cm:
                    self.run_pf(which=lambda n: None if n == missing else "/x/" + n)
                self.assertEqual(len(cm.exception.problems), 1)
                self.assertIn(missing, cm.exception.problems[0].reason)
                self.assertIn(hint, cm.exception.problems[0].remedy)

    def test_TCP埠被佔用(self):
        s = socket.socket()
        self.addCleanup(s.close)
        s.bind(("127.0.0.1", self.cfg.https_port))
        s.listen()
        with self.assertRaises(PreconditionError) as cm:
            self.run_pf()
        self.assertIn(f"TCP 埠 {self.cfg.https_port}", self.reasons(cm))

    def test_UDP埠被佔用(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(s.close)
        s.bind(("127.0.0.1", self.cfg.ipmi_port))
        with self.assertRaises(PreconditionError) as cm:
            self.run_pf()
        self.assertIn(f"UDP 埠 {self.cfg.ipmi_port}", self.reasons(cm))

    def test_壓力次數不合法(self):
        with self.assertRaises(PreconditionError) as cm:
            self.run_pf(cycles=0)
        self.assertIn("壓力回歸次數", self.reasons(cm))

    def test_報告位置無法建立(self):
        blocker = self.tmp / "file"
        blocker.write_text("x")
        with self.assertRaises(PreconditionError) as cm:
            self.run_pf(report=blocker / "sub")
        self.assertIn("報告輸出位置", self.reasons(cm))
        self.assertTrue(cm.exception.problems[0].remedy)

    def test_報告位置無法寫入(self):
        import os
        if os.geteuid() == 0:
            self.skipTest("root 不受權限限制")
        ro = self.tmp / "ro"
        ro.mkdir()
        ro.chmod(0o500)
        self.addCleanup(ro.chmod, 0o700)
        with self.assertRaises(PreconditionError) as cm:
            self.run_pf(report=ro)
        self.assertIn("報告輸出位置", self.reasons(cm))

    def test_多個問題一次列出(self):
        (self.data / "img.mtd").unlink()
        with self.assertRaises(PreconditionError) as cm:
            self.run_pf(cycles=0, which=lambda n: None)
        self.assertEqual(len(cm.exception.problems), 4)  # 次數、兩個程式、映像檔
        self.assertEqual(str(cm.exception).count("處理方式"), 4)

    def test_資料夾在mnt底下(self):
        cfg = replace(self.cfg, data_dir=Path("/mnt/c/whatever"))
        with self.assertRaises(PreconditionError) as cm:
            self.run_pf(cfg)
        self.assertIn("/mnt", self.reasons(cm))


if __name__ == "__main__":
    unittest.main()
