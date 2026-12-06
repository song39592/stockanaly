# -*- coding: utf-8 -*-
"""有效动能慢（YHDNS）的**计算层** —— 指标与策略共用的单一来源。

通达信原式：

    HSL := VOL/CAPITAL*100;
    HSL_MA := MA(HSL, 5);
    WINS := REF(WINNER(CLOSE)*100, 1);
    YHDNS := EMA(WINS*(1 + HSL_MA/200), 5);

放在中立包 `formulas/` 的原因（见该包 `__init__.py`）：副图指标 `YHDNS` 与
策略 `yhdns_cross` 都要用这一条线，若各写一份，将来改一处漏一处，
「图上看到的」和「策略选出来的」会悄悄不是一回事，而且不会报错。

## 取数边界

本模块只做**纯计算**：输入是「已按同一交易日轴对齐」的
`winner_pct`（WINNER(CLOSE)*100，0~100）与 `hsl_pct`（换手率百分数），
输出同序的 YHDNS Series。不取数、不读库、不连网络。

## 量纲（别踩 100 倍坑）

* 通达信 `WINNER` 返回 0~1 小数；本项目筹码矩阵每行合计 100，
  `formulas.winner.winner_series` 返回的就是 **0~100 百分数**，
  正好对应原式 `WINNER(CLOSE)*100`，不能再乘 100。
* `hsl_pct` 用百分数（如 3.5 表示 3.5%），原式除以 `ma_coef` 默认 200。
* `REF(...,1)` 在本层做；策略/指标传入的都是**当日** winner_pct。
"""
from __future__ import annotations

import pandas as pd

DEFAULT_HSL_MA_PERIOD = 5
DEFAULT_EMA_PERIOD = 5
DEFAULT_MA_COEF = 200.0


def yhdns_series(winner_pct: pd.Series, hsl_pct: pd.Series,
                 *, hsl_ma_period: int = DEFAULT_HSL_MA_PERIOD,
                 ema_period: int = DEFAULT_EMA_PERIOD,
                 ma_coef: float = DEFAULT_MA_COEF) -> pd.Series:
    """按 `WINS*(1+HSL_MA/ma_coef)` 的 5 日 EMA 计算 YHDNS。

    参数：
      winner_pct  WINNER(CLOSE)*100（百分数，0~100），索引 = 交易日；
      hsl_pct     VOL/CAPITAL*100（百分数），索引与 winner_pct 同序；
      hsl_ma_period / ema_period  均线 / EMA 周期；
      ma_coef     原式里的换手率调节分母（200）。

    ⚠️ `REF(...,1)` 在这里做：首根自然为 NaN；`hsl_pct` 缺失时整条保持 NaN
    （不静默补 0 —— 「没换手率」与「换手率为 0」不是一回事）。
    """
    wins = pd.Series(winner_pct, dtype=float).shift(1)
    hsl = pd.Series(hsl_pct, dtype=float).reindex(wins.index)
    n = max(2, int(hsl_ma_period))
    m = max(2, int(ema_period))
    coef = float(ma_coef)
    if coef <= 0 or not pd.notna(coef):
        coef = DEFAULT_MA_COEF

    hsl_ma = hsl.rolling(n, min_periods=n).mean()
    effective = wins * (1.0 + hsl_ma / coef)
    return effective.ewm(span=m, adjust=False).mean()
