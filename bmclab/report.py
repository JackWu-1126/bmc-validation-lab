"""報告產生：report.html、junit.xml、logs/board.log、commands.jsonl、timeline.csv。

唯一輸入是 types.RunReport；入口是 write_report(report, out_dir)。
- 只用標準函式庫。HTML 用字串樣板加 html.escape，圖是內嵌 SVG（不寫 xmlns）。
- 先遮蔽、後跳脫：RunReport 裡的文字在產生時就已遮蔽，這裡只負責跳脫與控制字元處理。
- 檔案內不得出現外部 src／href／url(／@import：使用者文字經過 _esc，這些字樣會被改寫成數字實體。
- 牆上時間 = wall_start + (t - mono_start)。
"""
from __future__ import annotations

import bisect
import csv
import html
import io
import json
import math
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .types import (BoardEvent, CommandRecord, CycleStat, Outcome, Round, RunReport, State,
                    Status, TestResult, Window, WindowKind)
from .clients import RESPONSE_LOG_LIMIT
from .poller import classify_round

__all__ = ["write_report", "render_html", "render_junit", "render_timeline_csv",
           "render_board_log", "render_commands_jsonl"]

# ---------------------------------------------------------------- 常數

BUCKET_THRESHOLD = 2000   # 超過這麼多輪就縮減
MAX_CELLS = 1000          # 縮減後最多幾格
TABLE_LIMIT = 30          # 表格超過幾列就截斷
TABLE_HEAD = 15           # 截斷時保留前幾列
TABLE_TAIL = 15           # 截斷時保留後幾列
SLOWEST_N = 10
ROUND_CAP_S = 0.9         # 一輪查詢的硬上限
CELL_MAX_CHARS = 600      # 表格儲存格最長字元數
CYCLE_DETAIL_FAILED_MAX = 10

FILES = ("report.html", "junit.xml", "logs/board.log", "commands.jsonl", "timeline.csv")

STATUS_LABEL = {
    Status.PASS: ("✓", "pass", "通過"),
    Status.FAIL: ("✗", "fail", "失敗"),
    Status.KNOWN: ("◆", "known", "已知發現"),
    Status.BLOCKED: ("⏸", "blocked", "無法執行"),
    Status.OBSERVE: ("◎", "observe", "觀察"),
}

# ---------------------------------------------------------------- 文字處理

_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff￾￿]")
_NEUTRAL_SRC = re.compile(r"(?i)(src|href)(\s*)=")
_NEUTRAL_URL = re.compile(r"(?i)url(\s*)\(")
_NEUTRAL_IMPORT = re.compile(r"(?i)@import")


def _clean(s: Any) -> str:
    """XML 1.0 不允許的字元（\\t \\n \\r 以外的控制字元、落單代理字元、U+FFFE／FFFF）換成 ?。"""
    return _XML_BAD.sub("?", str(s))


def _esc(s: Any) -> str:
    """先清控制字元，再 HTML 跳脫，最後把會被誤認成外部資源的字樣改寫成數字實體（顯示結果不變）。"""
    t = html.escape(_clean(s), quote=True)
    t = _NEUTRAL_SRC.sub(r"\1\2&#61;", t)
    t = _NEUTRAL_URL.sub(r"url\1&#40;", t)
    t = _NEUTRAL_IMPORT.sub("&#64;import", t)
    return t


def _clip(s: Any, n: int = CELL_MAX_CHARS) -> str:
    s = str(s)
    if len(s) <= n:
        return s
    return s[:n] + f"…（省略 {len(s) - n} 字元）"


def _status(r: TestResult) -> Status:
    return Status(r.status)


def _utc(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=timezone.utc)


# ---------------------------------------------------------------- 計算輔助

class _Ctx:
    """一次報告用到的換算與索引。"""

    def __init__(self, rep: RunReport) -> None:
        self.rep = rep
        self.rounds = sorted(rep.rounds, key=lambda r: (r.start, r.seq))
        self.round_starts = [r.start for r in self.rounds]
        self.results = list(rep.results)
        self._by_start = sorted(self.results, key=lambda r: r.start)
        self._starts = [r.start for r in self._by_start]
        self.windows = sorted(rep.windows, key=lambda w: w.start)
        self.counts = {s: 0 for s in Status}
        for r in self.results:
            self.counts[_status(r)] += 1
        self.win_by_test = {id(r): self._windows_of(r) for r in self.results}
        self.mismatch_tests = sum(
            1 for r in self.results
            if any(w.kind is WindowKind.MISMATCH for w in self.win_by_test[id(r)]))

    def wall(self, t: float) -> float:
        return self.rep.wall_start + (t - self.rep.mono_start)

    def rel(self, t: float) -> float:
        return t - self.rep.mono_start

    def rel_s(self, t: float) -> str:
        return f"+{self.rel(t):.1f}s"

    def clock(self, t: float) -> str:
        return _utc(self.wall(t)).astimezone().strftime("%H:%M:%S")

    def iso(self, t: float) -> str:
        return _utc(self.wall(t)).isoformat(timespec="milliseconds")

    def _windows_of(self, r: TestResult) -> list[Window]:
        if r.end <= r.start:
            return []
        out = []
        for w in self.windows:
            if w.start >= r.end or w.end <= r.start:
                continue
            # 跨測項的時間窗切開，只留這個測項期間的輪次
            samples = [s for s in w.samples if r.start <= s.start < r.end]
            if w.samples and not samples:
                continue
            kind = w.kind
            if samples:
                kinds = {classify_round(s) for s in samples}
                kind = WindowKind.MISMATCH if WindowKind.MISMATCH in kinds else WindowKind.NO_DATA
            out.append(Window(kind, max(w.start, r.start), min(w.end, r.end), tuple(samples)))
        return out

    def test_at(self, t: float) -> str:
        i = bisect.bisect_right(self._starts, t) - 1
        for k in range(i, max(i - 3, -1), -1):
            r = self._by_start[k]
            if t <= r.end + 1e-9:
                return r.name
        return ""

    def rounds_in(self, a: float, b: float) -> list[Round]:
        lo = bisect.bisect_left(self.round_starts, a)
        hi = bisect.bisect_right(self.round_starts, b)
        return self.rounds[lo:hi]


