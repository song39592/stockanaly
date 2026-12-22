# -*- coding: utf-8 -*-
"""均值回归族振荡器序列 + 超卖反弹状态机 —— **中立纯计算内核**。

`indicators/boll.py` / `rsi.py` / `kdj.py` 与 `strategies/mean_revert.py`
共用这里的序列，依赖方向恒为「指标 → formulas ← 策略」。
三个指标的公式从各自文件**原样搬来**（数值逐位一致，`_golden.json` 无需更新）；
CCI 没有副图指标，内核只服务策略，但同样只有这一份实现。

## 序列口径（逐条写死）

* BOLL：`mid=rolling(period).mean()`，`std=rolling(period).std(ddof=0)`（总体标准差，
  经典布林定义），上下轨 = mid ± mult×std。
* RSI：`delta=close.diff()`，涨跌分别取正/负部分，Wilder 平滑
  `ewm(alpha=1/period, adjust=False)`，`RSI=100−100/(1+avg_gain/avg_loss)`。
* KDJ：`RSV=(close−low_n)/(high_n−low_n)×100`（高低相等的一字板置 50），
  K/D 各用固定 1/3 平滑（`ewm(alpha=1/3, adjust=False)`），`J=3K−2D`。
* CCI：`TP=(high+low+close)/3`，`MA=rolling(period).mean(TP)`，
  `MD=rolling(period).mean(|TP−MA|)`（窗口内逐点对各自窗口均值的绝对偏离），
  `CCI=(TP−MA)/(0.015×MD)`；MD=0 → NaN（不猜）。

## 状态机口径

超卖后**回升穿越阈值**才算入场（不是「处于超卖就买」）：
`t-1` 在超卖区、`t` 回到阈值之上。退出为超买（或 KDJ 死叉），
可选 MA 趋势过滤：入场需在长期均线之上，已持有票跌破也退出。
事件驱动推进状态（金叉进、退出事件出），中间逐日维持，不做逐票逐日 Python 循环。
所有判定只用 ≤ t 的数据，引擎 t+1 执行。
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from .market import moving_average


def boll_series(close, period: int = 20, mult: float = 2.0):
    """返回 `(mid, upper, lower)`，三个等长 Series。"""
    s = pd.Series(close).astype(float)
    p = max(2, int(period))
    mid = s.rolling(p).mean()
    std = s.rolling(p).std(ddof=0)
    upper = mid + float(mult) * std
    lower = mid - float(mult) * std
    return mid, upper, lower


def rsi_series(close, period: int = 14) -> pd.Series:
    s = pd.Series(close).astype(float)
    p = max(2, int(period))
    delta = s.diff()
    gain = delta.where(delta > 0, 0.0)
    loss = -delta.where(delta < 0, 0.0)
    avg_gain = gain.ewm(alpha=1 / p, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / p, adjust=False).mean()
    rs = avg_gain / avg_loss
    return 100 - 100 / (1 + rs)


def kdj_series(high, low, close, period: int = 9):
    """返回 `(k, d, j)`，三个等长 Series。"""
    h = pd.Series(high).astype(float)
    l = pd.Series(low).astype(float)
    c = pd.Series(close).astype(float)
    p = max(2, int(period))
    low_n = l.rolling(p).min()
    high_n = h.rolling(p).max()
    denom = high_n - low_n
    rsv = (c - low_n) / denom * 100.0
    rsv = rsv.where(denom != 0, 50.0)
    k = rsv.ewm(alpha=1.0 / 3.0, adjust=False).mean()
    d = k.ewm(alpha=1.0 / 3.0, adjust=False).mean()
    j = 3.0 * k - 2.0 * d
    return k, d, j


def cci_series(high, low, close, period: int = 14) -> pd.Series:
    h = pd.Series(high).astype(float)
    l = pd.Series(low).astype(float)
    c = pd.Series(close).astype(float)
    p = max(2, int(period))
    tp = (h + l + c) / 3.0
    ma = tp.rolling(p).mean()
    md = tp.rolling(p).apply(lambda x: np.abs(x - x.mean()).mean(), raw=True)
    with np.errstate(divide="ignore", invalid="ignore"):
        cci = (tp - ma) / (0.015 * md)
    return cci.replace([np.inf, -np.inf], np.nan)


@dataclass(frozen=True)
class ReversionStates:
    state: np.ndarray      # bool：目标多头状态（入场进、退出出，中间持有）
    entry: np.ndarray      # bool：回升穿越阈值的入场事件
    exit_: np.ndarray      # bool：超买 / 死叉 / 跌破均线的退出事件
    strength: np.ndarray   # float32：距中轴距离，供组合内排序
    valid: np.ndarray      # bool：序列是否判得出来（预热段 False）


def reversion_states(close, high=None, low=None, *, signal: str = "rsi",
                     period: int = 14, boll_mult: float = 2.0,
                     oversold: float = 20.0, overbought: float = 80.0,
                     cci_level: float = -100.0, cci_exit: float = 100.0,
                     trend_period: int = 200,
                     use_trend_filter: bool = True) -> ReversionStates:
    """算超卖反弹状态矩阵；`high`/`low` 仅 kdj/cci 需要，缺失时该信号全不触发。"""
    sig = str(signal).strip().lower()
    if sig not in ("boll", "rsi", "kdj", "cci"):
        raise ValueError(f"未知均值回归信号: {signal}")

    s = pd.Series(close).astype(float)
    T = len(s)
    if T == 0:
        z = np.zeros(0, dtype=bool)
        zf = np.zeros(0, dtype=np.float32)
        return ReversionStates(z, z, z, zf, z)

    if sig == "boll":
        mid, upper, lower = boll_series(s, period, boll_mult)
        under = s <= lower
        back = (s > lower) & under.shift(1, fill_value=False)
        out = s >= upper
        dist = ((mid - s) / mid).abs()
        valid = mid.notna() & upper.notna() & lower.notna()
    elif sig == "rsi":
        r = rsi_series(s, period)
        under = r < float(oversold)
        back = (r >= float(oversold)) & under.shift(1, fill_value=False)
        out = r >= float(overbought)
        dist = ((50.0 - r) / 50.0).abs()
        valid = r.notna()
    elif sig == "kdj":
        if high is None or low is None:
            z = np.zeros(T, dtype=bool)
            zf = np.zeros(T, dtype=np.float32)
            return ReversionStates(z, z, z, zf, z)
        k, d, _j = kdj_series(high, low, s, period)
        under = k < float(oversold)
        back = (k >= float(oversold)) & under.shift(1, fill_value=False)
        death = (k < d) & (k.shift(1) >= d.shift(1))
        out = (k >= float(overbought)) | death
        dist = ((50.0 - k) / 50.0).abs()
        valid = k.notna() & d.notna()
    else:  # cci
        if high is None or low is None:
            z = np.zeros(T, dtype=bool)
            zf = np.zeros(T, dtype=np.float32)
            return ReversionStates(z, z, z, zf, z)
        c = cci_series(high, low, s, period)
        under = c < float(cci_level)
        back = (c >= float(cci_level)) & under.shift(1, fill_value=False)
        out = c >= float(cci_exit)
        dist = (c / 100.0).abs()
        valid = c.notna()

    trend_ok = pd.Series(True, index=s.index)
    if use_trend_filter:
        ma = moving_average(s, int(trend_period))
        trend_ok = s > ma
        valid = valid & ma.notna()

    back = (back & trend_ok).to_numpy(dtype=bool) & valid.to_numpy(dtype=bool)
    out_arr = out.to_numpy(dtype=bool) | (
        (~trend_ok).to_numpy(dtype=bool) if use_trend_filter else False)
    out_arr = out_arr & valid.to_numpy(dtype=bool)

    # 同日既判入场又判退出时以入场优先（否则刚建仓就卖，白付一次成本）
    out_only = out_arr & ~back
    state = np.zeros(T, dtype=bool)
    active = False
    start = 0
    for i in np.flatnonzero(back | out_only):
        i = int(i)
        if active and i > start:
            state[start:i] = True
        active = bool(back[i])
        start = i
    if active and start < T:
        state[start:] = True

    strength = np.nan_to_num(dist.to_numpy(dtype=np.float32),
                             nan=0.0, posinf=0.0, neginf=0.0)
    return ReversionStates(state=state, entry=back, exit_=out_only,
                           strength=strength, valid=valid.to_numpy(dtype=bool))


__all__ = ["boll_series", "rsi_series", "kdj_series", "cci_series",
           "ReversionStates", "reversion_states"]
