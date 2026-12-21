# -*- coding: utf-8 -*-
"""MACD 纯计算内核（DIF / DEA / 柱）—— 指标与策略共用同一份口径。

口径要点（改动前先读）：

* ``DIF = EMA(close, fast) - EMA(close, slow)``，EMA 用 pandas
  ``ewm(span=n, adjust=False).mean()``；
* ``DEA = EMA(DIF, signal)``，同样是 ``adjust=False``；
* ``MACD 柱 = (DIF - DEA) * 2``（通达信口径，与副图一致）；
* 三条序列与输入的 ``close`` **同索引、同长度**，预热段为非有限值，
  由调用方自行过滤（指标侧直接展示，策略侧用 ``np.isfinite`` 剔除）；
* 无副作用、不取数、不读库 —— 指标侧只做展示包装，策略侧直接拿同一份序列选股。

历史：原先 ``indicators/macd.py`` 与 ``strategies/macd.py`` 各写了一份 EMA/DIF/DEA，
两边虽都是 ``ewm(..., adjust=False)``、默认 12/26/9，数值本就一致，
但属于「同一口径两份实现」—— 改一处漏一处时两边会悄悄漂移且都不报错。
下沉到本文件后，副图看到的线与策略选股用的数天然是同一条。
"""
from __future__ import annotations

import pandas as pd


def macd_series(close: pd.Series, fast: int = 12, slow: int = 26,
                signal: int = 9) -> tuple[pd.Series, pd.Series, pd.Series]:
    """返回 ``(DIF, DEA, HIST)``，与 ``close`` 同索引。

    参数
    ----
    close : pd.Series
        收盘价（指标侧传 ``df["close"]``，策略侧传 ``df["close"].astype(float)``）。
    fast / slow / signal : int
        EMA 快 / 慢 / 信号周期，默认 12/26/9；范围校验由调用方负责。
    """
    ema_fast = close.ewm(span=int(fast), adjust=False).mean()
    ema_slow = close.ewm(span=int(slow), adjust=False).mean()
    dif = ema_fast - ema_slow
    dea = dif.ewm(span=int(signal), adjust=False).mean()
    hist = (dif - dea) * 2
    return dif, dea, hist
