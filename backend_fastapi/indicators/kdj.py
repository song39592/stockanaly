# -*- coding: utf-8 -*-
"""KDJ（下方副图，摆动类：K / D / J）。

数据只通过 data.get_ohlcv 获取，本文件不直接碰存储层（见 ARCHITECTURE.md §3）。

RSV 窗口由 period 决定（默认 9）；K、D 用固定的 1/3 平滑（2/3 前值 + 1/3 当前），
与通达信 KDJ 一致：K=2/3·K_pre+1/3·RSV，D=2/3·D_pre+1/3·K，J=3K-2D。
计算已下沉到 `formulas/oscillators.py`（与策略 `mean_revert` 同一份内核）——
本文件只做展示包装。
"""
from __future__ import annotations

import pandas as pd

from .base import indicator, ParamSpec, series_line
from formulas.oscillators import kdj_series


@indicator(
    id="KDJ",
    name="KDJ",
    category="oscillator",
    panel="lower",
    params=[ParamSpec("period", "int", 9, 2, 100, label="周期")],
)
def kdj(df: pd.DataFrame, period=9) -> dict:
    period = int(period)
    k, d, j = kdj_series(df["high"], df["low"], df["close"], period)
    return {
        "series": [
            series_line("K", k),
            series_line("D", d),
            series_line("J", j),
        ]
    }
