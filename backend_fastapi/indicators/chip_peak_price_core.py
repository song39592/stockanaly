# -*- coding: utf-8 -*-
"""筹码峰位价的**单一计算入口**（不含 @indicator，供多个指标共用）。

口径与 `COST` 指标原有的「峰位价」一致：取当日筹码分布中**占比最高的分箱**
（最胖的那座山）的中心价格。不是价格位置最高的峰（那是 `HTOP`）。

单独抽成模块的原因：峰位价指标与峰位偏离指标必须共用同一份实现，
否则两处各写一遍 `argmax`，迟早算出两个不同的数且都不报错。
"""
from __future__ import annotations

import numpy as np


def peak_price_series(rows: np.ndarray, centers: np.ndarray) -> np.ndarray:
    """按日期返回峰位价；无有效分布的行返回 NaN（与 `COST` 原行为一致）。"""
    out = np.full(len(rows), np.nan, dtype=float)
    for i, row in enumerate(rows):
        if np.all(np.isnan(row)):
            continue
        out[i] = float(centers[int(np.argmax(row))])
    return out
