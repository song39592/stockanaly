# -*- coding: utf-8 -*-
"""RSI（下方副图，摆动类）。

数据只通过 data.get_ohlcv 获取，本文件不直接碰存储层（见 ARCHITECTURE.md §3）。
计算已下沉到 `formulas/oscillators.py`（与策略 `mean_revert` 同一份内核）——
本文件只做展示包装。
"""
from __future__ import annotations

import pandas as pd

from .base import indicator, ParamSpec, series_line
from formulas.oscillators import rsi_series


@indicator(
    id="RSI",
    name="RSI",
    category="oscillator",
    panel="lower",
    params=[ParamSpec("period", "int", 14, 2, 100, label="周期")],
)
def rsi(df: pd.DataFrame, period=14) -> dict:
    period = int(period)
    rsi_vals = rsi_series(df["close"], period)
    return {"series": [series_line(f"RSI{period}", rsi_vals)]}
