# -*- coding: utf-8 -*-
"""双均线交叉（金叉 / 死叉）+ 入场过滤 —— **中立纯计算内核**。

供 `strategies/ma_cross.py` 使用，与指标侧共用 `formulas.market.moving_average`
这一份均线口径（不在本文件另写 rolling）。依赖方向恒为「策略 → formulas」。

## 口径（逐条写死）

* **原始多头**：`raw_bull[t] = MA(fast)[t] > MA(slow)[t]`（预热段一律 False）。
* **金叉 / 死叉**：`cross_up = raw_bull[t] & ~raw_bull[t-1]`、
  `cross_down = ~raw_bull[t] & raw_bull[t-1]`（`raw_bull[-1] = False`）。
* **状态**：金叉进入多头、死叉退出，中间逐日维持（不是每天重选）——
  这正是 `strategies/macd.py` 的状态语义。
* **入场过滤（只作用于金叉那一刻）**：
  * 量能：`volume[t] > vol_mult × MA(volume, vol_ma_period)[t]`
    （放量确认；均线复用 `moving_average`，与价格均线同口径）；
  * 趋势：`close[t] > MA(trend_period)[t]`（长期均线之上才做多）。
  过滤不通过的金叉**不建仓**，要等下一次金叉；已建仓的票不受过滤影响，
  一直持有到死叉。这样过滤不会把持仓逐日打散、人为制造换手。
* **无前视**：第 t 日的所有判定只用 ≤ t 的数据；策略信号由引擎在 t+1 执行
  （见 `strategies/core/base.py` 与 `data.load_bars_raw_for` 的隔日成交口径）。
* **strength**：`(MA(fast) - MA(slow)) / MA(slow)` 的绝对值，供组合内排序；
  同强度时由调用方按代码序 stable 排序，保证可复现。
* **vol_ratio**：`volume[t] / MA(volume)[t]`，仅作诊断因子落进 meta；
  过滤关闭时全 0，不产生无意义数值。

⚠️ `slow <= fast` 时直接夹到 `fast + 1`：双均线交叉要求快慢有序，
静默夹取比让两条线反过来产生「反向金叉」安全（参数面板不会有这种组合，
但直接调内核时必须确定行为）。
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from .market import moving_average


@dataclass(frozen=True)
class CrossStates:
    state: np.ndarray      # bool：经过入场过滤后的目标多头状态（金叉进、死叉出）
    raw_bull: np.ndarray   # bool：未经过滤的纯均线多头
    cross_up: np.ndarray   # bool：金叉事件日
    cross_down: np.ndarray # bool：死叉事件日
    strength: np.ndarray   # float32：排序强度
    vol_ratio: np.ndarray  # float32：量比（诊断用）
    valid: np.ndarray      # bool：窗口是否够（预热段 = False，不猜）


def ma_cross_states(close, volume=None, *, fast: int = 5, slow: int = 20,
                    vol_ma_period: int = 20, vol_mult: float = 1.5,
                    use_volume_filter: bool = True, trend_period: int = 200,
                    use_trend_filter: bool = False) -> CrossStates:
    """算双均线状态矩阵；输入等长的 close / volume 序列，输出等长 numpy 数组。

    `volume=None` 且 `use_volume_filter=True` 时量能过滤退化为「不通过」
    （没有任何金叉能建仓）——调用方应先确认列存在，不要把缺列当空值。
    """
    s = pd.Series(close).astype(float)
    f = max(2, int(fast))
    sl = max(f + 1, int(slow))
    T = len(s)
    if T == 0:
        z = np.zeros(0, dtype=bool)
        zf = np.zeros(0, dtype=np.float32)
        return CrossStates(z, z, z, z, zf, zf, z)

    ma_f = moving_average(s, f)
    ma_s = moving_average(s, sl)
    valid = (ma_f.notna() & ma_s.notna()).to_numpy(dtype=bool)
    raw_bull = (ma_f > ma_s).fillna(False).to_numpy(dtype=bool)

    prev = np.concatenate(([False], raw_bull[:-1]))
    cross_up = raw_bull & ~prev & valid
    cross_down = ~raw_bull & prev & valid

    # ---- 入场过滤：量能 ----
    vol_ratio = np.zeros(T, dtype=np.float32)
    vol_ok = np.ones(T, dtype=bool)
    if use_volume_filter:
        if volume is None:
            vol_ok[:] = False
        else:
            v = pd.Series(volume).astype(float).reindex(s.index)
            vma = moving_average(v, int(vol_ma_period))
            with np.errstate(divide="ignore", invalid="ignore"):
                ratio = v / vma
            vol_ratio = np.nan_to_num(ratio.to_numpy(dtype=np.float32),
                                      nan=0.0, posinf=0.0, neginf=0.0)
            vol_ok = (ratio > float(vol_mult)).fillna(False).to_numpy(dtype=bool)

    # ---- 入场过滤：长期趋势 ----
    trend_ok = np.ones(T, dtype=bool)
    if use_trend_filter:
        ma_t = moving_average(s, int(trend_period))
        trend_ok = (s > ma_t).fillna(False).to_numpy(dtype=bool)

    entry = cross_up & vol_ok & trend_ok

    # ---- 事件驱动的状态推进（只遍历事件日，不逐日 Python 循环）----
    state = np.zeros(T, dtype=bool)
    active = False
    start = 0
    for i in np.flatnonzero(entry | cross_down):
        i = int(i)
        if active and i > start:
            state[start:i] = True
        active = bool(entry[i])       # entry 与 cross_down 互斥
        start = i
    if active and start < T:
        state[start:] = True

    with np.errstate(divide="ignore", invalid="ignore"):
        strength = ((ma_f - ma_s) / ma_s).abs()
    strength = np.nan_to_num(strength.to_numpy(dtype=np.float32),
                             nan=0.0, posinf=0.0, neginf=0.0)

    return CrossStates(state=state, raw_bull=raw_bull, cross_up=cross_up,
                       cross_down=cross_down, strength=strength,
                       vol_ratio=vol_ratio, valid=valid)


__all__ = ["CrossStates", "ma_cross_states"]
