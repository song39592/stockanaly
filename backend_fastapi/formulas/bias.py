# -*- coding: utf-8 -*-
"""BIAS 乖离率回归 —— **中立纯计算内核**。

供 `strategies/bias_revert.py` 使用。指标侧没有 BIAS 副图，本内核只服务策略，
但口径仍只有这一份（不在策略里另写 rolling）。均线复用
`formulas.market.moving_average`，依赖方向恒为「策略 → formulas」。

## 口径（逐条写死）

* `bias[t] = (close[t] − MA(close, N)[t]) / MA(close, N)[t]`；
  窗口不足或 `MA=0` → NaN（不猜、不填 0）。
* **超卖区**：`bias <= buy_bias`（`buy_bias` 必须为负）。
* **入场**：`bias[t] > buy_bias` 且 `bias[t−1] <= buy_bias`——
  负乖离后**回升穿越**才买，不是"正在超卖就买"。
* **退出**：`bias[t] >= sell_bias`（`sell_bias` 必须为正）→ `exit_bias_take`；
  可选趋势退出：已持有票跌破 `MA(trend_period)` → `exit_trend_break`；
  `exit_` 为两者并集（且排除同日入场），供策略层分别归因。
* **MA200 入场/退出可拆开**：`use_trend_filter` 为总开关（向后兼容），
  `use_trend_entry` / `use_trend_exit` 为 `None` 时跟随总开关，可单独指定以定位
  趋势过滤到底在哪一端起作用；只要任一端开启，均线预热与 `valid` 口径不变。
* **状态**：入场进、退出出，中间持有；同日既入又出以入场优先。
* **strength** = `max(0, −bias)`：负乖离越深排序越靠前；回到均值附近后
  强度趋 0，自然让位给更深的新超卖候选。
* 所有判定只用 ≤ t 的数据，引擎 t+1 执行。
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from .market import moving_average


@dataclass(frozen=True)
class BiasStates:
    state: np.ndarray      # bool：目标多头状态（入场进、退出出，中间持有）
    entry: np.ndarray      # bool：负乖离后回升穿越阈值的入场事件
    exit_: np.ndarray      # bool：正乖离 / 趋势破位的退出事件（两者并集）
    strength: np.ndarray   # float32：负乖离深度，供组合内排序
    valid: np.ndarray      # bool：序列是否判得出来（预热段 False）
    bias: np.ndarray       # float32：BIAS 序列，供 meta 诊断
    exit_bias_take: np.ndarray = None   # bool：正乖离达标退出（供 exit_reason 归因）
    exit_trend_break: np.ndarray = None # bool：跌破趋势均线退出（供 exit_reason 归因）


def bias_series(close, period: int = 20) -> pd.Series:
    """返回 BIAS 序列 `(close − MA_N) / MA_N`，MA=0 或预热段为 NaN。"""
    s = pd.Series(close).astype(float)
    ma = moving_average(s, int(period))
    with np.errstate(divide="ignore", invalid="ignore"):
        bias = (s - ma) / ma.replace(0, np.nan)
    return bias.replace([np.inf, -np.inf], np.nan)


def bias_states(close, *, period: int = 20, buy_bias: float = -0.08,
                sell_bias: float = 0.08, trend_period: int = 200,
                use_trend_filter: bool = True,
                use_trend_entry: bool | None = None,
                use_trend_exit: bool | None = None) -> BiasStates:
    """算 BIAS 回归状态；参数方向写死，避免把"负乖离买"静默写成追高。"""
    buy = float(buy_bias)
    sell = float(sell_bias)
    if not buy < 0:
        raise ValueError(f"buy_bias 必须为负数，收到 {buy_bias}")
    if not sell > 0:
        raise ValueError(f"sell_bias 必须为正数，收到 {sell_bias}")
    entry_on = bool(use_trend_entry) if use_trend_entry is not None else bool(use_trend_filter)
    exit_on = bool(use_trend_exit) if use_trend_exit is not None else bool(use_trend_filter)
    use_ma = entry_on or exit_on

    s = pd.Series(close).astype(float)
    T = len(s)
    if T == 0:
        zb = np.zeros(0, dtype=bool)
        zf = np.zeros(0, dtype=np.float32)
        return BiasStates(state=zb, entry=zb, exit_=zb, strength=zf,
                          valid=zb, bias=zf, exit_bias_take=zb,
                          exit_trend_break=zb)

    bias = bias_series(s, int(period))
    oversold = bias <= buy
    back = (bias > buy) & oversold.shift(1, fill_value=False)
    out = bias >= sell

    valid = bias.notna()
    trend_ok = pd.Series(True, index=s.index)
    if use_ma:
        ma_trend = moving_average(s, int(trend_period))
        trend_ok = s > ma_trend
        valid = valid & ma_trend.notna()

    if entry_on:
        back = back & trend_ok
    back = back.to_numpy(dtype=bool) & valid.to_numpy(dtype=bool)
    bias_out = out.to_numpy(dtype=bool) & valid.to_numpy(dtype=bool)
    trend_break = np.zeros(T, dtype=bool)
    if exit_on:
        trend_break = (~trend_ok).to_numpy(dtype=bool) & valid.to_numpy(dtype=bool)
    out_arr = bias_out | trend_break

    # 同日既判入场又判退出时以入场优先（否则刚建仓就卖，白付一次成本）
    out_only = out_arr & ~back
    exit_bias_take = bias_out & ~back
    exit_trend_break = trend_break & ~back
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

    strength = np.nan_to_num(np.clip(-bias.to_numpy(dtype=np.float32), 0.0, None),
                             nan=0.0, posinf=0.0, neginf=0.0)
    bias_arr = np.nan_to_num(bias.to_numpy(dtype=np.float32),
                             nan=0.0, posinf=0.0, neginf=0.0)
    return BiasStates(state=state, entry=back, exit_=out_only,
                      strength=strength, valid=valid.to_numpy(dtype=bool),
                      bias=bias_arr, exit_bias_take=exit_bias_take,
                      exit_trend_break=exit_trend_break)


__all__ = ["BiasStates", "bias_series", "bias_states"]
