"""密碼遮蔽和隨機密碼產生。

所有紀錄在「產生時」就要遮蔽（先遮蔽，之後才做 HTML／XML 跳脫或 JSON 編碼）。
Redactor 涵蓋：
- 明文（含 JSON 跳脫後的形式、URL 編碼後的形式）
- 單獨密碼的 base64，以及 Basic Auth（base64 of user:password，解開後含密碼的任何 base64 字串）
- JSON 的 "Password" 欄位（不論值是什麼一律換成 ***）
- Authorization 標頭整行
"""
from __future__ import annotations

import base64
import binascii
import json
import re
import secrets
import threading
from urllib.parse import quote

MASK = "***"

_PASSWORD_FIELD = re.compile(r'("Password"\s*:\s*)"(?:[^"\\]|\\.)*"', re.IGNORECASE)
_AUTH_LINE = re.compile(r"(?im)^(\s*Authorization\s*:).*$")
_B64_TOKEN = re.compile(r"[A-Za-z0-9+/_-]{8,}={0,2}")
_BASIC_TOKEN = re.compile(r"(?i)(\bBasic\s+)([A-Za-z0-9+/_-]+={0,2})")
_MIN_DECODE_LEN = 6  # 太短的密碼不拿來比對解碼後的 base64，避免誤判


def _b64_decode(token: str) -> bytes | None:
    token = token.rstrip("=").replace("-", "+").replace("_", "/")
    token += "=" * (-len(token) % 4)
    try:
        return base64.b64decode(token)
    except (binascii.Error, ValueError):
        return None


class Redactor:
    """登記要遮蔽的字串，redact() 把它們全部換成 ***。執行緒安全。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._secrets: set[str] = set()
        self._variants: list[str] = []  # 依長度由長到短，避免短的先換掉長的一部分

    def add(self, secret: str) -> None:
        if not secret:
            return
        variants = {
            secret,
            json.dumps(secret)[1:-1],
            quote(secret, safe=""),
            base64.b64encode(secret.encode()).decode(),
            base64.urlsafe_b64encode(secret.encode()).decode(),
        }
        with self._lock:
            self._secrets.add(secret)
            self._variants = sorted(set(self._variants) | {v for v in variants if v},
                                    key=len, reverse=True)

    def redact(self, text: str) -> str:
        if not text:
            return text
        with self._lock:
            variants = list(self._variants)
            decodable = [s for s in self._secrets if len(s) >= _MIN_DECODE_LEN]
        text = _AUTH_LINE.sub(lambda m: f"{m.group(1)} {MASK}", text)
        text = _PASSWORD_FIELD.sub(lambda m: f'{m.group(1)}"{MASK}"', text)
        text = _BASIC_TOKEN.sub(lambda m: m.group(1) + (MASK if _is_credential(m.group(2)) else m.group(2)),
                                text)
        for v in variants:
            text = text.replace(v, MASK)
        if decodable:
            text = _B64_TOKEN.sub(lambda m: MASK if _hides_secret(m.group(0), decodable) else m.group(0),
                                  text)
        return text


def _is_credential(token: str) -> bool:
    """Basic 後面的 base64 解開含 ':'（user:password）就當成憑證。"""
    raw = _b64_decode(token)
    return raw is not None and b":" in raw


def _hides_secret(token: str, secrets_: list[str]) -> bool:
    raw = _b64_decode(token)
    if not raw:
        return False
    try:
        decoded = raw.decode("utf-8", errors="ignore")
    except Exception:  # pragma: no cover
        return False
    return any(s in decoded for s in secrets_)


# ---------------------------------------------------------------- 隨機密碼

_CLASSES = (
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "abcdefghijklmnopqrstuvwxyz",
    "0123456789",
    "-_+=",
)


def _has_sequence(pw: str) -> bool:
    """3 個以上連續遞增或遞減的字元（不分大小寫），BMC 的密碼規則不允許長遞增序列。"""
    low = pw.lower()
    for i in range(len(low) - 2):
        d1 = ord(low[i + 1]) - ord(low[i])
        d2 = ord(low[i + 2]) - ord(low[i + 1])
        if d1 == d2 and d1 in (1, -1):
            return True
    return False


def generate_password(length: int = 16) -> str:
    """隨機密碼：16 字元，四類字元（大寫、小寫、數字、-_+=）輪流，用 secrets。

    起始的類別也是隨機的，所以 16 字元每一類都出現 4 次。
    """
    if length < 8:
        raise ValueError("密碼至少 8 字元")
    while True:
        offset = secrets.randbelow(len(_CLASSES))
        pw = "".join(secrets.choice(_CLASSES[(offset + i) % len(_CLASSES)]) for i in range(length))
        if not _has_sequence(pw):
            return pw
