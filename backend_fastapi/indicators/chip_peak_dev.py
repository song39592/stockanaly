# -*- coding: utf-8 -*-
"""峰位价偏离（下方副图）：峰位价相对**当日收盘价**的偏离程度（%）。

公式：``(峰位价 - 当日收盘价) / 当日收盘价 × 100``。

分母选当前价而非峰位价，理由：
  * 当前价是所有个股在同一时点的共同基准，横向比较不会被「峰位价本身高低」
    扭曲；峰位价低（低价股）时用它做分母会把同样的价差放大成巨大百分比。
  * 峰位价可能缺失（无有效分布），当前价始终有效；用当前价做分母更稳。
  * 读法直接：+20 = 最大筹码峰在当前价上方 20%（套牢盘），
    -20 = 在当前价下方 20%（支撑）。

峰位价走共用内核 `chip_peak_price_core`，与 `PEAKPX` / `COST` 同口径。
相对量纲（%），故 panel="lower"，不能画到主图。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .base import ParamSpec, indicator, series_line
from .chip_peak_price_core import peak_price_series
from .data import chip_rows_of, code_of


@indicator(
    id="PEAKDEV",
    name="峰位价偏离",
    category="chip",
    panel="lower",                   # 百分比（相对量纲）→ 独立副图
    params=[
        ParamSpec("formula", "choice", "tri_decay", label="筹码公式"),
    ],
)
def chip_peak_dev(df: pd.DataFrame, *, ctx=None,
                  formula: str = "tri_decay") -> dict:
    rows, frames = chip_rows_of(df, formula_id=formula, code=code_of(ctx))
    peak = peak_price_series(rows, frames.centers)
    close = df["close"].astype(float).to_numpy()

    dev = np.full(len(df), np.nan, dtype=float)
    valid = np.isfinite(peak) & np.isfinite(close) & (close > 0)
    dev[valid] = (peak[valid] - close[valid]) / close[valid] * 100.0
    return {"series": [series_line("峰位偏离%", pd.Series(dev, index=df.index))]}
