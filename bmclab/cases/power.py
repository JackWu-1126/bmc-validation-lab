"""電源操作測項（AC-7～12）。IPMI 和 Redfish 的同一種操作是兩個測項。

「實際電源」一律看主機板模擬器的事件（board events），不看輪詢樣本。
"""
from __future__ import annotations

from typing import Any, Callable, Optional, Sequence

from bmclab.framework import CONVERGE_S, Context, Scenario, WaitTimeout
from bmclab.types import (
    BoardEvent, CheckFailed, CycleStat, EventKind, State, TransportError,
)

CYCLE_OFF_S = 15.0     # PowerCycle：送出後實際電源要在這時間內變 Off
CYCLE_ON_S = 30.0      # 變 Off 之後要在這時間內重新變 On
WHEN_OFF_WATCH_S = 15.0
_IPMI_OK_MARK = "Chassis Power Control:"   # ipmitool 成功時的回應開頭；BMC 拒絕時是別的文字

Sender = Callable[[], None]


# ---------------------------------------------------------------- 送指令

def redfish_sender(ctx: Context, reset_type: str) -> Sender:
    def send() -> None:
        code, _ = ctx.reset(reset_type)
        if not 200 <= code < 300:
            raise CheckFailed(f"Redfish {reset_type} 被拒絕：HTTP {code}",
                              expected="HTTP 2xx", actual=f"HTTP {code}")
    return send


def ipmi_sender(ctx: Context, op: str) -> Sender:
    def send() -> None:
        text = ctx.ipmi.chassis(op)   # BMC 拒絕時只回文字，不丟例外
        if _IPMI_OK_MARK not in text:
            shown = text.strip()[:200]
            raise CheckFailed(f"IPMI chassis power {op} 被 BMC 拒絕：{shown}",
                              expected=f"{_IPMI_OK_MARK}: …", actual=shown)
    return send


def send_timed(ctx: Context, send: Sender) -> tuple[float, float]:
    """送指令，回傳 (送出前時間, 送出完成時間)。事件從前者起算，輪次從後者起算。"""
    t0 = ctx.clock.now()
    send()
    return t0, ctx.clock.now()


def _first(events: Sequence[BoardEvent], kind: EventKind, after: float = float("-inf")) -> Optional[BoardEvent]:
    return next((e for e in events if e.kind == kind and e.t >= after), None)


def _count(events: Sequence[BoardEvent], kind: EventKind) -> int:
    return sum(1 for e in events if e.kind == kind)


# ---------------------------------------------------------------- 簡單轉換（AC-7、8、9）

def _converge_scenario(name: str, title: str, ac: str, start: State, target: State,
                       make_sender: Callable[[Context], Sender], *, post: bool = False) -> Scenario:
    def run(ctx: Context) -> None:
        with ctx.check(name) as c:
            t0, sent = send_timed(ctx, make_sender(ctx))
            deadline = sent + CONVERGE_S
            r = ctx.wait_power(target, deadline=deadline, since=sent)
            c.evidence(f"{r.start - sent:.1f} 秒後三方都是 {target}（IPMI={r.ipmi}、Redfish={r.redfish}、實際電源={r.power}）")
            if post:
                e = ctx.wait_until(lambda v: _first(v.events, EventKind.POST_COMPLETE), deadline=deadline,
                                   since=sent, events_from=t0, expected="模擬器記錄到 BIOS POST 完成",
                                   describe=lambda v: f"POST 完成事件 {_count(v.events, EventKind.POST_COMPLETE)} 次")
                c.evidence(f"模擬器在送出後 {e.t - t0:.1f} 秒記錄到 POST 完成")
    return Scenario(name, [(name, title, ac)], start, run)


# ---------------------------------------------------------------- AC-10

def _restart_scenario(name: str, title: str, make_sender: Callable[[Context], Sender]) -> Scenario:
    def run(ctx: Context) -> None:
        with ctx.check(name) as c:
            t0, sent = send_timed(ctx, make_sender(ctx))
            deadline = sent + CONVERGE_S

            def seen(v: Any) -> Optional[bool]:
                evs = list(v.events)
                idx = max((i for i, e in enumerate(evs) if e.kind == EventKind.RESET_PULSE), default=-1)
                return True if idx >= 0 and _first(evs[idx + 1:], EventKind.POST_COMPLETE) else None

            def describe_events(evs: Sequence[BoardEvent]) -> str:
                return (f"reset_pulse {_count(evs, EventKind.RESET_PULSE)} 次、"
                        f"post_complete {_count(evs, EventKind.POST_COMPLETE)} 次、"
                        f"power_off {_count(evs, EventKind.POWER_OFF)} 次")

            ctx.wait_until(seen, deadline=deadline, since=sent, events_from=t0,
                           expected="模擬器記錄到新的 reset_pulse，之後 BIOS POST 重新完成",
                           describe=lambda v: describe_events(v.events))
            ctx.wait_power(State.On, deadline=deadline, since=sent)
            events = [e for e in ctx.board.events_since(t0) if e.t <= deadline]
            pulses, offs = _count(events, EventKind.RESET_PULSE), _count(events, EventKind.POWER_OFF)
            c.evidence(f"模擬器事件：reset_pulse {pulses} 次、post_complete "
                       f"{_count(events, EventKind.POST_COMPLETE)} 次、power_off {offs} 次")
            problems = []
            if offs:
                problems.append(f"實際電源不是全程 On：模擬器記錄到 {offs} 次 power_off")
            if pulses != 1:
                problems.append(f"reset_pulse 出現 {pulses} 次，預期剛好 1 次")
            if problems:
                raise CheckFailed("；".join(problems), expected="實際電源全程 On、剛好 1 次 reset_pulse、之後 POST 完成",
                                  actual=describe_events(events))
    return Scenario(name, [(name, title, "AC-10")], State.On, run)


