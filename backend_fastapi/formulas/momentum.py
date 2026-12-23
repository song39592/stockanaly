# -*- coding: utf-8 -*-
"""横截面价格动量 —— **中立纯计算内核**（P3-2 个股组合轮动）。

口径逐条写死：
* `momentum[t] = close[t] / close[t−window] − 1`（`window` 日区间收益率）；
  支持 Series（单票）与 DataFrame（日期×代码面板），两者同一份公式；
* 窗口不足 / `close[t−window] = 0` / 非有限值 → NaN（不猜、不填 0）；
* 只用 ≤ t 的数据，引擎 t+1 执行，无前视。
"""
from __future__ import annotations

import pandas as pd

from .panel import panel_from_bars


def momentum(close, *, window: int = 60):
    """`window` 日价格动量（区间收益率）；Series 或 DataFrame 同口径。"""
    w = max(1, int(window))
    s = close.astype(float)
    prev = s.shift(w)
    denom = prev.where(prev != 0)
    return (s / denom - 1.0).replace([float("inf"), float("-inf")], float("nan"))


def momentum_scores(bars: dict, *, window: int = 60) -> pd.DataFrame:
    """由 `{code: DataFrame}` 返回日期×代码的动量面板（越大越强）。"""
    close = panel_from_bars(bars, "close")
    if close.empty:
        return close
    return momentum(close, window=window).reindex(
        index=close.index, columns=close.columns)


__all__ = ["momentum", "momentum_scores"]
