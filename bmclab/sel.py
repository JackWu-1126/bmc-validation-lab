"""AC-15 的 CPU 告警扣除。全部是純函式。

BMC 的 health-monitor 在 CPU 使用率跨過門檻時也會寫 SEL，內容是通用格式，從 IPMI 分不出來。
Redfish Journal 裡每筆告警都有一行 OPENBMC_MESSAGE_ID，用它把這些 SEL 認出來扣掉。
"""
from __future__ import annotations

import json
import math
from typing import Any, Iterable, Optional, Sequence

from bmclab.types import JournalEntry, SelEntry

ALERT_PREFIX = "health-monitor: OPENBMC_MESSAGE_ID="
THRESHOLD_KEY = "xyz.openbmc_project.Metric.Threshold."
CPU_METRIC = "/xyz/openbmc_project/metric/bmc/cpu/"
TOLERANCE_S = 1  # SEL 和 Journal 取整秒後最多差幾秒


def _alert_json(entry: JournalEntry) -> Optional[Any]:
    """告警那一行後面的 JSON。不是告警行回 None；解不開丟 ValueError。"""
    if not entry.message.startswith(ALERT_PREFIX):
        return None
    return json.loads(entry.message[len(ALERT_PREFIX):])


def is_cpu_alert(entry: JournalEntry) -> bool:
    try:
        body = _alert_json(entry)
    except ValueError:
        return False
    if not isinstance(body, dict):
        return False
    return any(key.startswith(THRESHOLD_KEY) and isinstance(value, dict)
               and str(value.get("METRIC_NAME", "")).startswith(CPU_METRIC)
               for key, value in body.items())


def broken_alerts(journal: Iterable[JournalEntry]) -> list[JournalEntry]:
    """開頭是告警、但 JSON 解不開的紀錄。不算 CPU 告警，要寫進證據。"""
    out = []
    for entry in journal:
        try:
            _alert_json(entry)
        except ValueError:
            out.append(entry)
    return out


def is_generic(sel: SelEntry) -> bool:
    """內容是通用格式的 SEL 才可以扣。"""
    return (sel.sensor_type, sel.sensor_num, sel.event_type, sel.data) == (
        0x12, 0x01, 0x6f, b"\x02\x00\x00")


def _pair(sels: Iterable[SelEntry], alerts: list[JournalEntry]) -> list[tuple[SelEntry, JournalEntry]]:
    """一對一：先配同一秒的，再配差 1 秒的。配掉的告警從 alerts 移除。

    兩邊都照時間排序，所以結果和輸入順序無關。
    """
    left = sorted((s for s in sels if is_generic(s)), key=lambda s: (s.timestamp, s.record_id))
    pairs = []
    for diff in range(TOLERANCE_S + 1):
        for sel in list(left):
            for alert in alerts:
                if abs(math.floor(alert.created) - sel.timestamp) == diff:
                    pairs.append((sel, alert))
                    left.remove(sel)
                    alerts.remove(alert)
                    break
    return pairs


def match_cpu_alerts(baseline: Sequence[SelEntry], new: Sequence[SelEntry],
                     journal: Iterable[JournalEntry]) -> list[tuple[SelEntry, JournalEntry]]:
    """回傳要扣掉的新 SEL，和各自對應的 Journal 紀錄。

    journal 要包含基準之前的一段紀錄：舊告警先配給基準裡自己的 SEL，不會拿去扣新的。
    """
    alerts = sorted((e for e in journal if is_cpu_alert(e)), key=lambda e: e.created)
    _pair(baseline, alerts)
    return _pair(new, alerts)


def has_real_event(baseline: Sequence[SelEntry], new: Sequence[SelEntry],
                   journal: Sequence[JournalEntry]) -> bool:
    """扣掉 CPU 告警之後，還有沒有新增的 SEL。"""
    deducted = match_cpu_alerts(baseline, new, journal)
    return len(new) > len(deducted)
