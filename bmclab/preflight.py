"""前置檢查（AC-4、AC-27）。全部不開機；有任何問題丟 PreconditionError，列出所有問題。"""
from __future__ import annotations

import hashlib
import socket
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import shutil

from bmclab.config import Config, PreconditionError, Problem

CYCLES_MIN = 1
CYCLES_MAX = 1000
REQUIRED_TOOLS = {
    "qemu-system-arm": "sudo apt install qemu-system-arm",
    "ipmitool": "sudo apt install ipmitool",
}


@dataclass(frozen=True)
class PreflightResult:
    image_path: Path
    image_sha256: str     # 實際算出的值
    sha_ok: bool          # False 時 session 要加警告，且不套用已知發現
    warnings: tuple[str, ...]


def check_cycles(value: Any) -> int:
    """壓力回歸次數：1～1000 的整數（int 或純數字字串）。不合法丟 PreconditionError。"""
    n: Optional[int] = None
    if isinstance(value, int) and not isinstance(value, bool):
        n = value
    elif isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        n = int(value.strip())
    if n is None or not CYCLES_MIN <= n <= CYCLES_MAX:
        raise PreconditionError.one(
            f"壓力回歸次數必須是 {CYCLES_MIN}～{CYCLES_MAX} 的整數（收到 {value!r}）",
            f"例如 --cycles 5；不指定時預設 5 次")
    return n


def _port_problem(kind: str, port: int, err: OSError) -> Problem:
    return Problem(
        f"{kind} 埠 {port}（127.0.0.1）已被佔用：{err}",
        f"關掉佔用 {kind} {port} 的程式（例如上一次殘留的 qemu-system-arm：pkill qemu-system-arm），再重跑")


def tcp_port_problem(port: int) -> Optional[Problem]:
    """TCP 用 SO_REUSEADDR 試綁，TIME_WAIT 不會誤報；有人在聽仍會失敗。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port))
        return None
    except OSError as e:
        return _port_problem("TCP", port, e)
    finally:
        s.close()


def udp_port_problem(port: int) -> Optional[Problem]:
    """UDP 不可設 SO_REUSEADDR，否則被佔用也會綁成功。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.bind(("127.0.0.1", port))
        return None
    except OSError as e:
        return _port_problem("UDP", port, e)
    finally:
        s.close()


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _report_dir_problem(report_dir: Path) -> Optional[Problem]:
    try:
        report_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=report_dir):
            pass
        return None
    except OSError as e:
        return Problem(f"報告輸出位置 {report_dir} 無法建立或寫入：{e}",
                       "用 --report-dir 指定一個可以寫入的資料夾")


def run_preflight(config: Config, cycles: Any, report_dir: Path,
                  which: Callable[[str], Optional[str]] = shutil.which) -> PreflightResult:
    """依 AC-4 檢查全部項目。回傳 PreflightResult，有問題丟 PreconditionError（含全部問題）。"""
    problems: list[Problem] = []
    warnings: list[str] = []

    try:
        check_cycles(cycles)
    except PreconditionError as e:
        problems.extend(e.problems)

    for tool, install in REQUIRED_TOOLS.items():
        if which(tool) is None:
            problems.append(Problem(f"找不到 {tool}（沒安裝）", f"安裝：{install}"))

    if str(config.data_dir.resolve()).startswith("/mnt/"):
        problems.append(Problem(
            f"資料夾 {config.data_dir} 在 /mnt 底下，不支援 unix socket（QMP 用）",
            "把 bmclab.toml 的 image.dir 改到 WSL 的家目錄，例如 ~/.local/share/bmc-lab"))

    image = config.image_path
    sha, sha_ok = "", True
    if not image.is_file():
        problems.append(Problem(
            f"映像檔不存在：{image}",
            f"下載到 {config.data_dir}：curl -L -o {image} '{config.image_url}'"
            f"（Jenkins 只保留最新建置，網址可能已失效；預期 sha256 {config.image_sha256}）"))
    else:
        try:
            sha = sha256_of(image)
        except OSError as e:
            problems.append(Problem(f"無法讀取映像檔 {image}：{e}", "檢查檔案權限"))
        else:
            sha_ok = sha == config.image_sha256
            if not sha_ok:
                warnings.append(
                    f"映像檔 sha256 和設定不同（實際 {sha}，預期 {config.image_sha256}）："
                    f"照常執行，但不套用已知發現")

    for check, port in ((tcp_port_problem, config.https_port), (udp_port_problem, config.ipmi_port)):
        p = check(port)
        if p:
            problems.append(p)

    p = _report_dir_problem(Path(report_dir))
    if p:
        problems.append(p)

    if problems:
        raise PreconditionError(problems)
    return PreflightResult(image, sha, sha_ok, tuple(warnings))
