"""QEMU 啟停、執行目錄（run-<pid>）和訊號延後。

session 的用法（T8）：
    run = RunDir(config.data_dir)            # 目錄名 run-<pid>，還沒建
    run.create(config.image_path, build_fru())   # 建目錄、複製映像檔、寫 fru.bin
    q = Qemu(build_argv(config, run))
    with defer_signals():                    # 啟動到記下程序之間，訊號延後
        q.start()
    ...
    q.stop()                                 # 重複呼叫安全
    run.remove()                             # 只刪自己建立的目錄
"""
from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Iterator, Optional, Sequence

from bmclab.config import Config

QEMU_BIN = "qemu-system-arm"
IMAGE_COPY = "x86.mtd"
FRU_FILE = "fru.bin"
QMP_SOCK = "qmp.sock"
CONSOLE_LOG = "qemu-console.log"
STDERR_LOG = "qemu-stderr.log"
TERMINATE_TIMEOUT = 5.0
KILL_TIMEOUT = 5.0


class QemuError(Exception):
    pass


# ---------------------------------------------------------------- 執行目錄

class RunDir:
    """~/.local/share/bmc-lab/run-<pid>/。只刪自己建立的目錄，而且不可能刪到原始映像檔。"""

    def __init__(self, base: Path, pid: Optional[int] = None) -> None:
        self.base = Path(base)
        self.pid = os.getpid() if pid is None else pid
        self.path = self.base / f"run-{self.pid}"
        self._created = False

    @property
    def image_copy(self) -> Path:
        return self.path / IMAGE_COPY

    @property
    def fru_path(self) -> Path:
        return self.path / FRU_FILE

    @property
    def qmp_sock(self) -> Path:
        return self.path / QMP_SOCK

    @property
    def console_log(self) -> Path:
        return self.path / CONSOLE_LOG

    @property
    def stderr_log(self) -> Path:
        return self.path / STDERR_LOG

    def create(self, original_image: Path, fru: bytes) -> None:
        """建目錄、複製映像檔（真的複製，不是連結）、寫 fru.bin。目錄已存在就丟 QemuError。"""
        try:
            self.path.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            raise QemuError(f"執行目錄 {self.path} 已經存在（不是這次建立的，不會動它）；"
                            f"確認沒有別的 bmclab 在跑後，自己刪掉再重跑")
        self._created = True  # 只有 mkdir 成功才算自己建立的
        original = Path(original_image).resolve()
        if self.path.resolve() in (original, *original.parents):
            raise QemuError("執行目錄包含原始映像檔，拒絕繼續")
        shutil.copyfile(original, self.image_copy)  # 新檔案，不是硬連結或符號連結
        self.fru_path.write_bytes(fru)

    def remove(self) -> None:
        """刪掉自己建立的目錄；沒建立過、或安全檢查不過就什麼都不刪。重複呼叫安全。"""
        if not self._created:
            return
        p = self.path
        if p.is_symlink() or p.name != f"run-{self.pid}" or p.parent.resolve() != self.base.resolve():
            raise QemuError(f"拒絕刪除不符預期的路徑 {p}")
        shutil.rmtree(p, ignore_errors=False)
        self._created = False


# ---------------------------------------------------------------- 命令列

def build_argv(config: Config, run: RunDir, qemu_bin: str = QEMU_BIN) -> list[str]:
    """設計文件的 QEMU 參數；埠轉發只綁 127.0.0.1。"""
    return [
        qemu_bin, "-m", "512", "-M", "ast2500-evb", "-display", "none",
        "-drive", f"file={run.image_copy},format=raw,if=mtd",
        "-drive", f"file={run.fru_path},format=raw,if=none,id=fru",
        "-device", "at24c-eeprom,bus=aspeed.i2c.bus.3,address=0x57,rom-size=16384,drive=fru",
        "-device", "tmp421,id=mbtemp,bus=aspeed.i2c.bus.1,address=0x4c",
        "-nic", (f"user,model=ftgmac100,"
                 f"hostfwd=tcp:127.0.0.1:{config.https_port}-:443,"
                 f"hostfwd=udp:127.0.0.1:{config.ipmi_port}-:623"),
        "-serial", f"file:{run.console_log}",
        "-qmp", f"unix:{run.qmp_sock},server=on,wait=off",
    ]


