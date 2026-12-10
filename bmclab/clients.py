"""BMC 用戶端：IPMI（ipmitool）、Redfish（urllib）、Journal 讀取器、指令紀錄。

- 所有指令都以 CommandRecord 交給 sink；內容在建立 CommandRecord 之前就已遮蔽。
- 只連 127.0.0.1。密碼只放 IPMI_PASSWORD 環境變數（ipmitool）或 Authorization 標頭（Redfish，不記錄）。
- 連不上、逾時丟 TransportError；有回應但內容不完整、解析不了丟 ReadError。
"""
from __future__ import annotations

import base64
import binascii
import http.client
import json
import os
import re
import ssl
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from bmclab.types import (
    CommandRecord, JournalEntry, JournalMark, JournalRotated, ReadError, SelEntry, State,
    TransportError,
)

LOCALHOST = "127.0.0.1"
RESPONSE_LOG_LIMIT = 2000  # 紀錄裡每筆回應最多留這麼多字元（遮蔽之後才截斷）


# ---------------------------------------------------------------- 指令紀錄

class CommandRecorder:
    """把指令包成已遮蔽的 CommandRecord 交給 sink；可設定目前的測項名稱。"""

    def __init__(self, redactor: Any, sink: Optional[Callable[[CommandRecord], None]] = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.redactor = redactor
        self.sink = sink
        self.clock = clock
        self.test = ""

    def set_test(self, name: str) -> None:
        self.test = name

    def record(self, channel: str, request: str, response: str, t: float, duration: float) -> None:
        response = self.redactor.redact(response)
        if len(response) > RESPONSE_LOG_LIMIT:
            response = response[:RESPONSE_LOG_LIMIT] + f"...(截斷，共 {len(response)} 字元)"
        rec = CommandRecord(t=t, duration=duration, channel=channel,
                            request=self.redactor.redact(request), response=response, test=self.test)
        if self.sink is not None:
            self.sink(rec)


# ---------------------------------------------------------------- IPMI

Runner = Callable[[list, dict, float], "tuple[int, str, str]"]


def _default_runner(cmd: list, env: dict, timeout: float) -> "tuple[int, str, str]":
    """執行子程序，回傳 (returncode, stdout, stderr)。逾時或找不到程式丟 TransportError。"""
    try:
        p = subprocess.run(cmd, env=env, capture_output=True, text=True, errors="replace",
                           timeout=timeout, stdin=subprocess.DEVNULL,
                           start_new_session=(os.name == "posix"))
    except subprocess.TimeoutExpired as e:
        raise TransportError(f"ipmitool 逾時（{timeout} 秒）") from e
    except OSError as e:
        raise TransportError(f"無法執行 ipmitool：{e}") from e
    return p.returncode, p.stdout or "", p.stderr or ""


_RAKP_INVALID = "RAKP 2 HMAC is invalid"
# BMC 有回應（拒絕或回錯誤碼）的特徵；其餘非 0 結束都當成連不上
_BMC_REPLY_MARKERS = (_RAKP_INVALID, "rsp=0x", "Insufficient privilege", "Unauthorized name",
                      "Invalid user name", "Invalid channel")
_RAW_NOT_FOUND = re.compile(r"rsp=0xcb\b")
_POWER_OPS = ("on", "off", "soft", "reset", "cycle")
SEL_MAX_ENTRIES = 1000
SEL_MAX_ATTEMPTS = 3


class _SelListChanged(Exception):
    """走到一半收到 0xcb，清單中途變了。"""


class IpmiClient:
    """ipmitool 用戶端。每個指令一個短命子程序，不自動重送。"""

    def __init__(self, user: str, password: str, recorder: CommandRecorder, *, port: int = 2623,
                 runner: Optional[Runner] = None, timeout: float = 12.0,
                 ipmitool: str = "ipmitool") -> None:
        self.user = user
        self.password = password
        self.port = port
        self.recorder = recorder
        self.runner = runner or _default_runner
        self.timeout = timeout
        self.ipmitool = ipmitool
        recorder.redactor.add(password)

    # -- 底層

    def _argv(self, args: list, verbose: bool) -> list:
        cmd = [self.ipmitool, "-I", "lanplus", "-H", LOCALHOST, "-p", str(self.port),
               "-U", self.user, "-E", "-C", "17", "-N", "2", "-R", "1"]
        if verbose:
            cmd.append("-v")
        return cmd + [str(a) for a in args]

    def _run(self, args: list, *, verbose: bool = False, password: Optional[str] = None,
             timeout: Optional[float] = None) -> "tuple[int, str]":
        """跑一次，回傳 (returncode, 合併輸出)；逾時或程式不存在丟 TransportError。只跑一次。"""
        pw = self.password if password is None else password
        self.recorder.redactor.add(pw)
        timeout = self.timeout if timeout is None else timeout
        cmd = self._argv(args, verbose)
        env = {k: v for k, v in os.environ.items() if k != "IPMI_PASSWORD"}
        env["IPMI_PASSWORD"] = pw
        t0 = self.recorder.clock()
        try:
            rc, out, err = self.runner(cmd, env, timeout)
        except TransportError as e:
            self.recorder.record("ipmi", " ".join(cmd[1:]), f"錯誤：{e}", t0, self.recorder.clock() - t0)
            raise
        text = out + (("\n" + err) if err else "")
        self.recorder.record("ipmi", " ".join(cmd[1:]), f"rc={rc}\n{text}", t0, self.recorder.clock() - t0)
        return rc, text

    @staticmethod
    def _bmc_replied(text: str) -> bool:
        return any(m in text for m in _BMC_REPLY_MARKERS)

    def _run_checked(self, args: list, **kw: Any) -> "tuple[int, str]":
        """非 0 且看不出 BMC 有回應（連不上、session 建不起來）丟 TransportError。"""
        rc, text = self._run(args, **kw)
        if rc != 0 and not self._bmc_replied(text):
            raise TransportError(f"ipmitool 連不上 BMC：{text.strip()[-200:]}")
        return rc, text

    # -- 介面

    def power_status(self, timeout: float) -> State:
        rc, text = self._run_checked(["chassis", "power", "status"], timeout=timeout)
        m = re.search(r"Chassis Power is (on|off)", text, re.IGNORECASE)
        if rc != 0 or not m:
            raise ReadError(f"無法解析 chassis power status：{text.strip()[-200:]}")
        return State.On if m.group(1).lower() == "on" else State.Off

    def chassis(self, op: str) -> str:
        """chassis power <op>。只送一次；BMC 拒絕時回傳拒絕訊息文字（不丟例外），連不上丟 TransportError。"""
        if op not in _POWER_OPS:
            raise ValueError(f"不支援的電源操作：{op}")
        _, text = self._run_checked(["chassis", "power", op])
        return text

    def mc_info(self) -> str:
        rc, text = self._run_checked(["mc", "info"])
        if rc != 0:
            raise ReadError(f"mc info 被 BMC 拒絕：{text.strip()[-200:]}")
        return text

    def cold_reset(self) -> None:
        rc, text = self._run_checked(["mc", "reset", "cold"])
        if rc != 0:
            raise ReadError(f"mc reset cold 被 BMC 拒絕：{text.strip()[-200:]}")

    def try_password(self, pw: str) -> bool:
        """用給定密碼連線一次（加 -v）。看到 RAKP 2 HMAC is invalid 才算被拒（False）。"""
        rc, text = self._run(["chassis", "power", "status"], verbose=True, password=pw)
        if _RAKP_INVALID in text:
            return False
        if rc == 0:
            return True
        if "rsp=0x" in text or "Insufficient privilege" in text:
            return True  # session 已建立（密碼被接受），只是指令被拒
        raise TransportError(f"ipmitool 連不上 BMC：{text.strip()[-200:]}")

    # -- SEL

    def _raw_sel(self, record_id: int) -> Optional[bytes]:
        """raw 0x0a 0x43 取一筆；回傳回應位元組，BMC 回 0xcb 時回傳 None。"""
        args = ["raw", "0x0a", "0x43", "0", "0", f"0x{record_id & 0xff:02x}",
                f"0x{(record_id >> 8) & 0xff:02x}", "0", "0xff"]
        rc, text = self._run_checked(args)
        if rc != 0:
            if _RAW_NOT_FOUND.search(text):
                return None
            raise ReadError(f"SEL raw 指令被 BMC 拒絕：{text.strip()[-200:]}")
        try:
            data = bytes(int(tok, 16) for tok in text.split())
        except ValueError as e:
            raise ReadError(f"SEL 回應不是十六進位位元組：{text.strip()[:200]}") from e
        if len(data) < 18:
            raise ReadError(f"SEL 回應只有 {len(data)} 位元組（至少要 18）")
        return data

    @staticmethod
    def _parse_sel(data: bytes) -> "tuple[int, SelEntry]":
        next_id = data[0] | (data[1] << 8)
        entry = SelEntry(record_id=data[2] | (data[3] << 8),
                         timestamp=int.from_bytes(data[5:9], "little"),
                         sensor_type=data[12], sensor_num=data[13], event_type=data[14],
                         data=bytes(data[15:18]))
        return next_id, entry

    def sel_last_id(self) -> Optional[int]:
        """最後一筆 SEL 的紀錄編號（要編號 0xffff）；清單是空的回傳 None。"""
        data = self._raw_sel(0xFFFF)
        if data is None:
            return None
        return self._parse_sel(data)[1].record_id

    def _read_sel_once(self) -> list:
        entries: list = []
        seen: set = set()
        request_id = 0
        while True:
            data = self._raw_sel(request_id)
            if data is None:
                if request_id == 0:
                    return []  # 第一筆就沒有：清單是空的
                raise _SelListChanged()
            next_id, entry = self._parse_sel(data)
            if entry.record_id in seen:
                raise ReadError(f"SEL 編號 0x{entry.record_id:04x} 重複出現")
            seen.add(entry.record_id)
            entries.append(entry)
            if len(entries) > SEL_MAX_ENTRIES:
                raise ReadError(f"SEL 超過 {SEL_MAX_ENTRIES} 筆")
            if next_id == 0xFFFF:
                return entries
            request_id = next_id

    def sel_entries(self) -> list:
        """逐筆讀 SEL。走到一半收到 0xcb 就從頭重讀，連第一次最多 3 次，仍不行丟 ReadError。"""
        for _ in range(SEL_MAX_ATTEMPTS):
            try:
                return self._read_sel_once()
            except _SelListChanged:
                continue
        raise ReadError(f"SEL 在讀取途中連續 {SEL_MAX_ATTEMPTS} 次被改動")


# ---------------------------------------------------------------- Redfish

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None  # 不轉址：3xx 變成 HTTPError，帳密不會被送到別處


def build_opener(extra_handlers: tuple = ()) -> urllib.request.OpenerDirector:
    """Redfish 專用的 opener：無 proxy、不轉址、不驗證憑證（只有這個 opener）。"""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect(),
        urllib.request.HTTPSHandler(context=ctx), *extra_handlers)