def _percentile(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    k = min(len(sorted_vals) - 1, max(0, math.ceil(p * len(sorted_vals)) - 1))
    return sorted_vals[k]


def _stats(rounds: list[Round]) -> Optional[dict[str, float]]:
    if not rounds:
        return None
    d = sorted(r.duration for r in rounds)
    return {"n": len(d), "min": d[0], "median": _percentile(d, 0.5),
            "p95": _percentile(d, 0.95), "max": d[-1]}


def _has_na(r: Round) -> bool:
    return State.NA in (r.ipmi, r.redfish, r.power, r.pwrok)


def _fmt_s(x: Optional[float], digits: int = 1) -> str:
    return "—" if x is None else f"{x:.{digits}f}s"


# ---------------------------------------------------------------- 樣式

_CSS = """
:root{color-scheme:light dark;--bg:#fff;--fg:#191919;--mut:#5c5c5c;--line:#d9dce1;--card:#f6f7f9;
--on:#1a6bc9;--on-t:#fff;--off:#5f6b7a;--off-t:#fff;--tr:#f2a600;--tr-t:#191919;
--bar:#257de0;--na:#e8590c;--cap:#c92a2a;--bad:#ec4647;--nodata:#8c939c;--grid:#e3e5e9;
--ok-fg:#0b6b1d;--ok-bg:#e3f4e6;--fail-fg:#b3261e;--fail-bg:#fde8e7;--kf-fg:#7a4f00;--kf-bg:#fdf0d0;
--blk-fg:#444;--blk-bg:#e8eaed;--obs-fg:#1a5fb0;--obs-bg:#e3eefb}
@media (prefers-color-scheme:dark){:root{--bg:#14161a;--fg:#ececec;--mut:#a3a8b0;--line:#363b44;--card:#1d2026;
--on:#338ced;--on-t:#0d1117;--off:#a3adb8;--off-t:#0d1117;--tr:#d28e05;--tr-t:#0d1117;
--bar:#338ced;--na:#f4793a;--cap:#ff8787;--bad:#eb6263;--nodata:#8c939c;--grid:#2b2f37;
--ok-fg:#7fd68e;--ok-bg:#16301c;--fail-fg:#ff9c96;--fail-bg:#3a1b19;--kf-fg:#f3c76a;--kf-bg:#3a2d0c;
--blk-fg:#c4c8ce;--blk-bg:#2a2e35;--obs-fg:#8cbcf5;--obs-bg:#172a42}}
@media print{:root{--bg:#fff;--fg:#191919;--mut:#555;--line:#c8ccd2;--card:#f6f7f9;
--on:#1a6bc9;--on-t:#fff;--off:#5f6b7a;--off-t:#fff;--tr:#f2a600;--tr-t:#191919;
--bar:#257de0;--na:#e8590c;--cap:#c92a2a;--bad:#ec4647;--nodata:#8c939c;--grid:#e3e5e9;
--ok-fg:#0b6b1d;--ok-bg:#e3f4e6;--fail-fg:#b3261e;--fail-bg:#fde8e7;--kf-fg:#7a4f00;--kf-bg:#fdf0d0;
--blk-fg:#444;--blk-bg:#e8eaed;--obs-fg:#1a5fb0;--obs-bg:#e3eefb}
details{break-inside:avoid}.card,.tile{break-inside:avoid}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.6 "Segoe UI","Microsoft JhengHei","Noto Sans TC","PingFang TC",system-ui,sans-serif}
main{max-width:1080px;margin:0 auto;padding:24px 20px 64px}
h1{font-size:26px;margin:0 0 4px}
h2{font-size:20px;margin:40px 0 12px;padding-bottom:6px;border-bottom:2px solid var(--line)}
h3{font-size:16px;margin:20px 0 8px}
p{margin:6px 0}
.mut{color:var(--mut)}
.small{font-size:13px}
code,pre,.mono{font-family:Consolas,"Cascadia Mono","SFMono-Regular",monospace;font-size:13px}
pre{background:var(--card);border:1px solid var(--line);border-radius:6px;padding:8px 10px;margin:6px 0;white-space:pre-wrap;word-break:break-word}
.hero{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px 18px;margin:16px 0}
.hero .verdict{font-size:18px;font-weight:600;margin:0 0 6px}
.banner{border-radius:8px;padding:10px 14px;margin:12px 0;font-weight:600}
.banner.warn{background:var(--kf-bg);color:var(--kf-fg)}
.banner.bad{background:var(--fail-bg);color:var(--fail-fg)}
.tiles{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:14px 0}
.tile{border:1px solid var(--line);border-radius:8px;padding:10px 12px;background:var(--bg)}
.tile .n{font-size:28px;font-weight:700;line-height:1.1}
.tile .l{font-size:13px;color:var(--mut)}
.nw{white-space:nowrap}
.badge{display:inline-block;border-radius:999px;padding:1px 10px;font-size:13px;font-weight:600;white-space:nowrap}
.b-pass{background:var(--ok-bg);color:var(--ok-fg)}.b-fail{background:var(--fail-bg);color:var(--fail-fg)}
.b-known{background:var(--kf-bg);color:var(--kf-fg)}.b-blocked{background:var(--blk-bg);color:var(--blk-fg)}
.b-observe{background:var(--obs-bg);color:var(--obs-fg)}
table{border-collapse:collapse;width:100%;margin:8px 0;font-size:13.5px}
th,td{border-bottom:1px solid var(--line);padding:5px 8px;text-align:left;vertical-align:top}
th{background:var(--card);font-weight:600;white-space:nowrap}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
tr.omit td{color:var(--mut);text-align:center;font-style:italic;background:var(--card)}
.kv{display:grid;grid-template-columns:max-content 1fr;gap:4px 16px;margin:6px 0}
.kv dt{color:var(--mut)}.kv dd{margin:0;word-break:break-word}
.card{border:1px solid var(--line);border-left:5px solid var(--fail-fg);border-radius:8px;padding:10px 14px;margin:12px 0;background:var(--bg)}
.card.known{border-left-color:var(--kf-fg)}
.card h3{margin:0 0 6px}
details.test{border:1px solid var(--line);border-radius:8px;margin:10px 0;background:var(--bg)}
details.test>summary{cursor:pointer;padding:8px 12px;display:flex;gap:10px;align-items:baseline;flex-wrap:wrap;background:var(--card);border-radius:8px}
details.test[open]>summary{border-bottom:1px solid var(--line);border-radius:8px 8px 0 0}
details.test>div{padding:4px 14px 12px}
.chart svg{width:100%;height:auto;display:block}
.legend{display:flex;flex-wrap:wrap;gap:6px 16px;font-size:12.5px;color:var(--mut);margin:4px 0 8px}
.legend i{display:inline-block;width:14px;height:10px;border-radius:2px;margin-right:5px;vertical-align:baseline}
svg text{font:11px "Segoe UI","Microsoft JhengHei","Noto Sans TC",system-ui,sans-serif;fill:var(--mut)}
svg .lane{font-size:12px;fill:var(--fg)}
.s-on{fill:var(--on)}.s-off{fill:var(--off)}.s-transition{fill:var(--tr)}
.s-na{fill:var(--bg);stroke:var(--mut);stroke-width:1;stroke-dasharray:3 2}
svg text.t-on{fill:var(--on-t)}svg text.t-off{fill:var(--off-t)}svg text.t-transition{fill:var(--tr-t)}svg text.t-na{fill:var(--mut)}
.w-mismatch{fill:var(--bad)}.w-no_data{fill:var(--nodata)}
.ov-mismatch{fill:var(--bad);fill-opacity:.16;stroke:var(--bad);stroke-width:1;stroke-dasharray:4 3}
.ov-no_data{fill:var(--nodata);fill-opacity:.16;stroke:var(--nodata);stroke-width:1;stroke-dasharray:4 3}
.grid{stroke:var(--grid);stroke-width:1}
.axis{stroke:var(--mut);stroke-width:1}
.cap{stroke:var(--cap);stroke-width:1.2;stroke-dasharray:6 4}
svg text.caplabel{fill:var(--cap);font-weight:600}
.bar{stroke:var(--bar)}.bar-na{stroke:var(--na)}
.rng{fill:var(--bar);fill-opacity:.45}.rng-na{fill:var(--na);fill-opacity:.55}
.med{stroke:var(--bar);stroke-width:2}.med-na{stroke:var(--na);stroke-width:2}
"""

# ---------------------------------------------------------------- SVG 圖

_W = 960
_LEFT = 96
_RIGHT = 16
_PW = _W - _LEFT - _RIGHT
_LANES = (("IPMI", "ipmi"), ("Redfish", "redfish"), ("實際電源", "power"), ("PWROK", "pwrok"))
_STATE_ZH = {State.On: "On", State.Off: "Off", State.Transition: "Transition", State.NA: "NA"}


def _ticks(span: float, rel_a: float) -> tuple[float, list[float]]:
    steps = [0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 1800, 3600, 7200, 14400]
    step = steps[-1]
    for s in steps:
        if span / s <= 8:
            step = s
            break
    first = math.ceil(rel_a / step) * step
    out = []
    v = first
    while v <= rel_a + span + 1e-9 and len(out) < 20:
        out.append(v)
        v += step
    return step, out


def _tick_label(rel: float, step: float) -> str:
    if rel >= 3600:
        return f"{int(rel // 3600)}:{int(rel % 3600 // 60):02d}:{int(rel % 60):02d}"
    if step >= 60:
        return f"{int(rel // 60)}:{int(rel % 60):02d}"
    return f"{rel:g}s"


def _round_title(c: _Ctx, r: Round) -> str:
    def v(key: str, state: State) -> str:
        raw = r.raw.get(key, "")
        return f"{state}" if not raw or raw == str(state) else f"{state}（{raw}）"
    return (f"第 {r.seq} 輪｜開始 {c.rel_s(r.start)}｜結束 {c.rel_s(r.end)}｜耗時 {r.duration:.3f}s"
            f"｜IPMI={v('ipmi', r.ipmi)}｜Redfish={v('redfish', r.redfish)}"
            f"｜實際電源={v('power', r.power)}｜PWROK={v('pwrok', r.pwrok)}")


def _axis(c: _Ctx, xa: float, xb: float, y: float, x_of) -> str:
    span = max(xb - xa, 1e-6)
    step, ticks = _ticks(span, c.rel(xa))
    out = [f'<line class="axis" x1="{_LEFT}" y1="{y}" x2="{_LEFT + _PW}" y2="{y}"/>']
    for rel in ticks:
        x = x_of(rel + c.rep.mono_start)
        out.append(f'<line class="axis" x1="{x:.1f}" y1="{y}" x2="{x:.1f}" y2="{y + 4}"/>')
        out.append(f'<text x="{x:.1f}" y="{y + 16}" text-anchor="middle">{_esc(_tick_label(rel, step))}</text>')
    out.append(f'<text x="{_LEFT + _PW}" y="{y + 30}" text-anchor="end">距執行開始的時間</text>')
    return "".join(out)


def _state_chart(c: _Ctx, rounds: list[Round], windows: list[Window], xa: float, xb: float) -> str:
    span = max(xb - xa, 1e-6)

    def x_of(t: float) -> float:
        return _LEFT + (min(max(t, xa), xb) - xa) / span * _PW

    lane_h, gap, top = 20, 8, 4
    win_y = top + len(_LANES) * (lane_h + gap)
    axis_y = win_y + 18 + 8
    height = axis_y + 38
    out = [f'<svg viewBox="0 0 {_W} {height}" role="img" aria-label="三方電源狀態時間軸">']
    out.append(f'<title>三方電源狀態時間軸（IPMI、Redfish、實際電源、PWROK）</title>')
    for li, (label, key) in enumerate(_LANES):
        y = top + li * (lane_h + gap)
        out.append(f'<text class="lane" x="{_LEFT - 8}" y="{y + 14}" text-anchor="end">{_esc(label)}</text>')
        i = 0
        n = len(rounds)
        while i < n:
            st = getattr(rounds[i], key)
            j = i
            while j + 1 < n and getattr(rounds[j + 1], key) == st:
                j += 1
            a = rounds[i].start
            b = rounds[j + 1].start if j + 1 < n else rounds[j].end
            x1, x2 = x_of(a), x_of(b)
            w = max(x2 - x1, 0.8)
            cls = f"s-{str(st).lower()}"
            title = f"{label} {st}｜{c.rel_s(a)} – {c.rel_s(b)}（{b - a:.1f}s）"
            out.append(f'<rect class="{cls}" x="{x1:.1f}" y="{y}" width="{w:.1f}" height="{lane_h}" rx="2">'
                       f'<title>{_esc(title)}</title></rect>')
            text = _STATE_ZH[st]
            if w >= len(text) * 7 + 10:
                out.append(f'<text class="t-{str(st).lower()}" x="{x1 + w / 2:.1f}" y="{y + 14}" '
                           f'text-anchor="middle" style="pointer-events:none">{text}</text>')
            i = j + 1
    # 時間窗 lane
    out.append(f'<text class="lane" x="{_LEFT - 8}" y="{win_y + 13}" text-anchor="end">時間窗</text>')
    for w in windows:
        if w.end <= xa or w.start >= xb:
            continue
        x1, x2 = x_of(w.start), x_of(w.end)
        ww = max(x2 - x1, 2.0)
        kind = WindowKind(w.kind)
        zh = "不一致" if kind is WindowKind.MISMATCH else "無法取得"
        title = f"{zh}（{kind}）｜{c.rel_s(w.start)}，長度 {w.length:.1f}s"
        out.append(f'<rect class="w-{kind}" x="{x1:.1f}" y="{win_y}" width="{ww:.1f}" height="18" rx="2">'
                   f'<title>{_esc(title)}</title></rect>')
        out.append(f'<rect class="ov-{kind}" x="{x1:.1f}" y="{top - 2}" width="{ww:.1f}" '
                   f'height="{win_y - top + 20}" style="pointer-events:none"/>')
        if ww >= 60:
            out.append(f'<text x="{x1 + ww / 2:.1f}" y="{win_y + 13}" text-anchor="middle" '
                       f'style="fill:#fff;font-weight:600;pointer-events:none">{zh} {w.length:.1f}s</text>')
    out.append(_axis(c, xa, xb, axis_y, x_of))
    out.append("</svg>")
    return "".join(out)


def _duration_chart(c: _Ctx, rounds: list[Round], xa: float, xb: float) -> tuple[str, int]:
    """回傳 (svg, 每格代表幾輪)。每格代表 1 輪表示沒有縮減。"""
    span = max(xb - xa, 1e-6)

    def x_of(t: float) -> float:
        return _LEFT + (min(max(t, xa), xb) - xa) / span * _PW

    n = len(rounds)
    per = 1 if n <= BUCKET_THRESHOLD else math.ceil(n / MAX_CELLS)
    ph, top = 110, 10
    base = top + ph
    height = base + 38
    mx = max((r.duration for r in rounds), default=0.0)
    ymax = max(1.0, mx * 1.05)

    def y_of(v: float) -> float:
        return base - v / ymax * ph

    out = [f'<svg viewBox="0 0 {_W} {height}" role="img" aria-label="每一輪查詢的耗時">']
    out.append('<title>每一輪查詢的耗時（秒），虛線是 0.9 秒上限</title>')
    for gv in (0.0, ymax / 2, ymax):
        y = y_of(gv)
        out.append(f'<line class="grid" x1="{_LEFT}" y1="{y:.1f}" x2="{_LEFT + _PW}" y2="{y:.1f}"/>')
        if abs(gv - ROUND_CAP_S) > ymax * 0.1:
            out.append(f'<text x="{_LEFT - 6}" y="{y + 4:.1f}" text-anchor="end">{gv:.2f}s</text>')
    normal: list[str] = []
    na: list[str] = []
    if per == 1:
        lw = min(max(_PW / max(n, 1) * 0.7, 1.0), 5.0)
        for r in rounds:
            x = x_of(r.start)
            h = max(r.duration, 0.0)
            seg = (f'<line class="{"bar-na" if _has_na(r) else "bar"}" x1="{x:.1f}" y1="{base}" x2="{x:.1f}" '
                   f'y2="{y_of(h):.1f}" stroke-width="{lw:.1f}"><title>{_esc(_round_title(c, r))}</title></line>')
            (na if _has_na(r) else normal).append(seg)
    else:
        for k in range(0, n, per):
            chunk = rounds[k:k + per]
            ds = sorted(r.duration for r in chunk)
            lo, med, hi = ds[0], _percentile(ds, 0.5), ds[-1]
            nna = sum(1 for r in chunk if _has_na(r))
            a = chunk[0].start
            b = rounds[k + per].start if k + per < n else chunk[-1].end
            x1, x2 = x_of(a), x_of(b)
            w = max(x2 - x1 - 0.3, 1.0)
            y_hi, y_lo = y_of(hi), y_of(lo)
            hh = max(y_lo - y_hi, 1.5)
            title = (f"第 {chunk[0].seq}–{chunk[-1].seq} 輪（{len(chunk)} 輪）｜{c.rel_s(a)} – {c.rel_s(chunk[-1].end)}"
                     f"｜耗時 最小 {lo:.3f}s、中位 {med:.3f}s、最大 {hi:.3f}s｜含 NA 的輪次 {nna}")
            seg = (f'<rect class="{"rng-na" if nna else "rng"}" x="{x1:.1f}" y="{y_hi:.1f}" width="{w:.1f}" '
                   f'height="{hh:.1f}"><title>{_esc(title)}</title></rect>'
                   f'<line class="{"med-na" if nna else "med"}" x1="{x1:.1f}" y1="{y_of(med):.1f}" '
                   f'x2="{x1 + w:.1f}" y2="{y_of(med):.1f}"/>')
            (na if nna else normal).append(seg)
    out.extend(normal)
    out.extend(na)
    yc = y_of(ROUND_CAP_S)
    out.append(f'<line class="cap" x1="{_LEFT}" y1="{yc:.1f}" x2="{_LEFT + _PW}" y2="{yc:.1f}"/>')
    out.append(f'<text class="caplabel" x="{_LEFT - 6}" y="{yc + 4:.1f}" text-anchor="end">上限 0.9s</text>')
    out.append(_axis(c, xa, xb, base, x_of))
    out.append("</svg>")
    return "".join(out), per


_LEGEND = (
    '<div class="legend">'
    '<span><i style="background:var(--on)"></i>On</span>'
    '<span><i style="background:var(--off)"></i>Off</span>'
    '<span><i style="background:var(--tr)"></i>Transition（轉換中）</span>'
    '<span><i style="background:var(--bg);border:1px dashed var(--mut)"></i>NA（無法取得）</span>'
    '<span><i style="background:var(--bad)"></i>時間窗：不一致（mismatch）</span>'
    '<span><i style="background:var(--nodata)"></i>時間窗：無法取得（no_data）</span>'
    '<span><i style="background:var(--bar)"></i>查詢耗時</span>'
    '<span><i style="background:var(--na)"></i>含 NA 的輪次</span>'
    '<span><i style="border-top:2px dashed var(--cap);height:0;width:14px"></i>0.9 秒上限</span>'
    '</div>')


def _chart_block(c: _Ctx, rounds: list[Round], windows: list[Window], xa: float, xb: float,
                 legend: bool) -> str:
    if not rounds:
        return '<p class="mut">這段時間沒有輪詢資料。</p>'
    dur_svg, per = _duration_chart(c, rounds, xa, xb)
    st = _stats(rounds)
    assert st is not None
    cap = (f"共 {st['n']:.0f} 輪；耗時 最小 {st['min']:.3f}s、中位 {st['median']:.3f}s、"
           f"p95 {st['p95']:.3f}s、最大 {st['max']:.3f}s。")
    if per > 1:
        cap = (f"每格代表 {per} 輪，共 {len(rounds)} 輪（超過 {BUCKET_THRESHOLD} 輪時縮減；"
               f"每格畫該時段的最小到最大範圍，橫線是中位數，所以最慢的輪次不會被平均掉）。 ") + cap
    return ('<div class="chart">' + (_LEGEND if legend else "") + _state_chart(c, rounds, windows, xa, xb)
            + dur_svg + f'<p class="small mut">{_esc(cap)}</p></div>')


# ---------------------------------------------------------------- 表格輔助

def _table(headers: list[str], rows: list[list[str]], num_cols: tuple[int, ...] = (),
           limit: int = TABLE_LIMIT, keep: Optional[set[int]] = None) -> str:
    """rows 的儲存格已經是 HTML。超過 limit 列時留前 TABLE_HEAD 和後 TABLE_TAIL，寫明省略幾列。
    keep：一定要保留的列索引。"""
    n = len(rows)
    head = "".join(f'<th class="num">{h}</th>' if i in num_cols else f"<th>{h}</th>"
                   for i, h in enumerate(headers))

    def tr(cells: list[str]) -> str:
        return "<tr>" + "".join(f'<td class="num">{x}</td>' if i in num_cols else f"<td>{x}</td>"
                                for i, x in enumerate(cells)) + "</tr>"

    body: list[str] = []
    if n <= limit:
        body = [tr(r) for r in rows]
    else:
        show = set(range(TABLE_HEAD)) | set(range(n - TABLE_TAIL, n)) | (keep or set())
        last = -1
        for i in sorted(show):
            if i > last + 1:
                body.append(f'<tr class="omit"><td colspan="{len(headers)}">… 省略 {i - last - 1} 列 …</td></tr>')
            body.append(tr(rows[i]))
            last = i
        if last < n - 1:
            body.append(f'<tr class="omit"><td colspan="{len(headers)}">… 省略 {n - 1 - last} 列 …</td></tr>')
    note = ""
    if n > limit:
        shown = sum(1 for b in body if 'class="omit"' not in b)
        note = f'<p class="small mut">共 {n} 列，顯示 {shown} 列，省略 {n - shown} 列。</p>'
    return f"<table><thead><tr>{head}</tr></thead><tbody>{''.join(body)}</tbody></table>{note}"


def _badge(s: Status) -> str:
    glyph, en, zh = STATUS_LABEL[s]
    return f'<span class="badge b-{en}">{glyph} {en}</span>'


# ---------------------------------------------------------------- HTML 各區塊

def _round_row(c: _Ctx, r: Round) -> list[str]:
    return [_esc(c.rel_s(r.start)), f"{r.duration:.3f}s", _esc(r.ipmi), _esc(r.redfish),
            _esc(r.power), _esc(r.pwrok)]


_ROUND_HEAD = ["開始", "耗時", "IPMI", "Redfish", "實際電源", "PWROK"]


def _windows_table(c: _Ctx, wins: list[Window]) -> str:
    if not wins:
        return ""
    summary_rows = []
    for i, w in enumerate(wins, 1):
        kind = WindowKind(w.kind)
        zh = "不一致（mismatch）" if kind is WindowKind.MISMATCH else "無法取得（no_data）"
        vals = ""
        if w.samples:
            vals = "；".join(f"{lab}={'/'.join(dict.fromkeys(str(getattr(s, key)) for s in w.samples))}"
                            for lab, key in (("IPMI", "ipmi"), ("Redfish", "redfish"),
                                             ("實際電源", "power"), ("PWROK", "pwrok")))
        summary_rows.append([str(i), zh, _esc(c.rel_s(w.start)), f"{w.length:.1f}s", _esc(vals)])
    out = ["<h3>不一致時間窗</h3>",
           _table(["#", "類型", "開始", "長度", "窗內各方出現過的值"], summary_rows, num_cols=(0, 2, 3))]
    sample_rows: list[list[str]] = []
    for i, w in enumerate(wins, 1):
        for s in w.samples:
            sample_rows.append([str(i)] + _round_row(c, s))
    if sample_rows:
        out.append('<p class="small mut">窗內每一輪查詢：</p>')
        out.append(_table(["窗#"] + _ROUND_HEAD, sample_rows, num_cols=(0, 1, 2)))
    return "".join(out)


def _commands_table(c: _Ctx, cmds: list[CommandRecord]) -> str:
    rows = [[_esc(c.rel_s(x.t)), f"{x.duration:.2f}s", _esc(x.channel),
             f'<span class="mono">{_esc(_clip(x.request))}</span>',
             f'<span class="mono">{_esc(_clip(x.response))}</span>'] for x in cmds]
    note = (f'<p class="small mut">每格最多顯示 {CELL_MAX_CHARS} 字元；commands.jsonl 留得比較長，'
            f'但每筆回應也只記錄前 {RESPONSE_LOG_LIMIT} 字元。</p>')
    return _table(["時間", "耗時", "通道", "請求（已遮蔽）", "回應（已遮蔽）"], rows, num_cols=(0, 1)) + note


def _events_table(c: _Ctx, evs: list[BoardEvent]) -> str:
    rows = [[_esc(c.rel_s(e.t)), _esc(c.clock(e.t)), f'<span class="mono">{_esc(e.kind)}</span>', _esc(e.detail)]
            for e in evs]
    return _table(["時間", "牆上時間", "事件", "細節"], rows, num_cols=(0,))


def _cycle_spans(c: _Ctx, r: TestResult, cycles: list[CycleStat]) -> tuple[dict[int, tuple[float, float]], bool]:
    """每次循環的時間範圍。優先用 extra["cycle_spans"]（{index: (start, end)} 或依序的 list），
    沒有就從測項開始時間起依 total_s 累加推估。回傳 (spans, 是否為推估)。"""
    spans: dict[int, tuple[float, float]] = {}
    given = r.extra.get("cycle_spans") if isinstance(r.extra, dict) else None
    if isinstance(given, dict):
        for k, v in given.items():
            try:
                spans[int(k)] = (float(v[0]), float(v[1]))
            except (TypeError, ValueError, IndexError):
                pass
    elif isinstance(given, (list, tuple)):
        for cy, v in zip(cycles, given):
            try:
                spans[cy.index] = (float(v[0]), float(v[1]))
            except (TypeError, ValueError, IndexError):
                pass
    if spans:
        return spans, False
    t = r.start
    for cy in cycles:
        d = cy.total_s or 0.0
        spans[cy.index] = (t, t + d)
        t += d
    return spans, True


def _test_block(c: _Ctx, r: TestResult, stress_cycles: list[CycleStat]) -> str:
    s = _status(r)
    wins = c.win_by_test[id(r)]
    open_attr = "" if s is Status.PASS else " open"
    mism = sum(1 for w in wins if WindowKind(w.kind) is WindowKind.MISMATCH)
    nod = len(wins) - mism
    wtxt = ""
    if wins:
        wtxt = f'<span class="mut small">時間窗：不一致 {mism}、無法取得 {nod}</span>'
    out = [f'<details class="test"{open_attr}><summary>{_badge(s)} <b class="mono">{_esc(r.name)}</b>'
           f'<span>{_esc(r.title)}</span><span class="mut small">{_esc(r.ac)}｜{r.duration:.1f}s</span>{wtxt}</summary><div>']
    kv = [("測什麼", r.title), ("對應驗收標準", r.ac),
          ("時間", f"{c.rel_s(r.start)} – {c.rel_s(r.end)}（牆上 {c.clock(r.start)}，耗時 {r.duration:.1f}s）")]
    if r.reason:
        kv.append(("觀察結果" if s is Status.OBSERVE else "原因", r.reason))
    if r.status in (Status.KNOWN,):
        kv.append(("已知發現", f"{r.kf or '?'}（發現代碼 {r.finding or '—'}）"))
    elif r.finding:
        kv.append(("發現代碼", r.finding))
    if r.expected:
        kv.append(("預期", r.expected))
    if r.actual and r.actual != r.reason:
        kv.append(("實際", r.actual))
    out.append("<dl class=\"kv\">" + "".join(f"<dt>{_esc(k)}</dt><dd>{_esc(v)}</dd>" for k, v in kv) + "</dl>")
    if r.evidence:
        out.append("<h3>證據</h3><ul>" + "".join(f"<li>{_esc(e)}</li>" for e in r.evidence) + "</ul>")
    out.append(_windows_table(c, wins))
    # 局部圖
    if r.end > r.start:
        rounds = c.rounds_in(r.start, r.end)
        out.append("<h3>這個測項的時間軸（局部）</h3>")
        out.append(_chart_block(c, rounds, wins, r.start, r.end, legend=False))
        if stress_cycles and len(rounds) > BUCKET_THRESHOLD:
            out.append(_cycle_detail(c, r, stress_cycles))
    else:
        out.append('<p class="mut">這個測項沒有執行時間，沒有局部圖。</p>')
    # 相關指令紀錄與 log 片段：失敗、已知發現、無法執行、觀察
    if s is not Status.PASS:
        cmds = [x for x in c.rep.commands if x.test == r.name]
        out.append("<h3>相關指令紀錄</h3>")
        out.append(_commands_table(c, cmds) if cmds else '<p class="mut">沒有記錄到屬於這個測項的指令。</p>')
        evs = [e for e in c.rep.board_events if r.start <= e.t <= r.end]
        out.append("<h3>主機板模擬器事件（log 片段）</h3>")
        out.append(_events_table(c, evs) if evs else '<p class="mut">這段時間沒有模擬器事件。</p>')
        cl = c.rep.console_log_path
        out.append(f'<p class="small mut">完整主控台 log：{_esc(cl) if cl else "沒有提供"}；'
                   f'模擬器訊號：logs/board.log；全部指令：commands.jsonl。</p>')
    out.append("</div></details>")
    return "".join(out)


def _cycle_detail(c: _Ctx, r: TestResult, cycles: list[CycleStat]) -> str:
    spans, estimated = _cycle_spans(c, r, cycles)
    failed = [cy.index for cy in cycles if not cy.ok][:CYCLE_DETAIL_FAILED_MAX]
    timed = sorted((cy for cy in cycles if cy.total_s is not None), key=lambda cy: (-cy.total_s, cy.index))
    slow = [cy.index for cy in timed[:3]]
    picks = sorted(set(failed) | set(slow))
    by_idx = {cy.index: cy for cy in cycles}
    out = ['<h3>失敗與最慢 3 次循環的逐輪圖</h3>']
    if estimated:
        out.append('<p class="small mut">各次循環的時間範圍是依每次耗時從測項開始時間累加推估的，可能有些偏移。</p>')
    for idx in picks:
        if idx not in spans:
            continue
        a, b = spans[idx]
        cy = by_idx[idx]
        tag = ("失敗" if not cy.ok else "") + ("、" if (not cy.ok and idx in slow) else "") + ("最慢 3 次之一" if idx in slow else "")
        out.append(f'<h3>第 {idx} 次循環（{_esc(tag)}，{_esc(_fmt_s(cy.total_s))}）</h3>')
        wins = [w for w in c.windows if w.start < b and w.end > a]
        out.append(_chart_block(c, c.rounds_in(a, max(b, a + 1.0)), wins, a, max(b, a + 1.0), legend=False))
    if failed and len([cy for cy in cycles if not cy.ok]) > CYCLE_DETAIL_FAILED_MAX:
        out.append(f'<p class="small mut">失敗的循環超過 {CYCLE_DETAIL_FAILED_MAX} 次，只畫前 {CYCLE_DETAIL_FAILED_MAX} 次。</p>')
    return "".join(out)


def _cycles_section(c: _Ctx) -> str:
    cycles = c.rep.cycles
    out = ["<h2>壓力回歸統計</h2>"]
    if not cycles:
        out.append('<p class="mut">這次執行沒有壓力回歸資料。</p>')
        return "".join(out)
    ok = [cy for cy in cycles if cy.ok]
    tot = [cy.total_s for cy in ok if cy.total_s is not None]
    kv = [("成功次數", f"{len(ok)} / {len(cycles)}"),
          ("每次耗時：最短", _fmt_s(min(tot) if tot else None)),
          ("平均", _fmt_s(sum(tot) / len(tot) if tot else None)),
          ("最長", _fmt_s(max(tot) if tot else None))]
    out.append('<dl class="kv">' + "".join(f"<dt>{_esc(k)}</dt><dd>{_esc(v)}</dd>" for k, v in kv) + "</dl>")
    out.append('<p class="small mut">耗時只統計成功的循環。</p>')
    rows = []
    for cy in cycles:
        rows.append([str(cy.index), "✓ ok" if cy.ok else "✗ fail", _fmt_s(cy.off_s), _fmt_s(cy.on_s),
                     _fmt_s(cy.converge_s), _fmt_s(cy.total_s), _esc(_clip(cy.reason))])
    keep: set[int] = set()
    if len(rows) > TABLE_LIMIT:
        keep |= {i for i, cy in enumerate(cycles) if not cy.ok}
        timed = sorted((i for i, cy in enumerate(cycles) if cy.total_s is not None),
                       key=lambda i: -cycles[i].total_s)  # type: ignore[operator]
        keep |= set(timed[:SLOWEST_N])
        if len(keep) > 40:
            keep = set(sorted(keep)[:40])
    out.append(_table(["次", "結果", "到 Off", "Off 到 On", "收斂", "整次", "失敗原因"], rows,
                      num_cols=(0, 2, 3, 4, 5), keep=keep))
    return "".join(out)


def _hero(c: _Ctx) -> str:
    rep = c.rep
    n = len(c.results)
    cnt = c.counts
    parts = []
    if rep.outcome is Outcome.NOT_READY:
        verdict = "BMC 沒有在期限內就緒，沒有執行任何測項。"
    elif rep.outcome is Outcome.INTERRUPTED:
        verdict = (f"執行被中斷：共 {n} 個測項，通過 {cnt[Status.PASS]}、失敗 {cnt[Status.FAIL]}、"
                   f"已知發現 {cnt[Status.KNOWN]}、無法執行 {cnt[Status.BLOCKED]}、觀察 {cnt[Status.OBSERVE]}。")
    elif n == 0:
        verdict = "這次執行沒有任何測項結果。"
    elif cnt[Status.FAIL] + cnt[Status.KNOWN] + cnt[Status.BLOCKED] == 0:
        verdict = f"全部 {n} 個測項都通過（或只是觀察），沒有發現 BMC 問題。"
    else:
        verdict = (f"共 {n} 個測項：通過 {cnt[Status.PASS]}、失敗 {cnt[Status.FAIL]}、"
                   f"已知發現 {cnt[Status.KNOWN]}、無法執行 {cnt[Status.BLOCKED]}、觀察 {cnt[Status.OBSERVE]}。")
    parts.append(f'<p class="verdict">{_esc(verdict)}</p>')
    finds = [r for r in c.results if _status(r) in (Status.FAIL, Status.KNOWN)]
    if finds:
        items = []
        for r in finds[:6]:
            tag = f"已知發現 {r.kf or '?'}" if _status(r) is Status.KNOWN else "失敗"
            items.append(f"<li><b class=\"mono\">{_esc(r.name)}</b>（{_esc(tag)}）：{_esc(r.reason or r.title)}</li>")
        more = f'<li class="mut">…另有 {len(finds) - 6} 項，見「發現的問題」。</li>' if len(finds) > 6 else ""
        parts.append("<p>抓到的問題：</p><ul>" + "".join(items) + more + "</ul>")
    parts.append(f'<p>exit code <b>{_esc(rep.exit_code)}</b>：{_esc(rep.exit_meaning)}</p>')
    return '<div class="hero">' + "".join(parts) + "</div>"


def _tiles(c: _Ctx) -> str:
    cnt = c.counts
    items = [
        (cnt[Status.PASS], "✓ 通過（pass）"), (cnt[Status.FAIL], "✗ 失敗（fail）"),
        (cnt[Status.KNOWN], "◆ 已知發現（known）"), (cnt[Status.BLOCKED], "⏸ 無法執行（blocked）"),
        (cnt[Status.OBSERVE], "◎ 觀察（observe）"),
        (c.mismatch_tests, "有不一致時間窗的測項"),
        (f"{c.rep.duration:.1f}s", "總耗時"), (c.rep.exit_code, "exit code"),
    ]
    return '<div class="tiles">' + "".join(
        f'<div class="tile"><div class="n">{_esc(n)}</div><div class="l">{_esc(lab)}</div></div>'
        for n, lab in items) + "</div>"


_GUIDE = (
    ("測試方法", "工具把電源等指令送給 BMC，再看三方回報的狀態對不對得上：IPMI、Redfish（BMC 的兩個管理介面），"
                 "以及模擬主機板的實際電源。三方要在 15 秒內一致才算通過。"),
    ("主機板模擬器", "QEMU 只模擬 BMC 晶片，沒有主機。模擬器透過 GPIO 腳位扮演主機：回應電源鍵和 Reset，"
                     "提供 PWROK（電源正常）和 POST（開機自我測試）完成訊號，也用來製造突然掉電等故障。"),
    ("結果", "通過、失敗；已知發現是開發時就確認過的 BMC 問題，和新的失敗分開算；"
             "無法執行是前置狀態帶不到或連線中斷；觀察只記錄行為，不判對錯。"),
    ("不一致時間窗", "操作途中三方短暫回報不同狀態的時間，例如 Redfish 已回報 Off、IPMI 還回報 On。只是註記，不影響結果。"),
    ("AC 編號", "測項對應的驗收標準，定義在專案的規格文件。"),
)


def _guide() -> str:
    return ('<h2>怎麼看這份報告</h2><dl class="kv">'
            + "".join(f"<dt>{_esc(k)}</dt><dd>{_esc(v)}</dd>" for k, v in _GUIDE) + "</dl>")


def _findings(c: _Ctx) -> str:
    finds = [r for r in c.results if _status(r) in (Status.FAIL, Status.KNOWN)]
    out = ["<h2>發現的問題</h2>"]
    if not finds:
        out.append('<p class="mut">沒有失敗或已知發現的測項。</p>' if c.results
                   else '<p class="mut">沒有執行任何測項，所以沒有發現。</p>')
        return "".join(out)
    out.append('<p class="small mut">「發現」是真的 BMC 行為和預期不同。已知發現是開發時已確認、'
               '且映像檔 sha256 與設定檔一致才會套用的項目；其他失敗是新的問題（也可能是工具問題，請看證據）。</p>')
    for r in finds:
        known = _status(r) is Status.KNOWN
        label = f"已知發現 {r.kf or '?'}" if known else "新的失敗（不是已知發現）"
        kv = [("是不是已知發現", label), ("預期", r.expected or "（未記錄）"), ("實際", r.actual or "（未記錄）")]
        if r.reason and r.reason != r.actual:
            kv.append(("原因", r.reason))
        if r.finding:
            kv.append(("發現代碼", r.finding))
        out.append(f'<div class="card{" known" if known else ""}"><h3>{_badge(_status(r))} '
                   f'<span class="mono">{_esc(r.name)}</span> <span class="small mut">{_esc(r.ac)}</span></h3>'
                   f'<p>{_esc(r.title)}</p><dl class="kv">'
                   + "".join(f"<dt>{_esc(k)}</dt><dd>{_esc(v)}</dd>" for k, v in kv) + "</dl>")
        if r.evidence:
            out.append("<p><b>證據</b></p><ul>" + "".join(f"<li>{_esc(e)}</li>" for e in r.evidence) + "</ul>")
        else:
            out.append('<p class="mut">沒有附證據。</p>')
        out.append("</div>")
    return "".join(out)


def _env(c: _Ctx) -> str:
    rep, env = c.rep, c.rep.env
    sha = _esc(env.image_sha256 or "（未算出）")
    sha_html = f'<span class="mono">{sha}</span>' + (
        "" if env.sha_ok else ' <span class="badge b-fail">✗ 和設定檔的預期值不符，已知發現不套用</span>')
    end_wall = c.rep.wall_start + rep.duration
    local = lambda ts: _utc(ts).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")  # noqa: E731
    rows = [
        ("映像檔", _esc(env.image_name or "（未知）")),
        ("映像檔 sha256", sha_html),
        ("QEMU 版本", _esc(env.qemu_version or "（不明）")),
        ("BMC 韌體版本（Redfish）", _esc(env.bmc_version_redfish) if env.bmc_version_redfish else "未讀到"),
        ("BMC 韌體版本（IPMI mc info）", _esc(env.bmc_version_ipmi) if env.bmc_version_ipmi else "未讀到"),
        ("開始時間", _esc(local(rep.wall_start))),
        ("結束時間", _esc(local(end_wall))),
        ("總耗時", _esc(f"{rep.duration:.1f}s")),
        ("執行結局", f'<span class="mono">{_esc(rep.outcome)}</span>'),
    ]
    if rep.bmc_reset_outage_s is not None:
        rows.append(("BMC 冷重開無法連線時間", _esc(f"{rep.bmc_reset_outage_s:.1f}s")))
    out = ["<h2>環境</h2>", '<dl class="kv">' + "".join(f"<dt>{_esc(k)}</dt><dd>{v}</dd>" for k, v in rows) + "</dl>"]
    for w in rep.warnings:
        out.append(f'<div class="banner warn">⚠ {_esc(w)}</div>')
    return "".join(out)


def _tests_section(c: _Ctx) -> str:
    out = ["<h2>測項</h2>"]
    if not c.results:
        out.append('<p class="mut">沒有任何測項被執行。</p>')
        return "".join(out)
    rows = []
    for r in c.results:
        wins = c.win_by_test[id(r)]
        rows.append([f'<span class="mono">{_esc(r.name)}</span>', f'<span class="nw">{_esc(r.ac)}</span>', _esc(r.title),
                     _badge(_status(r)), f"{r.duration:.1f}s",
                     str(sum(1 for w in wins if WindowKind(w.kind) is WindowKind.MISMATCH))])
    out.append('<p class="small mut">測項名稱和狀態值保留英文。非 pass 的測項預設展開，pass 的點開來看局部時間軸。</p>')
    out.append(_table(["名稱", "AC", "測什麼", "結果", "耗時", "不一致窗"], rows, num_cols=(4, 5), limit=10 ** 9))
    stress = c.rep.cycles
    for r in c.results:
        out.append(_test_block(c, r, stress if r.name.startswith("stress_") else []))
    return "".join(out)


def _timeline_section(c: _Ctx) -> str:
    out = ["<h2>時間軸</h2>"]
    rounds = c.rounds
    if not rounds:
        out.append('<p class="mut">沒有輪詢資料（BMC 沒有就緒，或尚未開始輪詢）。</p>')
        return "".join(out)
    out.append('<p class="small mut">上圖：三方電源狀態（IPMI、Redfish、實際電源）加上 BMC 端 PWROK 腳位，'
               '連續相同的輪次合併成一段；紅色是三方不一致的時間窗，灰色是整段無法取得。'
               '下圖：每一輪查詢花的時間，虛線是 0.9 秒上限；游標停在線上可看每輪的開始、結束、耗時和三方原始值。</p>')
    xa = min(r.start for r in rounds)
    xb = max(r.end for r in rounds)
    out.append(_chart_block(c, rounds, c.windows, xa, xb, legend=True))
    slow = sorted(rounds, key=lambda r: (-r.duration, r.seq))[:SLOWEST_N]
    rows = [[str(r.seq), _esc(c.rel_s(r.start)), _esc(c.clock(r.start)), f"{r.duration:.3f}s",
             f'<span class="mono">{_esc(c.test_at(r.start) or "—")}</span>',
             _esc(f"IPMI={r.ipmi}／Redfish={r.redfish}")] for r in slow]
    out.append(f"<h3>最慢的 {len(slow)} 輪</h3>")
    out.append(_table(["輪次", "時間", "牆上時間", "耗時", "當時的測項", "IPMI／Redfish"], rows,
                      num_cols=(0, 1, 3), limit=10 ** 9))
    if c.windows:
        out.append(_windows_overview(c))
    if c.rep.board_events:
        out.append(f"<h3>主機板模擬器事件（共 {len(c.rep.board_events)} 筆）</h3>")
        out.append('<p class="small mut">power_on／power_off：主機通電／斷電（soft 正常關機、forced 按住電源鍵強制關機、'
                   'fault 故障掉電）；reset_pulse：收到 Reset；post_complete：開機自我測試完成；'
                   'qemu_reset：BMC 重開（細節是當下讀到的 PWROK 腳位，0 表示被清掉，模擬器會馬上寫回）；guard_end：BMC 重開後重新接管腳位。</p>')
        out.append(_events_table(c, sorted(c.rep.board_events, key=lambda e: e.t)))
    return "".join(out)


def _windows_overview(c: _Ctx) -> str:
    rows = []
    for w in c.windows:
        kind = WindowKind(w.kind)
        rows.append([_esc("不一致（mismatch）" if kind is WindowKind.MISMATCH else "無法取得（no_data）"),
                     _esc(c.rel_s(w.start)), f"{w.length:.1f}s",
                     f'<span class="mono">{_esc(c.test_at(w.start) or "—")}</span>'])
    return f"<h3>全部時間窗（共 {len(rows)} 個）</h3>" + _table(["類型", "開始", "長度", "測項"], rows, num_cols=(1, 2))


def _logs_section(c: _Ctx) -> str:
    cl = c.rep.console_log_path
    items = [
        ("report.html", "這份報告"), ("junit.xml", "給 CI 讀的 JUnit XML"),
        (cl if cl else "（沒有主控台 log）", "QEMU 主控台輸出"),
        ("logs/board.log", "主機板模擬器的訊號事件"),
        ("commands.jsonl", f"每一個送出的 IPMI／Redfish 指令與回應（密碼已換成 ***，每筆回應只記錄前 {RESPONSE_LOG_LIMIT} 字元）"),
        ("timeline.csv", "每一輪查詢一行，不縮減"),
    ]
    return ("<h2>原始檔案</h2><p class=\"small mut\">都在報告資料夾內（用相對路徑，不是連結）。</p><ul>"
            + "".join(f'<li><code>{_esc(n)}</code>：{_esc(d)}</li>' for n, d in items) + "</ul>")


def render_html(rep: RunReport) -> str:
    c = _Ctx(rep)
    start_local = _utc(rep.wall_start).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
    jf = c.counts[Status.FAIL] + c.counts[Status.KNOWN]
    banners = []
    if rep.outcome is Outcome.NOT_READY:
        banners.append('<div class="banner bad">BMC 沒有在期限內就緒：沒有執行測項，只有環境資訊和主控台 log。</div>')
    elif rep.outcome is Outcome.INTERRUPTED:
        banners.append('<div class="banner warn">這次執行被中斷（Ctrl+C 或訊號）：沒做完的測項標成 blocked。</div>')
    body = [
        "<h1>BMC 驗證報告</h1>",
        f'<p class="mut">bmclab 對 QEMU 裡執行的 OpenBMC 韌體（ASRock E3C246D4I 映像檔）自動做電源、故障注入、帳號、溫度和壓力測試，'
        f'同時用 IPMI、Redfish 和模擬主機板的實際電源三方交叉比對。執行於 {_esc(start_local)}。</p>',
        *banners,
        _hero(c), _tiles(c),
        f'<p class="small mut">junit.xml 對照：tests={len(c.results)}　failures={jf}（失敗加已知發現）　'
        f'skipped={c.counts[Status.BLOCKED]}（無法執行）。</p>',
        _findings(c), _guide(), _env(c), _tests_section(c), _timeline_section(c), _cycles_section(c), _logs_section(c),
    ]
    return ('<!DOCTYPE html>\n<html lang="zh-Hant"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>BMC 驗證報告</title><style>{_CSS}</style></head><body><main>'
            + "\n".join(body) + "</main></body></html>\n")


# ---------------------------------------------------------------- JUnit

def render_junit(rep: RunReport) -> bytes:
    c = _Ctx(rep)
    cnt = c.counts
    suite = ET.Element("testsuite", {
        "name": "bmclab", "tests": str(len(c.results)),
        "failures": str(cnt[Status.FAIL] + cnt[Status.KNOWN]), "errors": "0",
        "skipped": str(cnt[Status.BLOCKED]), "time": f"{rep.duration:.3f}",
        "timestamp": _utc(rep.wall_start).strftime("%Y-%m-%dT%H:%M:%S"),
    })
    props = ET.SubElement(suite, "properties")
    for k, v in (("outcome", rep.outcome), ("exit_code", rep.exit_code), ("exit_meaning", rep.exit_meaning),
                 ("image_sha256", rep.env.image_sha256), ("sha_ok", rep.env.sha_ok)):
        ET.SubElement(props, "property", {"name": k, "value": _clean(v)})
    for r in c.results:
        s = _status(r)
        tc = ET.SubElement(suite, "testcase", {
            "classname": _clean(f"bmclab.{r.ac}" if r.ac else "bmclab"),
            "name": _clean(r.name), "time": f"{max(r.duration, 0.0):.3f}"})
        detail = []
        if r.expected:
            detail.append(f"預期：{r.expected}")
        if r.actual:
            detail.append(f"實際：{r.actual}")
        if r.evidence:
            detail.append("證據：")
            detail.extend(f"- {e}" for e in r.evidence)
        if s in (Status.FAIL, Status.KNOWN):
            msg = r.reason or r.title or "failed"
            if s is Status.KNOWN:
                msg = f"[已知發現 {r.kf or '?'}] {msg}"
            f = ET.SubElement(tc, "failure", {"message": _clean(msg), "type": s.value})
            f.text = _clean("\n".join(detail))
        elif s is Status.BLOCKED:
            ET.SubElement(tc, "skipped", {"message": _clean(r.reason or "blocked")})
        elif s is Status.OBSERVE:
            out = ET.SubElement(tc, "system-out")
            lines = [r.title if r.title.startswith("觀察") else f"觀察：{r.title}"]
            if r.reason:
                lines.append(r.reason)
            lines.extend(detail)
            out.text = _clean("\n".join(lines))
    if rep.outcome is not Outcome.COMPLETED or not c.results:
        so = ET.SubElement(suite, "system-out")
        so.text = _clean(f"outcome={rep.outcome}；{rep.exit_meaning}")
    ET.indent(suite)
    return ET.tostring(suite, encoding="utf-8", xml_declaration=True)


# ---------------------------------------------------------------- CSV／JSONL／board.log

def render_timeline_csv(rep: RunReport) -> str:
    c = _Ctx(rep)
    label = [""] * len(c.rounds)
    for w in sorted(c.windows, key=lambda w: (WindowKind(w.kind) is not WindowKind.MISMATCH, w.start)):
        lo = bisect.bisect_left(c.round_starts, w.start)
        hi = bisect.bisect_left(c.round_starts, w.end)
        for i in range(lo, hi):
            if not label[i]:
                label[i] = str(WindowKind(w.kind))
    buf = io.StringIO()
    wr = csv.writer(buf, lineterminator="\n")
    wr.writerow(["seq", "wall_time_utc", "t_rel_s", "start", "end", "duration_s", "ipmi", "redfish",
                 "power", "pwrok", "test", "window", "raw_ipmi", "raw_redfish", "raw_power", "raw_pwrok"])
    for r, win in zip(c.rounds, label):
        wr.writerow([r.seq, c.iso(r.start), f"{c.rel(r.start):.3f}", f"{r.start:.6f}", f"{r.end:.6f}",
                     f"{r.duration:.3f}", str(r.ipmi), str(r.redfish), str(r.power), str(r.pwrok),
                     _clean(c.test_at(r.start)), win] + [_clean(r.raw.get(k, "")) for k in
                                                         ("ipmi", "redfish", "power", "pwrok")])
    return buf.getvalue()


def render_board_log(rep: RunReport) -> str:
    c = _Ctx(rep)
    lines = []
    for e in sorted(rep.board_events, key=lambda e: e.t):
        detail = f" {_clean(e.detail)}" if e.detail else ""
        lines.append(f"{c.iso(e.t)} t={c.rel(e.t):+.3f}s {e.kind}{detail}")
    return "\n".join(lines) + ("\n" if lines else "")


def render_commands_jsonl(rep: RunReport) -> str:
    c = _Ctx(rep)
    lines = []
    for x in sorted(rep.commands, key=lambda x: x.t):
        lines.append(json.dumps({
            "wall_time_utc": c.iso(x.t), "t_rel_s": round(c.rel(x.t), 3), "duration_s": round(x.duration, 3),
            "channel": _clean(x.channel), "request": _clean(x.request), "response": _clean(x.response),
            "test": _clean(x.test)}, ensure_ascii=False))
    return "\n".join(lines) + ("\n" if lines else "")


# ---------------------------------------------------------------- 入口

def write_report(rep: RunReport, out_dir: Any) -> dict[str, Optional[str]]:
    """把報告寫進 out_dir。每個檔案獨立：一個失敗不影響其他。
    回傳 {檔名: None（成功）或錯誤訊息}。logs/ 內主控台 log 由 session 複製，這裡不寫。"""
    out = Path(out_dir)
    status: dict[str, Optional[str]] = {}
    try:
        (out / "logs").mkdir(parents=True, exist_ok=True)
    except Exception as e:  # noqa: BLE001  每個檔案之後會各自再試並記錄失敗
        status["logs/"] = f"{type(e).__name__}: {e}"
    jobs = (
        ("report.html", lambda: render_html(rep).encode("utf-8")),
        ("junit.xml", lambda: render_junit(rep)),
        ("logs/board.log", lambda: render_board_log(rep).encode("utf-8")),
        ("commands.jsonl", lambda: render_commands_jsonl(rep).encode("utf-8")),
        ("timeline.csv", lambda: render_timeline_csv(rep).encode("utf-8")),
    )
    for name, make in jobs:
        try:
            data = make()
            path = out / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            status[name] = None
        except Exception as e:  # noqa: BLE001
            status[name] = f"{type(e).__name__}: {e}"
    return status
