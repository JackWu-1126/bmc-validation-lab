"""BMC 資訊與帳號測項（AC-18～20）。"""
from __future__ import annotations

import re

from bmclab.framework import REDFISH_TIMEOUT_S, RESET_PATH, Context, Scenario
from bmclab.types import CheckFailed, EventKind, ReadError, State, TransportError

MANAGER_PATH = "/redfish/v1/Managers/bmc"
FIRMWARE_INVENTORY_PATH = "/redfish/v1/UpdateService/FirmwareInventory"
EVENT_LOG_PATH = "/redfish/v1/Systems/system/LogServices/EventLog/Entries"
SYSTEM_PATH = "/redfish/v1/Systems/system"
ACCOUNTS_PATH = "/redfish/v1/AccountService/Accounts"
ACCOUNT_CREATE_TIMEOUT_S = 20.0
READONLY_WATCH_S = 10.0
_IPMI_FW = re.compile(r"Firmware Revision\s*:\s*(\S[^\r\n]*)")


def _get_json(ctx: Context, path: str) -> dict:
    """GET 並要求 200 和 JSON 物件，否則丟 CheckFailed。連不上丟 TransportError。"""
    code, body = ctx.redfish.get(path, REDFISH_TIMEOUT_S)
    if code != 200:
        raise CheckFailed(f"GET {path} 回 HTTP {code}", expected="HTTP 200", actual=f"HTTP {code}")
    if not isinstance(body, dict):
        raise CheckFailed(f"GET {path} 的回應不是 JSON 物件", expected="JSON 物件", actual=repr(body)[:80])
    return body


def _fail_if(problems: list[str], expected: str) -> None:
    if problems:
        raise CheckFailed("；".join(problems), expected=expected, actual="；".join(problems))


# ---------------------------------------------------------------- AC-18

def _run_info(ctx: Context) -> None:
    with ctx.check("info_firmware_version") as c:
        problems: list[str] = []
        redfish_ver = ipmi_ver = ""
        try:
            redfish_ver = str(_get_json(ctx, MANAGER_PATH).get("FirmwareVersion") or "").strip()
            ctx.data.bmc_version_redfish = redfish_ver or None
        except CheckFailed as e:
            problems.append(e.reason)
        else:
            if not redfish_ver:
                problems.append("Redfish Managers/bmc 的 FirmwareVersion 是空值")
        c.evidence(f"Redfish FirmwareVersion={redfish_ver!r}")
        m = _IPMI_FW.search(ctx.ipmi.mc_info())
        ipmi_ver = m.group(1).strip() if m else ""
        ctx.data.bmc_version_ipmi = ipmi_ver or None
        c.evidence(f"IPMI mc info Firmware Revision={ipmi_ver!r}")
        if not ipmi_ver:
            problems.append("IPMI mc info 沒有韌體版本（Firmware Revision 空值或不存在）")
        _fail_if(problems, "Redfish FirmwareVersion 和 IPMI Firmware Revision 都不是空值")

    with ctx.check("info_firmware_inventory") as c:
        members = _get_json(ctx, FIRMWARE_INVENTORY_PATH).get("Members")
        if not isinstance(members, list):
            raise CheckFailed("FirmwareInventory 回應缺少 Members 清單",
                              expected="至少 1 筆", actual="沒有 Members")
        ids = [str(m.get("@odata.id", "?")) if isinstance(m, dict) else "?" for m in members]
        c.evidence(f"FirmwareInventory 共 {len(members)} 筆：{', '.join(ids[:10])}")
        if len(members) < 1:
            raise CheckFailed("FirmwareInventory 是空的", expected="至少 1 筆", actual="0 筆")

    with ctx.check("info_event_logs_readable") as c:
        problems = []
        try:
            sel = ctx.ipmi.sel_entries()
            c.evidence(f"IPMI SEL 讀到 {len(sel)} 筆")
        except ReadError as e:
            problems.append(f"IPMI SEL 讀取失敗：{e}")
        try:
            members = _get_json(ctx, EVENT_LOG_PATH).get("Members")
            if isinstance(members, list):
                c.evidence(f"Redfish EventLog 讀到 {len(members)} 筆")
            else:
                problems.append("Redfish EventLog 回應缺少 Members 清單")
        except CheckFailed as e:
            problems.append(e.reason)
        _fail_if(problems, "IPMI SEL 和 Redfish EventLog 都能讀取（可以是空的）")


INFO = Scenario("info", [
    ("info_firmware_version", "Redfish Managers/bmc 的 FirmwareVersion 和 IPMI mc info 的韌體版本都不是空值，並記進報告環境區", "AC-18"),
    ("info_firmware_inventory", "Redfish FirmwareInventory 至少有 1 筆韌體項目", "AC-18"),
    ("info_event_logs_readable", "IPMI SEL 和 Redfish EventLog 都讀得到（內容可以是空的）", "AC-18"),
], None, _run_info)


# ---------------------------------------------------------------- AC-19