class RedfishClient:
    """Redfish 用戶端。base URL 固定 https://127.0.0.1:<埠>。

    有 HTTP 回應一律回 (code, json)；連不上丟 TransportError。
    auth=None 用建構時的預設帳密；給 (user, password) 則用它。
    body 的定義：
    - 4xx／5xx／3xx：body 不是 JSON、是空的，或讀到一半斷線，回 (code, None)。
    - 2xx：空 body 回 (code, None)；非空但不是 JSON、或讀到一半斷線丟 ReadError。
    """

    def __init__(self, port: int, user: str, password: str, recorder: CommandRecorder, *,
                 opener: Any = None) -> None:
        self.base = f"https://{LOCALHOST}:{port}"
        self.user = user
        self.password = password
        self.recorder = recorder
        self.opener = opener or build_opener()
        recorder.redactor.add(password)

    def get(self, path: str, timeout: float, auth: Optional["tuple[str, str]"] = None) -> "tuple[int, Any]":
        return self._request("GET", path, None, timeout, auth)

    def post(self, path: str, body: Any, timeout: float,
             auth: Optional["tuple[str, str]"] = None) -> "tuple[int, Any]":
        return self._request("POST", path, body, timeout, auth)

    def _request(self, method: str, path: str, body: Any, timeout: float,
                 auth: Optional["tuple[str, str]"]) -> "tuple[int, Any]":
        if (not path.startswith("/") or path.startswith("//") or "\r" in path or "\n" in path
                or " " in path):
            raise ValueError(f"Redfish 路徑只能是 / 開頭的路徑：{path!r}")
        user, pw = auth if auth is not None else (self.user, self.password)
        self.recorder.redactor.add(pw)
        token = base64.b64encode(f"{user}:{pw}".encode()).decode()
        data = None
        headers = {"Accept": "application/json", "Authorization": f"Basic {token}"}
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        request_text = f"{method} {path}" + (f" {json.dumps(body)}" if body is not None else "")
        t0 = self.recorder.clock()

        def done(response: str) -> None:
            self.recorder.record("redfish", request_text, response, t0, self.recorder.clock() - t0)

        try:
            resp = self.opener.open(req, timeout=timeout)
            code = resp.status if hasattr(resp, "status") else resp.getcode()
            is_error_status = False
            reader = resp
        except urllib.error.HTTPError as e:
            code, is_error_status, reader = e.code, True, e
        except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
            done(f"連線失敗：{type(e).__name__}: {e}")
            raise TransportError(f"Redfish 連不上：{e}") from e

        try:
            try:
                raw = reader.read()
            except (OSError, http.client.HTTPException) as e:
                done(f"{code} 讀取中斷：{type(e).__name__}: {e}")
                if is_error_status or code >= 300:
                    return code, None
                raise ReadError(f"Redfish 回應讀到一半中斷：{e}") from e
        finally:
            try:
                reader.close()
            except Exception:
                pass
        text = raw.decode("utf-8", errors="replace")
        done(f"{code} {text}")
        if not raw.strip():
            return code, None
        try:
            return code, json.loads(text)
        except ValueError as e:
            if is_error_status or code >= 300:
                return code, None
            raise ReadError(f"Redfish 回應不是 JSON（HTTP {code}）") from e