# ---------------------------------------------------------------- AC-11、21：PowerCycle 一次

def power_cycle_once(ctx: Context, send: Sender, index: int = 1) -> CycleStat:
    """送一次 PowerCycle 並分三段判定：15 秒內實際電源變 Off → 30 秒內重新 On → 15 秒內三方 On。

    任何一段超時都不丟例外，回傳 ok=False 的 CycleStat，reason 寫出卡在哪一段。
    BmcLost、BoardLost 照一般規則往外丟。
    """
    t0 = ctx.clock.now()

    def fail(reason: str, off_s: Optional[float] = None, on_s: Optional[float] = None) -> CycleStat:
        return CycleStat(index, False, off_s, on_s, None, ctx.clock.now() - t0, reason)

    try:
        send()
    except CheckFailed as e:
        return fail(e.reason)
    except TransportError as e:
        ctx.settle()   # 失聯會丟 BmcLost
        return fail(f"指令沒有回應：{e}")
    sent = ctx.clock.now()

    try:
        off = ctx.wait_until(lambda v: _first(v.events, EventKind.POWER_OFF), CYCLE_OFF_S, since=sent,
                             events_from=t0, expected=f"{CYCLE_OFF_S:g} 秒內實際電源變 Off")
    except WaitTimeout:
        return fail(f"卡在第 1 段（斷電）：送出後 {CYCLE_OFF_S:g} 秒內實際電源沒有變 Off")
    off_s = off.t - t0

    try:
        on = ctx.wait_until(lambda v: _first(v.events, EventKind.POWER_ON, off.t), deadline=off.t + CYCLE_ON_S,
                            since=sent, events_from=t0, expected=f"變 Off 後 {CYCLE_ON_S:g} 秒內實際電源重新 On")
    except WaitTimeout:
        return fail(f"卡在第 2 段（重新通電）：實際電源變 Off 後 {CYCLE_ON_S:g} 秒內沒有重新變 On", off_s)
    on_s = on.t - off.t

    try:
        r = ctx.wait_power(State.On, deadline=on.t + CONVERGE_S, since=off.t)
    except WaitTimeout as e:
        return fail(f"卡在第 3 段（收斂）：實際電源重新 On 後 {CONVERGE_S:g} 秒內三方沒有都回 On：{e.actual}",
                    off_s, on_s)
    return CycleStat(index, True, off_s, on_s, max(0.0, r.end - on.t), r.end - t0, "")


CYCLE_EXPECTED = (f"實際電源 {CYCLE_OFF_S:g} 秒內變 Off、變 Off 後 {CYCLE_ON_S:g} 秒內重新 On、"
                  f"之後 {CONVERGE_S:g} 秒內三方都是 On")


def cycle_summary(s: CycleStat) -> str:
    return (f"Off {s.off_s:.1f} 秒、On {s.on_s:.1f} 秒、收斂 {s.converge_s:.1f} 秒，"
            f"整次 {s.total_s:.1f} 秒")


def _cycle_scenario(name: str, title: str, make_sender: Callable[[Context], Sender]) -> Scenario:
    def run(ctx: Context) -> None:
        with ctx.check(name) as c:
            c.expected = CYCLE_EXPECTED
            s = power_cycle_once(ctx, make_sender(ctx))
            if not s.ok:
                raise CheckFailed(s.reason, expected=CYCLE_EXPECTED, actual=s.reason)
            c.evidence(cycle_summary(s))
    return Scenario(name, [(name, title, "AC-11")], State.On, run)


# ---------------------------------------------------------------- AC-12：觀察