def qemu_version(qemu_bin: str = QEMU_BIN) -> str:
    """例如 "8.2.2"；查不到回空字串。"""
    try:
        out = subprocess.run([qemu_bin, "--version"], capture_output=True, text=True,
                             timeout=10, stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    m = re.search(r"version (\d+(?:\.\d+)*)", out)
    return m.group(1) if m else ""


# ---------------------------------------------------------------- 訊號延後

@contextmanager
def defer_signals(signals: Optional[Sequence[int]] = None) -> Iterator[None]:
    """區塊內收到訊號只記旗標，離開區塊才交給原本的處理函式（通常是丟 KeyboardInterrupt）。

    原本是 SIG_DFL 的訊號，離開後恢復預設並重送給自己；SIG_IGN 的照樣忽略。
    不在主執行緒時什麼都不做（Python 只允許主執行緒設訊號處理）。可以巢狀。
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    if signals is None:
        signals = [getattr(signal, n) for n in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, n)]
    pending: list[int] = []
    previous = {}

    def hold(signum: int, frame: object) -> None:
        pending.append(signum)

    for s in signals:
        previous[s] = signal.signal(s, hold)
    try:
        yield
    finally:
        for s, old in previous.items():
            signal.signal(s, old)
        if pending:
            first = pending[0]
            old = previous[first]
            if callable(old):
                old(first, None)
            elif old == signal.SIG_DFL:
                os.kill(os.getpid(), first)


# ---------------------------------------------------------------- 程序

class Qemu:
    """一個 QEMU 子程序。stdout、stderr 寫進檔案（不用沒人讀的 PIPE），提早結束時讀得到錯誤訊息。"""

    def __init__(self, argv: Sequence[str], log_path: Optional[Path] = None,
                 terminate_timeout: float = TERMINATE_TIMEOUT,
                 kill_timeout: float = KILL_TIMEOUT) -> None:
        self.argv = list(argv)
        self.log_path = Path(log_path) if log_path else self._default_log()
        self.terminate_timeout = terminate_timeout
        self.kill_timeout = kill_timeout
        self._proc: Optional[subprocess.Popen] = None
        self._log: Optional[IO[bytes]] = None

    def _default_log(self) -> Path:
        # build_argv 的 -serial file:<run>/qemu-console.log 旁邊
        for a in self.argv:
            if a.startswith("file:"):
                return Path(a[5:]).parent / STDERR_LOG
        raise QemuError("沒給 log_path，也找不到 -serial file: 可推算")

    @property
    def pid(self) -> Optional[int]:
        return self._proc.pid if self._proc else None

    def start(self) -> None:
        if self._proc is not None:
            raise QemuError("QEMU 已經啟動過")
        with defer_signals():
            self._log = open(self.log_path, "wb")
            try:
                self._proc = subprocess.Popen(
                    self.argv, stdin=subprocess.DEVNULL, stdout=self._log,
                    stderr=subprocess.STDOUT, start_new_session=True)
            except BaseException:
                self._log.close()
                self._log = None
                raise

    def poll(self) -> Optional[int]:
        """還在跑回 None，否則回 exit code。沒啟動過回 None。"""
        return self._proc.poll() if self._proc else None

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def output_tail(self, max_bytes: int = 4000) -> str:
        """QEMU 的 stdout／stderr 結尾，提早結束時用來報錯。"""
        try:
            with open(self.log_path, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - max_bytes))
                return f.read().decode("utf-8", "replace").strip()
        except OSError:
            return ""

    def early_exit_message(self) -> Optional[str]:
        """已經結束時回中文錯誤訊息（含 QEMU 的輸出），還在跑回 None。"""
        code = self.poll()
        if code is None:
            return None
        tail = self.output_tail()
        return f"QEMU 提早結束（exit code {code}）：{tail or '沒有輸出任何訊息'}"

    def stop(self) -> bool:
        """terminate 等 5 秒、kill 再等 5 秒。重複呼叫、沒啟動過、已結束都安全。回傳程序是否已不在。"""
        proc = self._proc
        gone = True
        if proc is not None and proc.poll() is None:
            for send, wait in ((proc.terminate, self.terminate_timeout), (proc.kill, self.kill_timeout)):
                try:
                    send()
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(wait)
                    break
                except subprocess.TimeoutExpired:
                    continue
            gone = proc.poll() is not None
        if self._log is not None:
            self._log.close()
            self._log = None
        return gone
