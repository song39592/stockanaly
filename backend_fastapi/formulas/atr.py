# -*- coding: utf-8 -*-
"""TR / ATR（Wilder 平滑）—— **中立纯计算内核**，DMI 与海龟共用单一来源。

口径逐条写死：
* `TR[t] = max(H[t]−L[t], |H[t]−C[t−1]|, |L[t]−C[t−1]|)`；
  首根无前收 → `H[t]−L[t]`（不是 NaN、也不是 0）。
* Wilder 平滑（RMA）：以连续 `period` 个有效值的算术平均作首个输出（下标
  `period−1`），其后 `out[t] = (out[t−1]·(p−1) + x[t]) / p`；
  中途遇 NaN 则重置计数，重新累积 `p` 个连续有效值再起算（不猜）。
* `atr_wilder` 即 `wilder_smooth(true_range(...), period)`。

只用 ≤ t 的数据，无前视。
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def true_range(high, low, close) -> pd.Series:
    """真实波幅 TR；首根无前收时取 `H−L`。"""
    h, l, c = (pd.Series(x).astype(float) for x in (high, low, close))
    prev = c.shift(1)
    tr = pd.concat([h - l, (h - prev).abs(), (l - prev).abs()], axis=1).max(axis=1)
    return tr.rename("tr")


def wilder_smooth(series, period: int) -> pd.Series:
    """Wilder 平滑：首个输出 = 前 `period` 个连续有效值的均值，其后 RMA 递推。"""
    s = pd.Series(series).astype(float)
    p = max(2, int(period))
    vals = s.to_numpy(dtype=float)
    out = np.full(len(vals), np.nan, dtype=float)
    prev = np.nan
    run: list[float] = []
    for i, v in enumerate(vals):
        if not np.isfinite(v):
            run = []
            prev = np.nan
            continue
        run.append(float(v))
        if len(run) == p:
            prev = float(np.mean(run))
            out[i] = prev
        elif len(run) > p:
            prev = (prev * (p - 1) + float(v)) / p
            out[i] = prev
    return pd.Series(out, index=s.index, name=s.name)


def atr_wilder(high, low, close, period: int = 14) -> pd.Series:
    """平均真实波幅 ATR（Wilder 口径）；首个有效下标 `period−1`。"""
    return wilder_smooth(true_range(high, low, close), period).rename("atr")


__all__ = ["true_range", "wilder_smooth", "atr_wilder"]
