# -*- coding: utf-8 -*-
"""峰位价（主图叠加）：当日筹码分布中占比最高的分箱对应的价格。

与 `COST` 中的「峰位价」序列**同口径、同数值**，这里单独注册成一个指标，
便于只叠加峰位价一条线；计算走共用内核 `chip_peak_price_core`。

判据是「最胖的山」（占比最高），不是价格位置最高的山（后者是 `HTOP`）。
"""
from __future__ import annotations

import pandas as pd

from .base import ParamSpec, indicator, series_line
from .chip_peak_price_core import peak_price_series
from .data import chip_rows_of, code_of


@indicator(
    id="PEAKPX",
    name="峰位价",
    category="chip",
    panel="main",                    # 价格量纲 → 与 K 线共用价格轴
    params=[
        ParamSpec("formula", "choice", "tri_decay", label="筹码公式"),
    ],
)
def chip_peak_price(df: pd.DataFrame, *, ctx=None,
                    formula: str = "tri_decay") -> dict:
    rows, frames = chip_rows_of(df, formula_id=formula, code=code_of(ctx))
    peak = peak_price_series(rows, frames.centers)
    return {"series": [series_line("峰位价", pd.Series(peak, index=df.index))]}
