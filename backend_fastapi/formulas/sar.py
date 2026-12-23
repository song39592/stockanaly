# -*- coding: utf-8 -*-
"""抛物线转向 SAR（Wilder Parabolic SAR）—— **中立纯计算内核**。

口径逐条写死（日线无盘中触线顺序，按收盘后可见的 H/L 判定）：
* 初始趋势由前两根收盘方向定：升则 `SAR[0]=L[0], EP=H[1]`，降则
  `SAR[0]=H[0], EP=L[1]`，`AF=step`。
* 对每根 `t≥1`，先算当日生效的 `sar[t] = SAR[t−1] + AF·(EP − SAR[t−1])`，
  并约束：升态不低于前两根最高价（取 `t−1`、`t−2` 中存在者），
  降态不高于前两根最低价。
* 若升态 `L[t] < sar[t]` 或降态 `H[t] > sar[t]` → 翻转：`trend[t]` 反向，
  `flip_up/flip_down[t]=True`，下一根起 `sar_next[t]=原 EP`、`EP=当日反向极值`、
  `AF` 重置为 `step`；否则若创极值则 `EP` 更新且 `AF=min(AF+step, max_af)`，
  `sar_next[t]=sar[t]`。
* `sar[t]` 是**当日盘中所用**的止损线（触发翻转的阈值），`sar_next[t]` 是
  **t+1 生效**的止损线；`trend[t]` 为处理完第 t 根后的趋势状态
  （True=升，SAR 在价格下方）。策略据此在 t+1 执行，无前视。
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class SarResult:
    sar: pd.Series        # 当日生效 SAR（翻转判定用）
    sar_next: pd.Series   # t+1 生效 SAR
    trend: np.ndarray     # bool：处理完当日后的趋势，True=多头（升）
    flip_up: np.ndarray   # bool：当日由降转升
    flip_down: np.ndarray # bool：当日由升转降
    af: pd.Series         # 当日结束后的加速因子
    ep: pd.Series         # 当日结束后的极值点


def sar_wilder(high, low, close=None, *, step: float = 0.02,
               max_af: float = 0.2) -> SarResult:
    """Wilder SAR；输入等长 high/low/close（close 仅用于定初始趋势）。"""
    h = pd.Series(high).astype(float)
    l = pd.Series(low).astype(float)
    c = pd.Series(close).astype(float) if close is not None else h
    idx = h.index
    hh, ll, cc = h.to_numpy(dtype=float), l.to_numpy(dtype=float), c.to_numpy(dtype=float)
    n = len(hh)

    sar = np.full(n, np.nan, dtype=float)
    sar_next = np.full(n, np.nan, dtype=float)
    trend = np.zeros(n, dtype=bool)
    flip_up = np.zeros(n, dtype=bool)
    flip_down = np.zeros(n, dtype=bool)
    af_arr = np.full(n, np.nan, dtype=float)
    ep_arr = np.full(n, np.nan, dtype=float)
    if n < 2:
        return SarResult(pd.Series(sar, index=idx), pd.Series(sar_next, index=idx),
                         trend, flip_up, flip_down,
                         pd.Series(af_arr, index=idx), pd.Series(ep_arr, index=idx))

    stp = max(0.001, float(step))
    cap = max(stp, float(max_af))
    up = bool(cc[1] > cc[0])
    s = ll[0] if up else hh[0]
    ep = hh[1] if up else ll[1]
    af = stp
    sar[0] = s
    sar_next[0] = s
    trend[0] = up
    af_arr[0] = af
    ep_arr[0] = ep

    for t in range(1, n):
        cand = s + af * (ep - s)
        if up:
            floor = max(hh[t - 1], hh[t - 2]) if t >= 2 else hh[t - 1]
            cur = max(cand, floor) if np.isfinite(cand) else floor
            flipped = ll[t] < cur
        else:
            ceil = min(ll[t - 1], ll[t - 2]) if t >= 2 else ll[t - 1]
            cur = min(cand, ceil) if np.isfinite(cand) else ceil
            flipped = hh[t] > cur
        sar[t] = cur
        if flipped:
            up = not up
            if up:
                flip_up[t] = True
            else:
                flip_down[t] = True
            s = ep
            ep = ll[t] if up else hh[t]
            af = stp
        else:
            s = cur
            if up and hh[t] > ep:
                ep = hh[t]
                af = min(af + stp, cap)
            elif (not up) and ll[t] < ep:
                ep = ll[t]
                af = min(af + stp, cap)
        sar_next[t] = s
        trend[t] = up
        af_arr[t] = af
        ep_arr[t] = ep

    return SarResult(sar=pd.Series(sar, index=idx, name="sar"),
                     sar_next=pd.Series(sar_next, index=idx, name="sar_next"),
                     trend=trend, flip_up=flip_up, flip_down=flip_down,
                     af=pd.Series(af_arr, index=idx, name="af"),
                     ep=pd.Series(ep_arr, index=idx, name="ep"))


__all__ = ["SarResult", "sar_wilder"]
