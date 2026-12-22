# -*- coding: utf-8 -*-
"""BOLL 布林带（主图叠加：中轨 / 上轨 / 下轨）。

数据只通过 data.get_ohlcv 获取，本文件不直接碰存储层（见 ARCHITECTURE.md §3）。
计算已下沉到 `formulas/oscillators.py`（与策略 `mean_revert` 同一份内核）——
本文件只做展示包装，副图看到的线与策略选股用的数天然一致。
"""
from __future__ import annotations

import pandas as pd

from .base import indicator, ParamSpec, series_line
from formulas.oscillators import boll_series


@indicator(
    id="BOLL",
    name="BOLL 布林带",
    category="volatility",
    panel="main",
    params=[
        ParamSpec("period", "int", 20, 2, 120, label="中轨周期"),
        ParamSpec("mult", "float", 2.0, 1.0, 4.0, label="倍数"),
    ],
)
def boll(df: pd.DataFrame, period=20, mult=2.0) -> dict:
    mid, upper, lower = boll_series(df["close"], period, mult)
    return {
        "series": [
            series_line("中轨", mid),
            series_line("上轨", upper),
            series_line("下轨", lower),
        ]
    }
