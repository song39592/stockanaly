# -*- coding: utf-8 -*-
"""量价突破族（四选一）—— 中立纯计算内核。

供 `strategies/vol_breakout.py` 使用。四种信号各判自己的条件，
**不继承 VCP 的形态门槛**（否则与 VCP 同池对照失去意义），
但复用 VCP 的因果摆动点与 `formulas.market.moving_average` 两份口径：
依赖方向恒为 `strategies → formulas`，内核之间复用不另写副本。

## 四种信号（逐条写死，判定只用 ≤ t 的数据）

* `long_breakout`：涨幅 ≥ min_gain 且量 ≥ MA(5)×vol_mult 且收盘 > 前 breakout_lookback 日高点。
* `dryup_breakout`：因果确认的横箱上沿被放量突破，箱宽 ≤ box_width_max、段内量萎缩 ≤ dryup_ratio。
* `dry_low`：量创 dry_window 日新低附近 + 价在低位，随后放量反弹（量比用 t−1 的均量，避突破日污染）。
* `vol_rise`：量价齐升连续 rise_days 日入场；放量滞涨（量 ≥ MA×stall_vol_mult 且涨幅 ≤ stall_max_gain）退出。

## 状态机

入场事件进入、退出事件离开，中间持有（不是每日重选）；事件驱动推进状态数组，
不做逐票逐日 Python 循环。退出统一为：止损价 `entry_close×(1−stop_pct)`、
最长持有 `max_hold` 日，以及 `vol_rise` 自带的放量滞涨。
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from .market import moving_average


@dataclass(frozen=True)
class VolBreakoutStates:
    state: np.ndarray      # bool：目标多头状态
    entry: np.ndarray      # bool：入场事件
    exit_: np.ndarray      # bool：退出事件（止损/到期/滞涨）
    strength: np.ndarray   # float32：组合内排序强度
    valid: np.ndarray      # bool：该点是否判得出来

    stop: np.ndarray       # float32：建仓后的止损位（供 meta 诊断）


_SIGNALS = ("long_breakout", "dryup_breakout", "dry_low", "vol_rise")


def vol_breakout_states(close, high=None, low=None, volume=None, *,
                        signal: str = "long_breakout",
                        min_gain: float = 0.03, vol_mult: float = 2.0,
                        breakout_lookback: int = 20,
                        box_window: int = 20, box_width_max: float = 0.10,
                        dryup_ratio: float = 0.70,
                        breakout_vol_mult: float = 1.5, buffer: float = 0.005,
                        dry_window: int = 60, dryup_abs: float = 1.2,
                        price_buffer: float = 1.05, rebound_vol_mult: float = 1.5,
                        rise_vol_mult: float = 1.2, rise_days: int = 2,
                        stall_vol_mult: float = 1.5, stall_max_gain: float = 0.01,
                        stop_pct: float = 0.08, max_hold: int = 20) -> VolBreakoutStates:
    """算量价突破状态矩阵；`high`/`low`/`volume` 缺失时按「判不出来」处理。"""
    sig = str(signal).strip().lower()
    if sig not in _SIGNALS:
        raise ValueError(f"未知量价突破信号: {signal}")

    s = pd.Series(close).astype(float)
    T = len(s)
    if T == 0:
        z = np.zeros(0, dtype=bool)
        zf = np.zeros(0, dtype=np.float32)
        return VolBreakoutStates(z, z, z, zf, z, zf)

    h = pd.Series(high).astype(float) if high is not None else s.copy()
    l = pd.Series(low).astype(float) if low is not None else s.copy()
    v = pd.Series(volume).astype(float) if volume is not None else pd.Series(np.nan, index=s.index)

    valid_base = s.notna() & v.notna()
    ret = s.pct_change(fill_method=None)
    vma5 = moving_average(v, 5)
    vma20 = moving_average(v, 20)

    if sig == "long_breakout":
        prior_high = h.shift(1).rolling(int(breakout_lookback)).max()
        entry = ((ret >= float(min_gain))
                 & (v >= vma5 * float(vol_mult))
                 & (s > prior_high)).fillna(False)
        strength = (v / vma5).replace([np.inf, -np.inf], np.nan)
        valid = valid_base & prior_high.notna() & vma5.notna()

    elif sig == "dryup_breakout":
        # 固定窗口横盘：前 box_window 日的高/低点构成箱体（只用 t 之前的数据）；
        # 窗口内量能末段/前段之比 ≤ dryup_ratio 即「缩量横盘」。
        # 用固定窗口而非「相邻两个 high pivot」：后者会把每一对相邻高点当箱体，
        # ceiling 被后续高点覆盖、突破日反而无箱体可依（实测踩过）。
        win = max(5, int(box_window))
        ceiling = h.shift(1).rolling(win).max()
        floor = l.shift(1).rolling(win).min()
        v_first = v.shift(1).rolling(win).mean()
        v_recent = v.shift(1).rolling(max(3, win // 3)).mean()
        seg_ratio = v_recent / v_first
        wide = ((ceiling - floor) / floor.replace(0, np.nan)) <= float(box_width_max)
        dry = seg_ratio <= float(dryup_ratio)
        entry = ((s > ceiling * (1.0 + float(buffer)))
                 & (v >= vma20 * float(breakout_vol_mult))
                 & wide & dry).fillna(False)
        strength = (v / vma20).replace([np.inf, -np.inf], np.nan)
        valid = valid_base & ceiling.notna() & floor.notna() & vma20.notna()

    elif sig == "dry_low":
        win = int(dry_window)
        vol_min = v.shift(1).rolling(win).min()
        low_min = l.shift(1).rolling(win).min()
        dry = v <= vol_min * float(dryup_abs)
        cheap = s <= low_min * float(price_buffer)
        # 反弹放量：量比用 t-1 的均量（避免突破日本身污染分母）
        vma_prev = vma5.shift(1)
        rebound = (v >= vma_prev * float(rebound_vol_mult)) & (s > s.shift(1))
        # 地量地价在前 lookback 日内出现过即可（反弹当日量已放大，不会再满足地量）；
        # 窗口用 dry_window 的 1/6（默认 10 日），太宽会把久远的地量也当入场背景。
        lookback = max(2, int(dry_window) // 6)
        was_dry = (dry & cheap).rolling(lookback, min_periods=1).max().shift(1, fill_value=False).astype(bool)
        entry = was_dry & rebound
        entry = entry.fillna(False)
        strength = (v / vma_prev).replace([np.inf, -np.inf], np.nan)
        valid = valid_base & vol_min.notna() & low_min.notna() & vma_prev.notna()

    else:  # vol_rise
        rise = ((s > s.shift(1)) & (v > v.shift(1))
                & (v >= vma20 * float(rise_vol_mult))).fillna(False)
        # 连续 rise_days 日满足：用滚动求和判全 1
        n = max(1, int(rise_days))
        run = rise.rolling(n).sum() == n
        entry = run.fillna(False)
        stall = ((v >= vma20 * float(stall_vol_mult))
                 & (ret <= float(stall_max_gain))).fillna(False)
        strength = rise.rolling(n).sum()
        valid = valid_base & vma20.notna()

    entry = entry.to_numpy(dtype=bool) & valid.to_numpy(dtype=bool)
    strength = np.nan_to_num(strength.to_numpy(dtype=np.float32),
                             nan=0.0, posinf=0.0, neginf=0.0)

    # 退出事件：止损（基于建仓日收盘）/ 最长持有；vol_rise 另有放量滞涨
    stall_arr = (stall.to_numpy(dtype=bool) if sig == "vol_rise"
                 else np.zeros(T, dtype=bool))
    exit_ev = np.zeros(T, dtype=bool)
    stop_level = np.zeros(T, dtype=np.float32)
    active = False
    entry_i = -1
    stop_price = float("nan")
    for i in range(T):
        stop_level[i] = stop_price if active else 0.0
        if active:
            hit_stop = np.isfinite(stop_price) and s.iloc[i] < stop_price
            expired = (i - entry_i) >= max(2, int(max_hold))
            if hit_stop or expired or stall_arr[i]:
                exit_ev[i] = True
                active = False
                stop_level[i] = 0.0
        if entry[i] and not active:
            active = True
            entry_i = i
            stop_price = float(s.iloc[i]) * (1.0 - float(stop_pct))
            exit_ev[i] = False       # 同日既入又出：以入场优先
            stop_level[i] = stop_price

    # 状态推进：入场进、退出出，中间持有
    state = np.zeros(T, dtype=bool)
    on = False
    start = 0
    for i in np.flatnonzero(entry | exit_ev):
        i = int(i)
        if on and i > start:
            state[start:i] = True
        on = bool(entry[i])
        start = i
    if on and start < T:
        state[start:] = True

    return VolBreakoutStates(state=state, entry=entry, exit_=exit_ev,
                             strength=strength, valid=valid.to_numpy(dtype=bool),
                             stop=stop_level.astype(np.float32))


__all__ = ["VolBreakoutStates", "vol_breakout_states", "_SIGNALS"]