# ---------------------------------------------------------------- Journal

JOURNAL_URI = "/redfish/v1/Managers/bmc/LogServices/Journal/Entries"
JOURNAL_PAGE = 1000
JOURNAL_MAX_PAGES = 200
_CURSOR_I = re.compile(r"(?:^|;)i=([0-9a-fA-F]+)(?:;|$)")
_CURSOR_B = re.compile(r"(?:^|;)b=([0-9a-fA-F]+)(?:;|$)")


def parse_cursor(entry_id: str) -> "tuple[str, int]":
    """解開 Journal 的 Id（base64 的 systemd 游標），回傳 (開機識別碼, 流水號)。壞掉丟 ReadError。"""
    try:
        s = entry_id.strip()
        s = s + "=" * (-len(s) % 4)
        try:
            raw = base64.b64decode(s, validate=True)
        except binascii.Error:
            raw = base64.urlsafe_b64decode(s)
        cursor = raw.decode("utf-8")
    except (binascii.Error, ValueError, AttributeError) as e:
        raise ReadError(f"Journal Id 解不開：{entry_id!r}") from e
    mi, mb = _CURSOR_I.search(cursor), _CURSOR_B.search(cursor)
    if not mi or not mb:
        raise ReadError(f"Journal Id 不是游標格式：{entry_id!r}")
    return mb.group(1), int(mi.group(1), 16)


