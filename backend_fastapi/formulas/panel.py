# -*- coding: utf-8 -*-
"""横截面面板的**共用纯算子** —— 供 `formulas/alpha191.py`、`formulas/rpv.py` 复用。

口径逐条写死（同一算子只允许一份实现）：
* `panel_from_bars`：从 `{code: DataFrame}` 抽出日期×代码面板，按日期排序；
* `ts_corr`：逐票时间序列滚动 Pearson，窗口不足 → NaN，分母为 0 → NaN；
* `cross_rank`：当日横截面百分位排名（0~1），NaN 不参与排名、仍返回 NaN；
* `cross_z`：当日横截面 z 标准化（ddof=0），std=0 → NaN。
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def cross_rank(frame: pd.DataFrame) -> pd.DataFrame:
    """当日横截面百分位排名（0~1）；NaN 不参与排名、仍返回 NaN。"""
    return frame.rank(axis=1, pct=True)


def cross_z(frame: pd.DataFrame) -> pd.DataFrame:
    """当日横截面 z 标准化（`ddof=0`）；std=0 / 不足 2 只有效票 → NaN。"""
    mean = frame.mean(axis=1)
    std = frame.std(axis=1, ddof=0).replace(0, np.nan)
    return frame.sub(mean, axis=0).div(std, axis=0)


def panel_from_bars(bars: dict, field: str) -> pd.DataFrame:
    """从 `{code: DataFrame}` 抽出同一字段的日期×代码面板。"""
    series = {str(code): df[field] for code, df in bars.items()
              if df is not None and not getattr(df, "empty", True) and field in df.columns}
    return pd.DataFrame(series).sort_index()


def ts_corr(a: pd.DataFrame, b: pd.DataFrame, window: int) -> pd.DataFrame:
    """逐票时间序列滚动 Pearson（按列对齐）；窗口不足 / 分母为 0 → NaN。"""
    w = max(2, int(window))
    cov = a.rolling(w, min_periods=w).cov(b)
    sa = a.rolling(w, min_periods=w).std()
    sb = b.rolling(w, min_periods=w).std()
    denom = (sa * sb).replace(0, np.nan)
    return cov / denom


__all__ = ["panel_from_bars", "ts_corr", "cross_rank", "cross_z"]