def _run_wrong_password(ctx: Context) -> None:
    wrong = ctx.params.wrong_password
    user = getattr(ctx.redfish, "user", "root")
    baseline: list[str] = []
    # 錯誤密碼之前先用正確密碼查一次，之後才能分辨「被錯誤密碼影響」和「本來就連不上」
    with ctx.label("auth_valid_after_wrong_password"):
        try:
            baseline.append(f"IPMI 正確密碼：{ctx.ipmi.power_status(REDFISH_TIMEOUT_S)}")
            code, _ = ctx.redfish.get(SYSTEM_PATH, REDFISH_TIMEOUT_S)
            baseline.append(f"Redfish 正確密碼：HTTP {code}")
        except (TransportError, ReadError) as e:
            baseline.append(f"錯誤密碼之前的基準查詢失敗：{e}")

    with ctx.check("auth_wrong_password_ipmi") as c:
        accepted = ctx.ipmi.try_password(wrong)   # 只試 1 次
        c.evidence("IPMI 錯誤密碼只試 1 次（ipmitool -v，看 RAKP 2 HMAC is invalid）")
        if accepted:
            raise CheckFailed("IPMI 用錯誤密碼竟然建立了連線",
                              expected="IPMI 建不起連線（RAKP 2 HMAC is invalid）", actual="連線成功")

    with ctx.check("auth_wrong_password_redfish") as c:
        code, _ = ctx.redfish.get(SYSTEM_PATH, REDFISH_TIMEOUT_S, auth=(user, wrong))   # 只試 1 次
        c.evidence(f"Redfish 錯誤密碼只試 1 次，回 HTTP {code}")
        if code != 401:
            raise CheckFailed(f"Redfish 用錯誤密碼回 HTTP {code}", expected="HTTP 401", actual=f"HTTP {code}")

    with ctx.check("auth_valid_after_wrong_password") as c:
        for line in baseline:
            c.evidence(line)
        problems = []
        state = ctx.ipmi.power_status(REDFISH_TIMEOUT_S)
        c.evidence(f"錯誤密碼之後，IPMI 正確密碼：{state}")
        code, _ = ctx.redfish.get(SYSTEM_PATH, REDFISH_TIMEOUT_S)
        c.evidence(f"錯誤密碼之後，Redfish 正確密碼：HTTP {code}")
        if code != 200:
            problems.append(f"Redfish 正確密碼回 HTTP {code}")
        _fail_if(problems, "錯誤密碼嘗試之後，正確密碼的 IPMI 和 Redfish 仍可連線（帳號沒被鎖）")


AUTH_WRONG = Scenario("auth_wrong", [
    ("auth_wrong_password_ipmi", "IPMI 用錯誤密碼只試 1 次，連線被拒（RAKP 2 HMAC is invalid）", "AC-19"),
    ("auth_wrong_password_redfish", "Redfish 用錯誤密碼只試 1 次，回 HTTP 401", "AC-19"),
    ("auth_valid_after_wrong_password", "錯誤密碼嘗試之後，正確密碼的 IPMI 和 Redfish 仍能連線（帳號沒有被鎖）", "AC-19"),
], None, _run_wrong_password)


# ---------------------------------------------------------------- AC-20

def _run_readonly(ctx: Context) -> None:
    user, password = ctx.params.readonly_user, ctx.params.readonly_password
    auth = (user, password)
    reason = ""
    try:
        with ctx.label("auth_readonly_read"):
            code, body = ctx.redfish.post(
                ACCOUNTS_PATH, {"UserName": user, "Password": password, "RoleId": "ReadOnly"},
                ACCOUNT_CREATE_TIMEOUT_S)
        if not 200 <= code < 300:
            reason = f"建立唯讀帳號被拒絕：HTTP {code}"
    except TransportError as e:
        ctx.settle()
        reason = f"建立唯讀帳號沒有回應：{e}"
    if reason:
        for name in ("auth_readonly_read", "auth_readonly_reset_denied"):
            ctx.block(name, reason)
        return

    last = {"code": None}

    def read() -> bool:
        last["code"], _ = ctx.redfish.get(SYSTEM_PATH, REDFISH_TIMEOUT_S, auth=auth)
        return last["code"] == 200

    with ctx.check("auth_readonly_read") as c:
        ctx.wait_read(read, 15, expected="唯讀帳號讀 Systems/system 回 HTTP 200",
                      describe=lambda: f"HTTP {last['code']}")
        c.evidence(f"唯讀帳號 {user} 讀 Systems/system 回 HTTP 200")

    with ctx.check("auth_readonly_reset_denied") as c:
        t0 = ctx.clock.now()
        code, _ = ctx.redfish.post(RESET_PATH, {"ResetType": "ForceOff"}, REDFISH_TIMEOUT_S, auth=auth)
        c.evidence(f"唯讀帳號送 ForceOff，回 HTTP {code}")
        ctx.sleep(READONLY_WATCH_S)
        problems = []
        if code not in (401, 403):
            problems.append(f"唯讀帳號的 ForceOff 回 HTTP {code}，應該被拒（401 或 403）")
        offs = [e for e in ctx.board.events_since(t0) if e.kind == EventKind.POWER_OFF]
        if offs or ctx.board.snapshot().power is not State.On:
            problems.append(f"送出後 {READONLY_WATCH_S:g} 秒內實際電源不是全程 On"
                            f"（模擬器記錄到 {len(offs)} 次 power_off）")
        c.evidence(f"送出後 {READONLY_WATCH_S:g} 秒內，模擬器 power_off 事件 {len(offs)} 次")
        _fail_if(problems, "回 401 或 403，而且之後 10 秒內實際電源全程 On")


AUTH_READONLY = Scenario("auth_readonly", [
    ("auth_readonly_read", "透過 Redfish 建立 ReadOnly 角色帳號，用它讀 Systems/system 回 HTTP 200", "AC-20"),
    ("auth_readonly_reset_denied", "唯讀帳號送 ForceOff 被拒（401 或 403），且之後 10 秒內實際電源（看模擬器事件）全程維持 On", "AC-20"),
], State.On, _run_readonly)

SCENARIOS = [INFO, AUTH_WRONG, AUTH_READONLY]