def _parse_created(value: Any) -> float:
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError as e:
        raise ReadError(f"Journal Created 解析不了：{value!r}") from e
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


class RedfishJournalReader:
    """經 Redfish 讀 BMC Journal。標記、往後讀、輪替偵測（AC-15、AC-16 共用）。"""

    def __init__(self, redfish: Any, *, timeout: float = 20.0, page_size: int = JOURNAL_PAGE) -> None:
        self.redfish = redfish
        self.timeout = timeout
        self.page = page_size

    # -- 低階

    def _get_json(self, path: str) -> dict:
        code, body = self.redfish.get(path, self.timeout)
        if code != 200 or not isinstance(body, dict):
            raise ReadError(f"Journal 讀取失敗：HTTP {code}")
        return body

    @staticmethod
    def _members(body: dict) -> list:
        members = body.get("Members")
        if not isinstance(members, list):
            raise ReadError("Journal 回應缺少 Members")
        out = []
        for m in members:
            if not isinstance(m, dict) or not isinstance(m.get("Id"), str) \
                    or not isinstance(m.get("Message"), str) or "Created" not in m:
                raise ReadError("Journal 紀錄缺少 Id／Created／Message")
            out.append(JournalEntry(id=m["Id"], created=_parse_created(m["Created"]), message=m["Message"]))
        return out

    @staticmethod
    def _count(body: dict) -> int:
        n = body.get("Members@odata.count")
        if not isinstance(n, int) or isinstance(n, bool) or n < 0:
            raise ReadError("Journal 回應缺少 Members@odata.count")
        return n

    @staticmethod
    def _local_path(link: str) -> str:
        """nextLink 只取路徑和查詢，主機一律用固定的 127.0.0.1。"""
        if link.startswith("/"):
            return link
        m = re.match(r"^https?://[^/]+(/.*)$", link)
        if not m:
            raise ReadError(f"Journal nextLink 格式不對：{link!r}")
        return m.group(1)

    def _page_path(self, skip: int, top: int) -> str:
        return f"{JOURNAL_URI}?$skip={skip}&$top={top}"

    def _read_from(self, skip: int) -> "tuple[list, int]":
        """從 skip 起讀到最後（超過一頁就接著讀到底）。回傳 (紀錄, 總筆數)。"""
        path: Optional[str] = self._page_path(skip, self.page)
        out: list = []
        total = 0
        seen_paths: set = set()
        pos = skip
        for _ in range(JOURNAL_MAX_PAGES):
            if path in seen_paths:
                raise ReadError("Journal nextLink 重複，疑似無窮迴圈")
            seen_paths.add(path)
            body = self._get_json(path)
            total = self._count(body)
            members = self._members(body)
            out.extend(members)
            pos += len(members)
            link = body.get("Members@odata.nextLink")
            if isinstance(link, str) and link:
                path = self._local_path(link)
            elif members and pos < total:
                path = self._page_path(pos, self.page)  # 沒給 nextLink 但還沒讀完
            else:
                return out, total
        raise ReadError("Journal 超過頁數上限")

    # -- 介面

    def mark(self) -> JournalMark:
        body = self._get_json(f"{JOURNAL_URI}?$top=1")
        count = self._count(body)
        if count == 0:
            return JournalMark(position=-1, id="", boot_id="", seq=-1)
        body = self._get_json(self._page_path(count - 1, 1))
        members = self._members(body)
        if not members:
            raise ReadError("Journal 取標記時最後一筆讀不到")
        last = members[-1]
        boot_id, seq = parse_cursor(last.id)
        return JournalMark(position=count - 1, id=last.id, boot_id=boot_id, seq=seq)

    def read_since(self, mark: JournalMark, before: int = 0) -> list:
        """標記之後新增的紀錄（同開機識別碼、流水號較大）；before=N 時再多帶標記（含）之前的 N 筆。

        標記那筆的位置沒變就只讀新增的；對不上（輪替移位）就改讀最後 1000 筆再依流水號過濾；
        連標記那筆都找不到丟 JournalRotated。
        """
        before = max(0, before)
        if mark.position < 0:  # 標記時沒有任何紀錄：全部都是新的
            entries, _ = self._read_from(0)
            return self._only_new(entries, mark)
        anchored = self._try_anchored(mark, before)
        if anchored is not None:
            return anchored
        return self._read_tail(mark, before)

    def _try_anchored(self, mark: JournalMark, before: int) -> Optional[list]:
        start = max(0, mark.position - max(before, 1) + 1)
        try:
            entries, _ = self._read_from(start)
        except ReadError as e:
            if "HTTP 400" in str(e):  # 位置超出範圍：視為被輪替
                return None
            raise
        idx = mark.position - start
        if idx >= len(entries) or entries[idx].id != mark.id:
            return None
        return self._split(entries, idx, mark, before)

    def _read_tail(self, mark: JournalMark, before: int) -> list:
        body = self._get_json(f"{JOURNAL_URI}?$top=1")
        count = self._count(body)
        entries, _ = self._read_from(max(0, count - JOURNAL_PAGE))
        for idx, e in enumerate(entries):
            if e.id == mark.id:
                return self._split(entries, idx, mark, before)
        raise JournalRotated("Journal 已輪替，無法判斷")

    def _split(self, entries: list, idx: int, mark: JournalMark, before: int) -> list:
        head = entries[max(0, idx - before + 1): idx + 1] if before > 0 else []
        return head + self._only_new(entries[idx + 1:], mark)

    @staticmethod
    def _only_new(entries: list, mark: JournalMark) -> list:
        out = []
        for e in entries:
            boot_id, seq = parse_cursor(e.id)  # 解不開丟 ReadError
            if mark.position < 0 or (boot_id == mark.boot_id and seq > mark.seq):
                out.append(e)
        return out
