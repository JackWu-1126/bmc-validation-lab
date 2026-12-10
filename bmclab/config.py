"""設定讀取：bmclab.toml、bmclab.local.toml、環境變數。

優先順序（高到低）：環境變數 BMCLAB_USER／BMCLAB_PASSWORD、bmclab.local.toml 的 [bmc]、
（bmclab.toml 不放帳密）。缺帳密或設定檔壞掉一律丟 PreconditionError（exit code 2）。
"""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional

from bmclab.types import KnownFinding

ENV_USER = "BMCLAB_USER"
ENV_PASSWORD = "BMCLAB_PASSWORD"
CONFIG_NAME = "bmclab.toml"
LOCAL_CONFIG_NAME = "bmclab.local.toml"
_SHA_RE = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class Problem:
    """一個前置條件問題：原因和處理方式。"""
    reason: str
    remedy: str


class PreconditionError(Exception):
    """前置條件不符（session 轉成 exit code 2，不開機）。

    problems 是全部問題；str(e) 是多行中文，每個問題有「原因」和「處理方式」。
    """

    def __init__(self, problems: list[Problem]) -> None:
        self.problems = list(problems)
        super().__init__(self.format())

    @classmethod
    def one(cls, reason: str, remedy: str) -> "PreconditionError":
        return cls([Problem(reason, remedy)])

    def format(self) -> str:
        return "\n".join(f"原因：{p.reason}\n處理方式：{p.remedy}" for p in self.problems)


@dataclass(frozen=True)
class Config:
    data_dir: Path        # 映像檔所在資料夾，也是 run-<pid> 的父目錄（已展開 ~）
    image_name: str
    image_sha256: str     # 預期值（小寫）
    image_url: str
    https_port: int       # TCP，轉發到 BMC 443
    ipmi_port: int        # UDP，轉發到 BMC 623
    known_findings: dict[str, KnownFinding]
    user: str = field(repr=False)
    password: str = field(repr=False)

    @property
    def image_path(self) -> Path:
        return self.data_dir / self.image_name


def _bad(reason: str, remedy: str) -> PreconditionError:
    return PreconditionError.one(reason, remedy)


def _read_toml(path: Path, required: bool) -> dict[str, Any]:
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        if required:
            raise _bad(f"找不到設定檔 {path}", "確認在專案資料夾執行，或從 git 還原 bmclab.toml")
        return {}
    except tomllib.TOMLDecodeError as e:
        raise _bad(f"設定檔 {path} 格式錯誤：{e}", f"修正 {path.name} 的語法（TOML）")
    except OSError as e:
        raise _bad(f"無法讀取設定檔 {path}：{e}", "檢查檔案權限")


def _section(data: Mapping[str, Any], name: str, path: Path) -> Mapping[str, Any]:
    sec = data.get(name)
    if not isinstance(sec, dict):
        raise _bad(f"{path.name} 缺少 [{name}] 區段", f"照 git 裡的 bmclab.toml 補上 [{name}]")
    return sec


def _str(sec: Mapping[str, Any], key: str, where: str, path: Path) -> str:
    v = sec.get(key)
    if not isinstance(v, str) or not v.strip():
        raise _bad(f"{path.name} 的 {where}.{key} 缺少或不是字串", f"在 {path.name} 設定 {where}.{key}")
    return v


def _port(sec: Mapping[str, Any], key: str, path: Path) -> int:
    v = sec.get(key)
    if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 65535:
        raise _bad(f"{path.name} 的 ports.{key} 不是 1～65535 的整數（目前是 {v!r}）",
                   f"在 {path.name} 把 ports.{key} 改成有效的埠號")
    return v


def load_config(config_dir: Optional[Path] = None,
                env: Optional[Mapping[str, str]] = None) -> Config:
    """讀設定。config_dir 預設是專案根目錄（bmclab 套件的上一層）；env 預設 os.environ。"""
    if config_dir is None:
        config_dir = Path(__file__).resolve().parent.parent
    if env is None:
        env = os.environ
    main_path = Path(config_dir) / CONFIG_NAME
    local_path = Path(config_dir) / LOCAL_CONFIG_NAME

    main = _read_toml(main_path, required=True)
    local = _read_toml(local_path, required=False)

    image = _section(main, "image", main_path)
    ports = _section(main, "ports", main_path)
    sha = _str(image, "sha256", "image", main_path).strip().lower()
    if not _SHA_RE.fullmatch(sha):
        raise _bad(f"{main_path.name} 的 image.sha256 不是 64 個十六進位字元", "貼上完整的 sha256")

    findings: dict[str, KnownFinding] = {}
    raw_kf = main.get("known_findings", {})
    if not isinstance(raw_kf, dict):
        raise _bad(f"{main_path.name} 的 known_findings 格式錯誤", "用 [known_findings.KF-1] 的寫法")
    for kid, body in raw_kf.items():
        if not isinstance(body, dict):
            raise _bad(f"{main_path.name} 的 known_findings.{kid} 格式錯誤", "要有 test 和 finding 兩個字串")
        findings[kid] = KnownFinding(
            id=kid,
            test=_str(body, "test", f"known_findings.{kid}", main_path),
            finding=_str(body, "finding", f"known_findings.{kid}", main_path),
        )

    bmc = local.get("bmc", {})
    if not isinstance(bmc, dict):
        raise _bad(f"{local_path.name} 的 [bmc] 格式錯誤", "寫成 [bmc] 區段，內有 user 和 password")
    user = env.get(ENV_USER) or bmc.get("user")
    password = env.get(ENV_PASSWORD) or bmc.get("password")
    missing = [n for n, v in (("user", user), ("password", password))
               if not isinstance(v, str) or not v]
    if missing:
        raise _bad(
            f"沒有 BMC 帳密（缺 {'、'.join(missing)}）",
            f"複製 bmclab.local.example.toml 成 bmclab.local.toml 並填入，"
            f"或設定環境變數 {ENV_USER}、{ENV_PASSWORD}")

    name = _str(image, "name", "image", main_path)
    if name != Path(name).name or name in (".", ".."):
        raise _bad(f"{main_path.name} 的 image.name 不能含路徑（{name!r}）", "只寫檔名，資料夾用 image.dir")

    return Config(
        data_dir=Path(_str(image, "dir", "image", main_path)).expanduser(),
        image_name=name,
        image_sha256=sha,
        image_url=_str(image, "url", "image", main_path),
        https_port=_port(ports, "https", main_path),
        ipmi_port=_port(ports, "ipmi", main_path),
        known_findings=findings,
        user=user, password=password,  # type: ignore[arg-type]
    )
