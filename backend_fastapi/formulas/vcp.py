# -*- coding: utf-8 -*-
"""VCP（Volatility Contraction Pattern，波动收缩形态）的**计算层** —— 纯计算、无副作用。

位于中立内核包 `formulas/`（见该包 `__init__.py`）：输入 DataFrame / Series，
输出同序的 Series / dataclass，不取数、不读库、不缓存，策略与指标都能安全复用。

口径要点（对应 `docs/vcp-strategy-proposal.md`）：
  * **因果 zigzag**：摆动点只在其反转幅度被「已出现的后续 K 线」确认后才登记，
    当日判定只使用 `i` 之前（含 i）已确认的摆动点，绝不用未来数据回填当前信号。
    这是本模块最难也最关键的一条——用未来摆动点回看会制造完美的事后形态（前视偏差）。
  * **回调幅度**：d_i = (peak_i - trough_i) / peak_i，逐次递减（带容差）才算收缩。
  * **量能萎缩**：按「回调段」分段取均量，末段/前段 ≤ 阈值；地量看末日量/vol_ma。
  * **突破**：收盘 > 收缩区间上沿 × (1+buffer) 且量 ≥ vol_ma × 倍数。
  * 全部阈值为调用方传入的参数，本模块不内置「已验证」的默认值以外的口径。

⚠️ 形态判定只回答「当日是否构成 VCP 突破」；它不模拟止损单、不含财报语义
（净利润断层不在本内核范围），止损位只作为 `VcpState.stop` 输出供上层记 meta。
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd


@dataclass
class Pivot:
    """一个已确认的摆动点。`kind` = 'high' / 'low'，`i` = 在输入序列中的位置。"""
    i: int
    kind: str
    price: float


@dataclass
class VcpState:
    """某一日的 VCP 判定结果（未按形态 → valid=False，其余字段仅供诊断）。"""
    valid: bool = False
    reason: str = ""
    contractions: int = 0          # 已确认的回调次数（= 已确认 peak→trough 段数）
    last_contraction: float = 0.0  # 末次回调幅度（0~1）
    vol_ratio: float = 0.0         # 末段均量 / 前段均量（<1 = 萎缩）
    dryup_ratio: float = 0.0       # 末日量 / vol_ma（<1 = 地量）
    breakout_mult: float = 0.0     # 突破日量 / vol_ma
    breakout_high: float = 0.0     # 收缩区间上沿（最后一个摆动高点）
    stop: float = 0.0              # 末次收缩低点（止损参考位，仅 meta）
    score: float = 0.0             # 形态质量分（0~100）


def _cols(df: pd.DataFrame, names: tuple[str, ...]) -> dict[str, np.ndarray]:
    """取数值列，缺列或缺值以 NaN 进数组（不静默拿别的列顶替）。"""
    out: dict[str, np.ndarray] = {}
    for n in names:
        if n in df.columns:
            out[n] = pd.to_numeric(df[n], errors="coerce").to_numpy(dtype=np.float64)
        else:
            out[n] = np.full(len(df), np.nan, dtype=np.float64)
    return out


def find_pivots(high: np.ndarray, low: np.ndarray, pivot_pct: float = 0.03) -> list[Pivot]:
    """**因果** zigzag 摆动点：点 i 的摆动性质，只有在其后反转幅度 ≥ pivot_pct 时才确认。

    实现（因果、无前视）：
      维护「当前候选极值」与其方向。遍历 i：
        - 若当前方向为 up（候选高点），当 low[i] 从候选高点回撤 ≥ pivot_pct
          → 确认候选高点为 high pivot，切换方向为 down，并把 i 设为候选低点；
        - 若当前方向为 down（候选低点），当 high[i] 从候选低点反弹 ≥ pivot_pct
          → 确认候选低点为 low pivot，切换方向为 up，并把 i 设为候选高点；
        - 否则按方向更新候选极值（up 取更高 high，down 取更低 low）。
      末段未确认的候选极值不输出（它仍需未来 K 线确认）。
    返回按 i 升序的已确认摆动点列表。
    """
    n = len(high)
    if n < 3 or not np.isfinite(pivot_pct) or pivot_pct <= 0:
        return []
    pivots: list[Pivot] = []
    direction = "up"          # 'up' = 寻找高点，'down' = 寻找低点
    cand_i = 0
    cand = float(high[0]) if np.isfinite(high[0]) else float(low[0])
    if not np.isfinite(cand):
        return []
    for i in range(1, n):
        h, l = float(high[i]), float(low[i])
        if not (np.isfinite(h) and np.isfinite(l)):
            continue
        if direction == "up":
            if np.isfinite(h) and h >= cand:
                cand, cand_i = h, i
            elif (cand - l) / max(cand, 1e-12) >= pivot_pct:
                pivots.append(Pivot(i=cand_i, kind="high", price=cand))
                direction, cand, cand_i = "down", l, i
        else:
            if np.isfinite(l) and l <= cand:
                cand, cand_i = l, i
            elif (h - cand) / max(abs(cand), 1e-12) >= pivot_pct:
                pivots.append(Pivot(i=cand_i, kind="low", price=cand))
                direction, cand, cand_i = "up", h, i
    return pivots


def _segment_vol(volume: np.ndarray, start: int, end: int) -> float:
    """闭区间 [start, end] 的平均成交量；无有效值返回 NaN。"""
    seg = volume[start:end + 1]
    seg = seg[np.isfinite(seg)]
    return float(seg.mean()) if seg.size else float("nan")


def vcp_state_at(df: pd.DataFrame, i: int, *,
                 pivot_pct: float = 0.03,
                 min_contractions: int = 2,
                 max_contractions: int = 4,
                 contraction_tol: float = 0.005,
                 last_contraction_max: float = 0.08,
                 range_shrink_max: float = 1.05,
                 vol_shrink_ratio: float = 0.70,
                 vol_dryup_ratio: float = 0.80,
                 breakout_buffer: float = 0.005,
                 breakout_vol_mult: float = 1.50,
                 vol_ma_period: int = 50,
                 min_advance_pct: float = 0.30,
                 ma_fast: int = 50, ma_mid: int = 150, ma_slow: int = 200,
                 ma_slope_window: int = 20,
                 year_window: int = 250) -> VcpState:
    """判断第 `i` 日（含）是否构成 VCP 放量突破买点。

    ⚠️ 只看 `df.iloc[:i+1]` 的信息：摆动点由 `find_pivots` 对该前缀因果确认，
    均线与量能只用截至 i 的窗口 → 无前视。
    """
    st = VcpState()
    if df is None or i < 0 or i >= len(df):
        st.reason = "no_data"
        return st
    cols = _cols(df, ("high", "low", "close", "volume"))
    high, low, close, volume = cols["high"], cols["low"], cols["close"], cols["volume"]
    if not np.isfinite(close[i]) or not np.isfinite(volume[i]):
        st.reason = "no_bar"
        return st

    # ---- 1) 第二阶段：多头排列 + MA200 抬升 + 距一年低点涨幅 ----
    def _ma(col: np.ndarray, n: int, at: int) -> float:
        seg = col[max(0, at - n + 1):at + 1]
        seg = seg[np.isfinite(seg)]
        return float(seg.mean()) if seg.size >= max(2, n // 2) else float("nan")

    mf, mm, ms = _ma(close, ma_fast, i), _ma(close, ma_mid, i), _ma(close, ma_slow, i)
    if not (np.isfinite(mf) and np.isfinite(mm) and np.isfinite(ms)):
        st.reason = "ma_insufficient"
        return st
    if not (close[i] > mf > mm > ms):
        st.reason = "not_stage2_ma"
        return st
    ms_prev = _ma(close, ma_slow, i - ma_slope_window)
    if not np.isfinite(ms_prev) or ms <= ms_prev:
        st.reason = "ma200_flat"
        return st
    # `year_window` = 回溯窗口的**根数**（日线 250 ≈ 1 年；周线须由调用方换算，
    # 否则 250 周 = 5 年，涨幅基准被拉到远古低点 → min_advance_pct 判定失真）。
    year_low = low[max(0, i - int(year_window) + 1):i + 1]
    year_low = year_low[np.isfinite(year_low)]
    if year_low.size == 0 or year_low.min() <= 0:
        st.reason = "no_year_low"
        return st
    advance = close[i] / float(year_low.min()) - 1.0
    if advance < min_advance_pct:
        st.reason = "advance_low"
        return st

    # ---- 2) 因果摆动 + 回调收敛 ----
    pivots = find_pivots(high[:i + 1], low[:i + 1], pivot_pct=pivot_pct)
    # 只用已被后续 K 线确认、且位置 < i 的摆动点（突破日本身不算摆动）
    pivots = [p for p in pivots if p.i < i]
    if len(pivots) < 4:
        st.reason = "pivot_insufficient"
        return st
    # 取最近 max_contractions+1 个摆动点（必须 high/low 交替）
    recent = pivots[-(max_contractions + 1):]
    if recent[0].kind != "high":
        # 从第一个 high 开始（丢弃前面的 low）
        first_high = next((k for k, p in enumerate(recent) if p.kind == "high"), None)
        if first_high is None or len(recent) - first_high < 4:
            st.reason = "pivot_pattern"
            return st
        recent = recent[first_high:]
    # 校验交替，并截成 high-low-high-low... 的偶数段
    for a, b in zip(recent, recent[1:]):
        if a.kind == b.kind:
            st.reason = "pivot_not_alternating"
            return st
    pairs: list[tuple[Pivot, Pivot]] = []
    for k in range(0, len(recent) - 1, 2):
        if recent[k].kind == "high" and recent[k + 1].kind == "low":
            pairs.append((recent[k], recent[k + 1]))
    n_con = len(pairs)
    if n_con < min_contractions or n_con > max_contractions:
        st.reason = "contraction_count"
        return st
    depths = [(pk.price - tr.price) / max(pk.price, 1e-12) for pk, tr in pairs]
    if any(d <= 0 for d in depths):
        st.reason = "bad_contraction"
        return st
    for a, b in zip(depths, depths[1:]):
        if b > a + contraction_tol:
            st.reason = "not_contracting"
            return st
    last = pairs[-1]
    st.contractions = n_con
    st.last_contraction = depths[-1]
    if depths[-1] > last_contraction_max:
        st.reason = "last_too_deep"
        return st
    # 宽度收敛：相邻两个收缩段的高低差逐次缩小（防"幅度递减但区间横着走"）
    ranges = [pk.price - tr.price for pk, tr in pairs]
    for a, b in zip(ranges, ranges[1:]):
        if b > a * range_shrink_max:
            st.reason = "range_not_shrinking"
            return st
    # 回调不破 MA150（第二段约束）
    if any(tr.price < mm for _, tr in pairs):
        st.reason = "trough_below_ma150"
        return st

    st.breakout_high = float(max(pk.price for pk, _ in pairs))
    st.stop = float(last[1].price)

    # ---- 3) 量能萎缩（分段均值）----
    prev_seg, last_seg = pairs[-2], pairs[-1]
    v_prev = _segment_vol(volume, prev_seg[0].i, prev_seg[1].i)
    v_last = _segment_vol(volume, last_seg[0].i, last_seg[1].i)
    if not (np.isfinite(v_prev) and np.isfinite(v_last)) or v_prev <= 0:
        st.reason = "vol_insufficient"
        return st
    st.vol_ratio = v_last / v_prev
    if st.vol_ratio > vol_shrink_ratio:
        st.reason = "vol_not_shrinking"
        return st
    # ⚠️ 均量口径：地量与放量都用「突破前一日」的滚动均量（不含突破日本身）。
    # 若把突破日的巨量算进 vol_ma，会把地量阈值抬高、把放量倍数压低 →
    # 同一天既判"地量"又判"放量"自相矛盾（实测突破日 600 时 vol_ma 被拉到 184，
    # dryup_ratio 跳到 3.3 → 误判 not_dryup）。时序上"缩量在前、放量在后"才对。
    vol_ma = _ma(volume, vol_ma_period, i - 1)
    if not np.isfinite(vol_ma) or vol_ma <= 0:
        st.reason = "vol_ma_insufficient"
        return st
    # 地量 = 末次收缩段的日均量 / 突破前均量（不是末日单日量，避免偶然单日缩量）
    st.dryup_ratio = v_last / vol_ma
    if st.dryup_ratio > vol_dryup_ratio:
        st.reason = "not_dryup"
        return st

    # ---- 4) 放量突破前高 ----
    if not close[i] > st.breakout_high * (1 + breakout_buffer):
        st.reason = "no_breakout"
        return st
    st.breakout_mult = float(volume[i]) / vol_ma
    if st.breakout_mult < breakout_vol_mult:
        st.reason = "breakout_no_volume"
        return st

    # ---- 5) 形态质量分（末次回调浅 / 量缩得多 / 涨幅强 → 分高）----
    st.score = float(np.clip(
        100.0 - st.last_contraction * 100.0 * 0.5
        - st.vol_ratio * 20.0
        + min(advance, 1.0) * 10.0
        - st.breakout_mult * 2.0, 0.0, 100.0))
    st.valid = True
    st.reason = "vcp_breakout"
    return st


def vcp_states(df: pd.DataFrame, **kwargs) -> list[VcpState]:
    """整段序列逐日判定（一致性检查 / 指标展示用；策略只需调用 `vcp_state_at`）。"""
    return [vcp_state_at(df, i, **kwargs) for i in range(len(df))]


@dataclass
class ExitState:
    """持有期的卖出判定（每个调仓日对已持有票调用）。"""
    should_exit: bool = False
    reason: str = ""
    close: float = 0.0
    ma20: float = 0.0
    ma50: float = 0.0
    vol_mult: float = 0.0
    day_change: float = 0.0
    stop: float = 0.0


def exit_state_at(df: pd.DataFrame, i: int, *, stop: float,
                  use_ma: bool = True, ma_short: int = 20, ma_long: int = 50,
                  use_stall: bool = True, stall_vol_mult: float = 1.5,
                  stall_max_gain: float = 0.01,
                  vol_ma_period: int = 50) -> ExitState:
    """持有期卖出判定（纯计算、因果只用截至 i 的数据）。

    卖出条件（**按序**判定，先命中即走，理由进 `reason` 供归因）：
      1. **跌破止损位**：close[i] < stop（stop = 建仓日的末次收缩低点，策略记在 meta）；
      2. **放量滞涨**（use_stall）：量 ≥ vol_ma × stall_vol_mult 且
         当日涨幅 ≤ stall_max_gain（含收跌）——大量却推不动价，供需转弱；
         V3 起**先于均线判定**（V2 顺序为 stop→MA→stall，实测 stall 是正贡献、
         MA20 是主要拖累，故让 stall 先触发，详见 docs/vcp-strategy-proposal.md §5.1.2）；
      3. **趋势走坏**（use_ma）：close[i] < MA(short) 或 close[i] < MA(long)。

    ⚠️ 这里**不模拟盘中触发价**（不看 high/low 触止损），只用收盘判定，与回测的
    收盘调仓口径一致；真实止损单需改成交模型，不在本内核范围。
    """
    st = ExitState(stop=float(stop))
    if df is None or i < 0 or i >= len(df):
        st.reason = "no_data"
        return st
    cols = _cols(df, ("close", "volume"))
    close, volume = cols["close"], cols["volume"]
    if not np.isfinite(close[i]):
        st.reason = "no_bar"
        return st
    st.close = float(close[i])

    # 1) 止损位
    if np.isfinite(stop) and stop > 0 and close[i] < stop:
        st.should_exit = True
        st.reason = "stop_loss"
        return st

    def _ma_of(series: np.ndarray, n: int, at: int) -> float:
        seg = series[max(0, at - n + 1):at + 1]
        seg = seg[np.isfinite(seg)]
        return float(seg.mean()) if seg.size >= max(2, n // 2) else float("nan")

    # 2) 放量滞涨：量能足够但价格推不动。
    # ⚠️ V3 起**先于均线判定**（V2 是 stop→MA20→MA50→stall，stall 排最后）：
    # 实测 V2 报告里 stall 卖出 153 笔胜率 58%、盈亏 +6.3 万（正贡献），
    # MA20 卖出 94 笔胜率仅 17%、−4.0 万（主要拖累）——stall 排最后会让
    # 很多票在 stall 信号出现前就被 MA 抢先卖掉。让正贡献信号先触发。
    if use_stall and i > 0 and np.isfinite(close[i - 1]):
        vol_ma = _ma_of(volume, vol_ma_period, i - 1)
        if np.isfinite(vol_ma) and vol_ma > 0 and np.isfinite(volume[i]):
            st.vol_mult = float(volume[i]) / vol_ma
            st.day_change = float(close[i]) / float(close[i - 1]) - 1.0
            if st.vol_mult >= stall_vol_mult and st.day_change <= stall_max_gain:
                st.should_exit = True
                st.reason = "stall_on_volume"
                return st

    # 3) 趋势走坏：跌破短/长均线（stall 不触发时才判）
    if use_ma:
        st.ma20, st.ma50 = _ma_of(close, ma_short, i), _ma_of(close, ma_long, i)
        if np.isfinite(st.ma20) and close[i] < st.ma20:
            st.should_exit = True
            st.reason = "below_ma_short"
            return st
        if np.isfinite(st.ma50) and close[i] < st.ma50:
            st.should_exit = True
            st.reason = "below_ma_long"
            return st

    st.reason = "hold"
    return st
