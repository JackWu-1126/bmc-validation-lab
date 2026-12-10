"""故障注入：PWROK 掉電（AC-15）、POST 卡住（AC-16）、BMC 自己重開機（AC-17）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional
from urllib.parse import urlsplit

from bmclab import sel as S
from bmclab.framework import CONVERGE_S, REDFISH_TIMEOUT_S, Check, Context, Scenario, View
from bmclab.poller import bmc_na
from bmclab.types import (
    BoardEvent, CheckBlocked, CheckFailed, EventKind, JournalEntry, JournalMark, ReadError,
    Round, SelEntry, State, TransportError,
)

# ---------------------------------------------------------------- AC-15 突然掉電

DROP_POWER_OFF = "fault_pwrok_drop_power_off"
DROP_LOGGED = "fault_pwrok_drop_event_logged"

EVENT_LOG_PATH = "/redfish/v1/Systems/system/LogServices/EventLog/Entries"
EVENT_LOG_MAX_PAGES = 100
LOG_WAIT_S = 15.0       # 掉電後等多久才看有沒有新增
READ_TRIES = 3          # 讀取最多試幾次
READ_RETRY_S = 1.0
JOURNAL_BEFORE = 200    # 多讀基準之前的幾筆（約 10 秒），給基準裡的 SEL 配對
JOURNAL_DELAY_S = 2.0   # SEL 沒配到告警時，等 Journal 寫入再讀一次
MESSAGE_SHOWN = 200     # 證據裡每筆 Journal 最多列幾個字元


def event_log_ids(ctx: Context) -> list[str]:
    """EventLog 全部紀錄的 Id，有 nextLink 就讀到底。內容不完整丟 ReadError。"""
    path, ids = EVENT_LOG_PATH, []
    for _ in range(EVENT_LOG_MAX_PAGES):
        code, body = ctx.redfish.get(path, REDFISH_TIMEOUT_S)
        if code != 200:
            raise ReadError(f"EventLog 回 HTTP {code}")
        members = body.get("Members") if isinstance(body, dict) else None
        if not isinstance(members, list):
            raise ReadError("EventLog 回應缺少 Members")
        for m in members:
            if not isinstance(m, dict) or not isinstance(m.get("Id"), str):
                raise ReadError("EventLog 紀錄缺少 Id")
            ids.append(m["Id"])
        link = body.get("Members@odata.nextLink")
        if not link:
            count = body.get("Members@odata.count")
            if not isinstance(count, int) or len(ids) < count:
                raise ReadError(f"EventLog 筆數不對：讀到 {len(ids)} 筆，回報 {count!r} 筆")
            return ids
        parts = urlsplit(str(link))  # 只取路徑和查詢，不連到別的主機
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        if not path.startswith("/"):
            raise ReadError(f"EventLog nextLink 格式不對：{link!r}")
    raise ReadError("EventLog 超過頁數上限")


def try_read(ctx: Context, read: Callable[[], Any], what: str) -> tuple[Any, str]:
    """讀取，最多試 3 次、間隔 1 秒。回 (值, "")；都失敗回 (None, 原因)。

    自己接住讀取錯誤，不走框架的「指令沒有回應就是失敗」。BMC 失聯照樣丟 BmcLost。
    """
    error: Optional[Exception] = None
    for i in range(READ_TRIES):
        if i:
            ctx.sleep(READ_RETRY_S)
        try:
            return read(), ""
        except (TransportError, ReadError) as e:
            error = e
    return None, f"{what}讀不到（試了 {READ_TRIES} 次）：{error}"


@dataclass
class _Baseline:
    """掉電前的基準。讀不到的是 None。"""
    t: float
    mark: Optional[JournalMark]
    events: Optional[list[str]]
    sel: Optional[list[SelEntry]]
    errors: list[str] = field(default_factory=list)  # 讀不到的原因


def _take_baseline(ctx: Context) -> _Baseline:
    t = ctx.clock.now()
    mark, mark_error = try_read(ctx, ctx.journal.mark, "基準的 Journal 標記")
    events, event_error = try_read(ctx, lambda: event_log_ids(ctx), "基準的 EventLog ")
    sel, sel_error = try_read(ctx, ctx.ipmi.sel_entries, "基準的 SEL ")
    return _Baseline(t, mark, events, sel, [e for e in (mark_error, event_error, sel_error) if e])


def _new_events(base: _Baseline, now: list[str]) -> tuple[Optional[list[str]], str]:
    """掉電後 EventLog 新增的 Id；比對不可靠時回 (None, 原因)。"""
    if set(base.events) - set(now):
        return None, "掉電前的 EventLog 紀錄不見了，無法比對"
    old = set(base.events)
    return [i for i in now if i not in old], ""


def _new_sel(base: _Baseline, now: list[SelEntry],
             last_id: Optional[int]) -> tuple[Optional[list[SelEntry]], str]:
    """到截止點為止新增的 SEL；編號比對不可靠時回 (None, 原因)。"""
    current = {(s.record_id, s.timestamp) for s in now}
    if any((s.record_id, s.timestamp) not in current for s in base.sel):
        return None, "掉電前的 SEL 紀錄不見了，無法比對"
    if last_id is None:  # 截止點時清單是空的，之後才有的都不算
        return [], ""
    ids = [s.record_id for s in now]
    if last_id not in ids:
        return None, "截止點的 SEL 紀錄不見了，無法比對"
    old = {s.record_id for s in base.sel}
    return [s for s in now[:ids.index(last_id) + 1] if s.record_id not in old], ""


def _sel_ids(entries: Optional[list[SelEntry]]) -> str:
    """筆數和編號，連號的併成一段，例如「4 筆，編號 1～3、7」。"""
    if entries is None:
        return "讀不到"
    spans: list[list[int]] = []
    for i in (s.record_id for s in entries):
        if spans and i == spans[-1][1] + 1:
            spans[-1][1] = i
        else:
            spans.append([i, i])
    text = "、".join(str(a) if a == b else f"{a}～{b}" for a, b in spans)
    return f"{len(entries)} 筆" + (f"，編號 {text}" if text else "")


def _event_count(ids: Optional[list[str]]) -> str:
    return "讀不到" if ids is None else f"{len(ids)} 筆"


def _sel_text(s: SelEntry) -> str:
    return (f"SEL 編號 {s.record_id}、時間 {s.timestamp}、sensor {s.sensor_type:#04x}/{s.sensor_num:#04x}、"
            f"事件 {s.event_type:#04x}、資料 {s.data.hex()}")


def _journal_text(e: JournalEntry) -> str:
    return f"Journal {e.id}、時間 {e.created:.3f}、{e.message[:MESSAGE_SHOWN]}"


def _read_journal(ctx: Context, base: _Baseline) -> list[JournalEntry]:
    error = "掉電前的標記沒取到"
    if base.mark is not None:
        entries, error = try_read(
            ctx, lambda: ctx.journal.read_since(base.mark, before=JOURNAL_BEFORE), "Journal ")
        if not error:
            return entries
    raise CheckBlocked(f"SEL 有新增，但讀不到 Journal，無法判斷是不是 CPU 告警（{error}）")


def _sel_has_real_event(ctx: Context, c: Check, base: _Baseline, new: list[SelEntry]) -> bool:
    """新增的 SEL 扣掉 CPU 告警後還有沒有剩，並把對應關係寫進證據。"""
    journal = _read_journal(ctx, base)
    if S.has_real_event(base.sel, new, journal):
        ctx.sleep(JOURNAL_DELAY_S)  # 告警可能還沒寫進 Journal
        journal = _read_journal(ctx, base)
    for s, e in S.match_cpu_alerts(base.sel, new, journal):
        c.evidence(f"扣掉 CPU 告警：{_sel_text(s)} ← {_journal_text(e)}")
    for e in S.broken_alerts(journal):
        c.evidence(f"告警的 JSON 解不開，沒有採計：{_journal_text(e)}")
    return S.has_real_event(base.sel, new, journal)


def _check_logged(ctx: Context, c: Check, base: _Baseline, dropped_at: float) -> None:
    ctx.sleep(max(0.0, dropped_at + LOG_WAIT_S - ctx.clock.now()))
    # 先定截止點：逐筆讀 SEL 要花時間，讀取期間新增的不可以混進來
    last_id, sel_error = None, ""
    if base.sel is None:
        sel_error = "掉電前的 SEL 讀不到"
    else:
        last_id, sel_error = try_read(ctx, ctx.ipmi.sel_last_id, "SEL 截止點")
    c.evidence(f"截止點：掉電後 {ctx.clock.now() - dropped_at:.1f} 秒，最後一筆 SEL 編號 "
               f"{sel_error or ('無（清單是空的）' if last_id is None else last_id)}")
    events: Optional[list[str]] = None
    events_now: Optional[list[str]] = None
    event_error = "掉電前的 EventLog 讀不到"
    if base.events is not None:
        events_now, event_error = try_read(ctx, lambda: event_log_ids(ctx), "EventLog ")
        if not event_error:
            events, event_error = _new_events(base, events_now)
    new: Optional[list[SelEntry]] = None
    sel_now: Optional[list[SelEntry]] = None
    if not sel_error:
        sel_now, sel_error = try_read(ctx, ctx.ipmi.sel_entries, "SEL ")
        if not sel_error:
            new, sel_error = _new_sel(base, sel_now, last_id)
    for text in base.errors:
        c.evidence(text)
    # 前後的清單都列出來，讀報告的人才能自己比對
    c.evidence(f"掉電前的 SEL：{_sel_ids(base.sel)}")
    c.evidence(f"掉電後的 SEL（編號大於截止點的不採計）：{_sel_ids(sel_now)}")
    c.evidence(f"掉電前的 EventLog：{_event_count(base.events)}")
    c.evidence(f"掉電後的 EventLog：{_event_count(events_now)}")
    c.evidence(f"新增的 EventLog：{'、'.join(events) if events else event_error or '無'}")
    for s in new or ():
        c.evidence(f"新增的 {_sel_text(s)}")
    if not new:
        c.evidence(f"新增的 SEL：{sel_error or '無'}")

    if _has(ctx.board.events_since(base.t), EventKind.QEMU_RESET):
        raise CheckBlocked("這段期間 BMC 自己重開過，開機紀錄會混進來，無法判斷")
    if events:
        return
    if new and _sel_has_real_event(ctx, c, base, new):
        return
    errors = [e for e in (sel_error, event_error) if e]
    if errors:
        raise CheckBlocked("；".join(errors))
    reason = f"掉電後 {LOG_WAIT_S:g} 秒內，SEL 和 EventLog 都沒有掉電紀錄"
    if new:
        reason += f"：新增 {len(new)} 筆，全部是 CPU 告警"
    # 唯一會給 finding 的地方：SEL 和 EventLog 都讀完，確認沒有真正的新增
    raise CheckFailed(reason, finding="power_loss_not_logged",
                      expected="SEL 或 EventLog 至少新增一筆，事後才查得到主機曾經掉電", actual="沒有新增")


def run_pwrok(ctx: Context) -> None:
    with ctx.label(DROP_LOGGED):
        base = _take_baseline(ctx)
    with ctx.check(DROP_POWER_OFF):
        ctx.board.drop_pwrok()
        dropped_at = ctx.clock.now()
        ctx.wait_power(State.Off)
    with ctx.check(DROP_LOGGED, start=dropped_at) as c:
        _check_logged(ctx, c, base, dropped_at)


# ---------------------------------------------------------------- AC-16 POST 卡住

HOLD_POWER_ON = "fault_post_hold_power_on"
HOLD_INCOMPLETE = "fault_post_hold_reported_incomplete"
RELEASE_COMPLETE = "fault_post_release_reported_complete"

POST_COMPLETE_TEXT = "power-control: powerStateOn: POST Complete assert event received"
HOLD_S = 8.0       # 三方 On 之後再等多久（正常 POST 只要 3 秒）
RELEASE_S = 15.0


def run_post(ctx: Context) -> None:
    ctx.defer(ctx.board.release_post)
    ctx.board.hold_post()
    error: Optional[Exception] = None   # 基準或卡住期間的 Journal 讀取錯誤
    mark: Optional[JournalMark] = None
    try:
        with ctx.label(HOLD_INCOMPLETE):
            mark = ctx.journal.mark()
    except (TransportError, ReadError) as e:
        error = e

    with ctx.check(HOLD_POWER_ON):
        code, _ = ctx.reset("On")
        if not 200 <= code < 300:
            raise CheckFailed(f"Redfish 開機回 HTTP {code}", expected="2xx", actual=str(code))
        ctx.wait_power(State.On)
    if not ctx.passed(HOLD_POWER_ON):
        ctx.block(HOLD_INCOMPLETE, "主機沒有開機，無法測 POST")
        ctx.block(RELEASE_COMPLETE, "主機沒有開機，無法測 POST")
        return

    def post_complete() -> list[JournalEntry]:
        """這次開機後的 POST 完成紀錄。"""
        return [e for e in ctx.journal.read_since(mark) if POST_COMPLETE_TEXT in e.message]

    held_from = ctx.clock.now()
    ctx.sleep(HOLD_S)
    early: list[JournalEntry] = []
    if error is None:
        try:
            with ctx.label(HOLD_INCOMPLETE):
                early = post_complete()
        except (TransportError, ReadError) as e:
            error = e
    held_to = ctx.clock.now()
    ctx.board.release_post()

    seen = {e.id for e in early}

    def released() -> list[JournalEntry]:
        return [e for e in post_complete() if e.id not in seen]

    with ctx.check(RELEASE_COMPLETE) as c:
        if mark is None:
            raise error
        found = ctx.wait_read(released, RELEASE_S, expected="Journal 新增「POST 完成」紀錄",
                              describe=lambda: "沒有新增")
        c.evidence(_journal_text(found[0]))
    # 放行後沒出現，代表 Journal 分不出兩種狀態，所以這一項最後才判
    with ctx.check(HOLD_INCOMPLETE, start=held_from) as c:
        c.evidence(f"POST 卡住 {held_to - held_from:.1f} 秒")
        if error is not None:
            raise error
        if early:
            c.evidence(_journal_text(early[0]))
            raise CheckFailed("POST 還沒完成，Journal 就出現「POST 完成」紀錄",
                              expected="沒有新增", actual=f"新增 {len(early)} 筆")
        if not ctx.passed(RELEASE_COMPLETE):
            raise CheckFailed("放行後也沒讀到「POST 完成」紀錄，Journal 分不出 POST 有沒有完成")


# ---------------------------------------------------------------- AC-17 BMC 自己重開機

RESET_MAINTAINED = "fault_bmc_reset_power_maintained"
RESET_RECOVERY = "fault_bmc_reset_recovery"

RESET_SEEN_S = 60.0     # 送出指令後多久內要看到 BMC 重置
RECOVER_LIMIT_S = 300.0  # 送出指令後多久內要恢復


def _has(events: Iterable[BoardEvent], kind: EventKind) -> bool:
    return any(e.kind is kind for e in events)


def _guard_end(events: Iterable[BoardEvent]) -> Optional[float]:
    """最後一次重置之後，保護期結束的時間；還沒重置或還沒結束是 None。"""
    reset, end = False, None
    for e in events:
        if e.kind is EventKind.QEMU_RESET:
            reset, end = True, None
        elif e.kind is EventKind.GUARD_END and reset and end is None:
            end = e.t
    return end


def _recovered(v: View) -> Optional[tuple[Round, float]]:
    """(恢復的那一輪, 保護期結束時間)。恢復＝保護期結束後，第一個兩邊都拿得到值的輪次。"""
    end = _guard_end(v.events)
    if end is None:
        return None
    return next(((r, end) for r in v.rounds if r.start >= end and not bmc_na(r)), None)


def _reset_and_recover(ctx: Context, c: Check, sent: float) -> tuple[Round, float]:
    """送 mc reset cold，等到恢復，回傳 (恢復的那一輪, 保護期結束時間)。整段不判失聯。"""
    with ctx.poller.expected_outage():
        try:
            ctx.ipmi.cold_reset()
        except TransportError as e:
            c.evidence(f"mc reset cold 沒有回應（BMC 可能已經在重開，不算失敗）：{e}")
        ctx.wait_until(lambda v: _has(v.events, EventKind.QEMU_RESET),
                       deadline=sent + RESET_SEEN_S, since=sent, expected="BMC 重置",
                       describe=lambda v: "沒有重置事件")
        return ctx.wait_until(_recovered, deadline=sent + RECOVER_LIMIT_S, since=sent,
                              expected="BMC 恢復回應")


def _outage_seconds(ctx: Context, recovered: Round, guard_end: float) -> Optional[float]:
    """斷線前最後一個成功輪次的結束，到恢復輪次的結束。"""
    good = [r for r in ctx.poller.rounds() if r.start < guard_end and not bmc_na(r)]
    return recovered.end - good[-1].end if good else None


def run_bmc_reset(ctx: Context) -> None:
    failure: Optional[Exception] = None
    recovered: Optional[Round] = None
    sent = ctx.clock.now()
    with ctx.check(RESET_MAINTAINED) as c:
        try:
            recovered, guard_end = _reset_and_recover(ctx, c, sent)
            ctx.data.bmc_reset_outage_s = _outage_seconds(ctx, recovered, guard_end)
        except (CheckFailed, ReadError) as e:
            failure = e     # 屬於 RESET_RECOVERY，下面再判
        until = recovered.end if recovered else ctx.clock.now()
        events = [e for e in ctx.board.events_since(sent) if e.t <= until]
        if not _has(events, EventKind.QEMU_RESET):
            raise CheckBlocked("BMC 沒有重開，無法判斷")
        off = next((e for e in events if e.kind is EventKind.POWER_OFF), None)
        if off is not None:
            raise CheckFailed(f"送出指令後 {off.t - sent:.1f} 秒，主機電源關閉（{off.detail}）",
                              expected="電源全程為 On", actual="曾經關閉")
        if recovered is None:
            raise CheckBlocked("BMC 一直沒有恢復，無法確認到恢復為止電源都維持 On")
    with ctx.check(RESET_RECOVERY, start=sent) as c:
        if failure is not None:
            raise failure
        outage = ctx.data.bmc_reset_outage_s
        if outage is not None:
            c.extra["bmc_reset_outage_s"] = outage
            c.evidence(f"BMC 無法連線 {outage:.1f} 秒")
        c.evidence(f"送出指令後 {recovered.end - sent:.1f} 秒恢復回應")
        ctx.wait_power(State.On, deadline=recovered.end + CONVERGE_S)


# ---------------------------------------------------------------- 情境

SCENARIOS = [
    Scenario("fault_pwrok", [
        (DROP_POWER_OFF, "主機突然掉電後 15 秒內，IPMI 和 Redfish 都回報 Off", "AC-15"),
        (DROP_LOGGED, "主機突然掉電後 15 秒內，SEL 或 EventLog 留下紀錄（不算 CPU 告警）", "AC-15"),
    ], State.On, run_pwrok),
    Scenario("fault_post", [
        (HOLD_POWER_ON, "POST 卡住時開機，15 秒內電源為 On", "AC-16"),
        (HOLD_INCOMPLETE, "POST 卡住期間，Journal 沒有「POST 完成」紀錄", "AC-16"),
        (RELEASE_COMPLETE, "POST 放行後 15 秒內，Journal 新增「POST 完成」紀錄", "AC-16"),
    ], State.Off, run_post),
    Scenario("fault_bmc_reset", [
        (RESET_MAINTAINED, "BMC 重開期間，主機電源全程為 On", "AC-17"),
        (RESET_RECOVERY, "BMC 重開後 300 秒內恢復，再 15 秒內三方都是 On", "AC-17"),
    ], State.On, run_bmc_reset),
]