def _run_cycle_when_off(ctx: Context) -> None:
    name = "power_cycle_when_off_redfish"
    t0 = ctx.clock.now()
    try:
        code, _ = ctx.reset("PowerCycle")
    except TransportError as e:
        ctx.settle()
        ctx.observe(name, f"Redfish PowerCycle 沒有回應：{e}", start=t0)
        return
    sent = ctx.clock.now()
    ctx.sleep(WHEN_OFF_WATCH_S)
    rounds = [r for r in ctx.poller.rounds_since(sent) if r.start <= sent + WHEN_OFF_WATCH_S]
    segments: list[str] = []
    prev = None
    for r in rounds:
        key = (r.ipmi, r.redfish, r.power)
        if key != prev:
            segments.append(f"+{r.start - sent:.1f}s：IPMI={r.ipmi}、Redfish={r.redfish}、實際電源={r.power}")
            prev = key
    events = [e for e in ctx.board.events_since(t0) if e.t <= sent + WHEN_OFF_WATCH_S]
    ons, offs = _count(events, EventKind.POWER_ON), _count(events, EventKind.POWER_OFF)
    final = rounds[-1] if rounds else None
    final_text = (f"最後一輪 IPMI={final.ipmi}、Redfish={final.redfish}、實際電源={final.power}"
                  if final else "沒有任何一輪查詢")
    text = (f"主機關著時送 Redfish PowerCycle：HTTP {code}；之後 {WHEN_OFF_WATCH_S:g} 秒內{final_text}；"
            f"模擬器 power_on {ons} 次、power_off {offs} 次，"
            f"{'主機有被開機' if ons else '主機維持 Off，BMC 沒有動作'}")
    ctx.observe(name, text, start=t0, evidence=[f"HTTP {code}", *segments],
                extra={"http_code": code, "power_on_events": ons})


# ---------------------------------------------------------------- 情境

SCENARIOS = [
    _converge_scenario("power_on_redfish", "主機關著時送 Redfish On：三方 15 秒內都是 On，且模擬器記錄到 BIOS POST 完成",
                       "AC-7", State.Off, State.On, lambda c: redfish_sender(c, "On"), post=True),
    _converge_scenario("power_on_ipmi", "主機關著時送 IPMI chassis power on：三方 15 秒內都是 On，且模擬器記錄到 BIOS POST 完成",
                       "AC-7", State.Off, State.On, lambda c: ipmi_sender(c, "on"), post=True),
    _converge_scenario("power_graceful_shutdown_redfish", "主機開著時送 Redfish GracefulShutdown：三方 15 秒內都變成 Off",
                       "AC-8", State.On, State.Off, lambda c: redfish_sender(c, "GracefulShutdown")),
    _converge_scenario("power_soft_ipmi", "主機開著時送 IPMI chassis power soft：三方 15 秒內都變成 Off",
                       "AC-8", State.On, State.Off, lambda c: ipmi_sender(c, "soft")),
    _converge_scenario("power_force_off_redfish", "主機開著時送 Redfish ForceOff：三方 15 秒內都變成 Off",
                       "AC-9", State.On, State.Off, lambda c: redfish_sender(c, "ForceOff")),
    _converge_scenario("power_off_ipmi", "主機開著時送 IPMI chassis power off：三方 15 秒內都變成 Off",
                       "AC-9", State.On, State.Off, lambda c: ipmi_sender(c, "off")),
    _restart_scenario("power_force_restart_redfish",
                      "主機開著時送 Redfish ForceRestart：實際電源全程 On（看模擬器事件）、剛好 1 次新的 reset_pulse、之後 POST 重新完成、IPMI 和 Redfish 都回報 On",
                      lambda c: redfish_sender(c, "ForceRestart")),
    _restart_scenario("power_reset_ipmi",
                      "主機開著時送 IPMI chassis power reset：實際電源全程 On（看模擬器事件）、剛好 1 次新的 reset_pulse、之後 POST 重新完成、IPMI 和 Redfish 都回報 On",
                      lambda c: ipmi_sender(c, "reset")),
    _cycle_scenario("power_cycle_redfish",
                    "主機開著時送 Redfish PowerCycle：實際電源 15 秒內變 Off、30 秒內重新 On、之後 15 秒內三方都是 On，超時會寫出卡在哪一段",
                    lambda c: redfish_sender(c, "PowerCycle")),
    _cycle_scenario("power_cycle_ipmi",
                    "主機開著時送 IPMI chassis power cycle：實際電源 15 秒內變 Off、30 秒內重新 On、之後 15 秒內三方都是 On，超時會寫出卡在哪一段",
                    lambda c: ipmi_sender(c, "cycle")),
    Scenario("power_cycle_when_off_redfish", [(
        "power_cycle_when_off_redfish",
        "觀察：主機關著時送 Redfish PowerCycle，記錄 HTTP 回應碼和之後 15 秒內的三方狀態（實測回 204 但主機維持 Off），不判對錯",
        "AC-12")], State.Off, _run_cycle_when_off),
]
