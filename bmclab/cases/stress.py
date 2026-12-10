"""壓力回歸（AC-21）：連續做 N 次 Redfish PowerCycle，每次判定同 AC-11。"""
from __future__ import annotations

from bmclab.cases.power import CYCLE_EXPECTED, power_cycle_once, redfish_sender
from bmclab.framework import Context, Scenario
from bmclab.types import CheckBlocked, CheckFailed, State

NAME = "stress_power_cycle"


def _run(ctx: Context) -> None:
    n = ctx.params.cycles
    with ctx.check(NAME) as c:
        c.expected = f"{n} 次 Redfish PowerCycle 都成功（每次：{CYCLE_EXPECTED}）"
        send = redfish_sender(ctx, "PowerCycle")
        failed: list[str] = []
        done = 0
        stopped = ""
        spans: dict[int, tuple[float, float]] = {}
        c.extra["cycle_spans"] = spans   # {第幾次: (開始, 結束)}，monotonic 秒，失敗的循環也有，報告畫逐輪圖用
        for i in range(1, n + 1):
            t_start = ctx.clock.now()
            try:
                stat = power_cycle_once(ctx, send, i)
            finally:
                spans[i] = (t_start, ctx.clock.now())
            ctx.data.cycles.append(stat)
            done = i
            if stat.ok:
                continue
            failed.append(f"第 {i} 次：{stat.reason}")
            c.evidence(f"第 {i} 次失敗：{stat.reason}")
            try:
                ctx.ensure_power(State.On)   # 帶回 On 再繼續下一次
            except CheckBlocked as e:
                stopped = f"第 {i} 次失敗後帶不回 On，中止，剩下 {n - i} 次沒有執行：{e.reason}"
                break
        stats = [s for s in ctx.data.cycles[-done:] if s.ok] if done else []
        okn = len(stats)
        c.extra.update({"cycles": n, "ok": okn, "ran": done})
        if stats:
            totals = [s.total_s for s in stats]
            c.evidence(f"成功 {okn}/{n} 次；每次耗時最短 {min(totals):.1f}、平均 "
                       f"{sum(totals) / len(totals):.1f}、最長 {max(totals):.1f} 秒")
        else:
            c.evidence(f"成功 0/{n} 次")
        if failed or stopped:
            reason = f"{n} 次循環中成功 {okn} 次，失敗 {len(failed)} 次。" + "；".join(failed)
            if stopped:
                reason += "。" + stopped
            raise CheckFailed(reason, expected=c.expected, actual=f"成功 {okn}/{n} 次")


SCENARIO = Scenario(NAME, [(
    NAME, "連續做 N 次（預設 5 次）Redfish PowerCycle，每次判定同 AC-11；某次失敗後把主機帶回 On 繼續，統計成功次數和每次耗時",
    "AC-21")], State.On, _run)

SCENARIOS = [SCENARIO]
