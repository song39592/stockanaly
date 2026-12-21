# -*- coding: utf-8 -*-
"""MACD（下方副图，线 + 柱）。

数据只通过 data.get_ohlcv 获取，本文件不直接碰存储层（见 ARCHITECTURE.md §3）。
计算已下沉到 `formulas/macd.py`（与策略 `macd` 同一份内核）——
本文件只做取数与展示包装，副图看到的线与策略选股用的数天然一致。
"""
from __future__ import annotations

import pandas as pd

from .base import indicator, ParamSpec, series_line, series_bar
from formulas.macd import macd_series


@indicator(
    id="MACD",
    name="MACD",
    category="trend",
    panel="lower",
    params=[
        ParamSpec("fast", "int", 12, 2, 60, label="快线周期"),
        ParamSpec("slow", "int", 26, 5, 120, label="慢线周期"),
        ParamSpec("signal", "int", 9, 2, 60, label="信号周期"),
    ],
)
def macd(df: pd.DataFrame, fast=12, slow=26, signal=9) -> dict:
    dif, dea, hist = macd_series(df["close"], fast, slow, signal)
    return {
        "series": [
            series_line("DIF", dif),
            series_line("DEA", dea),
            series_bar("MACD", hist),
        ]
    }
