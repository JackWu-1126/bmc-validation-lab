"""溫度 sensor 測項（AC-29）：只看 Redfish 的溫度 sensor 的 Status.Health。"""
from __future__ import annotations

from typing import Any, Optional

from bmclab.framework import REDFISH_TIMEOUT_S, Context, Scenario, WaitTimeout
from bmclab.types import CheckFailed

SENSOR_PATH = "/redfish/v1/Chassis/ASRock_E3C246D4I/Sensors/temperature_MB"
NORMAL_C = 30.5
WARNING_C = 54.5
CRITICAL_C = 60.5
TOLERANCE_C = 2.0
READY_S = 30.0
SEGMENT_S = 15.0
INTERVAL_S = 0.5

# (測項, 設定的溫度, 預期 Health, 要不要比讀值)
SEGMENTS = [
    ("sensor_temperature_normal", NORMAL_C, "OK", True),
    ("sensor_temperature_warning", WARNING_C, "Warning", False),
    ("sensor_temperature_critical", CRITICAL_C, "Critical", False),
    ("sensor_temperature_recover", NORMAL_C, "OK", False),
]


def _sample(ctx: Context) -> tuple[Optional[str], Any, str]:
    """讀一次 sensor，回傳 (Health, Reading, 描述)。讀不到 Health 時是 None。"""
    code, body = ctx.redfish.get(SENSOR_PATH, REDFISH_TIMEOUT_S)
    if code != 200 or not isinstance(body, dict):
        return None, None, f"HTTP {code}"
    status = body.get("Status")
    health = status.get("Health") if isinstance(status, dict) else None
    reading = body.get("Reading")
    return health, reading, f"Health={health}、Reading={reading}"


def _is_number(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _run(ctx: Context) -> None:
    ctx.defer(lambda: ctx.board.set_temperature(NORMAL_C))   # 先登記設回，再動手；失敗、失聯、Ctrl+C 都會跑

    not_ready = ""
    try:
        with ctx.label(SEGMENTS[0][0]):
            ctx.wait_read(lambda: _sample(ctx)[0] is not None, READY_S, interval=INTERVAL_S,
                          expected="溫度 sensor 可讀（HTTP 200 且有 Status.Health）")
    except WaitTimeout as e:
        not_ready = f"溫度 sensor 讀不到：{e.reason}"

    for name, celsius, want, compare_reading in SEGMENTS:
        if not_ready:
            if name == SEGMENTS[0][0]:
                with ctx.check(name):
                    raise CheckFailed(not_ready, expected="sensor 可讀", actual="讀不到")
            else:
                ctx.block(name, not_ready)
            continue
        last = {"text": "還沒讀到"}
        what = f"Health={want}" + (f"，讀值和 {celsius:g} 度差 {TOLERANCE_C:g} 度以內" if compare_reading else "")

        def good() -> bool:
            health, reading, last["text"] = _sample(ctx)
            if health != want:
                return False
            return not compare_reading or (_is_number(reading) and abs(reading - celsius) <= TOLERANCE_C)

        with ctx.check(name) as c:
            ctx.board.set_temperature(celsius)
            t0 = ctx.clock.now()
            ctx.wait_read(good, SEGMENT_S, interval=INTERVAL_S,
                          expected=f"設成 {celsius:g} 度後 {SEGMENT_S:g} 秒內 {what}",
                          describe=lambda: last["text"])
            c.evidence(f"設成 {celsius:g} 度，{ctx.clock.now() - t0:.1f} 秒後讀到 {last['text']}")


SCENARIO = Scenario("sensor_temperature", [
    ("sensor_temperature_normal", "把模擬溫度設成 30.5 度，Redfish 溫度 sensor 的 Health 為 OK，且讀值和 30.5 差 2 度以內（初始值是 0 度也是 OK，所以要比讀值）", "AC-29"),
    ("sensor_temperature_warning", "把溫度設成 54.5 度（超過 Warning 門檻 54），Health 變成 Warning", "AC-29"),
    ("sensor_temperature_critical", "把溫度設成 60.5 度（超過 Critical 門檻 55），Health 變成 Critical", "AC-29"),
    ("sensor_temperature_recover", "把溫度降回 30.5 度，Health 回到 OK；測完不論結果都會把溫度設回 30.5", "AC-29"),
], None, _run)

SCENARIOS = [SCENARIO]
