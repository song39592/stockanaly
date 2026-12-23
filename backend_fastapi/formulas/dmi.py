# -*- coding: utf-8 -*-
"""DMI / ADX（Wilder 动向指标）—— **中立纯计算内核**。

口径逐条写死：
* `+DM[t] = H[t]−H[t−1]` 当且仅当该值 >0 且 `+DM > −DM`，否则 0；
  `−DM[t] = L[t−1]−L[t]` 当且仅当该值 >0 且 `−DM > +DM`，否则 0；首根为 0。
* `+DM / −DM / TR` 均用 `formulas.atr.wilder_smooth(period)` 同一平滑：
  `+DI = 100·sm(+DM)/sm(TR)`、`−DI = 100·sm(−DM)/sm(TR)`（分母 0 → NaN）；
* `DX = 100·|+DI − −DI| / (+DI + −DI)`（分母 0 → NaN）；
* `ADX = wilder_smooth(DX, period)`，首个有效下标 `2·period−2`。

只用 ≤ t 的数据，无前视；供 `strategies/dmi_adx.py` 使用。
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from .atr import atr_wilder, true_range, wilder_smooth


@dataclass(frozen=True)
class DmiResult:
    plus_di: pd.Series
    minus_di: pd.Series
    dx: pd.Series
    adx: pd.Series
    atr: pd.Series


def directional_movement(high, low) -> tuple[pd.Series, pd.Series]:
    """返回 `(+DM, −DM)`；首根无前值记 0。"""
    h, l = pd.Series(high).astype(float), pd.Series(low).astype(float)
    up = h.diff().fillna(0.0)
    down = (-l.diff()).fillna(0.0)
    plus = np.where((up > down) & (up > 0.0), up.to_numpy(dtype=float), 0.0)
    minus = np.where((down > up) & (down > 0.0), down.to_numpy(dtype=float), 0.0)
    return (pd.Series(plus, index=h.index, name="plus_dm"),
            pd.Series(minus, index=l.index, name="minus_dm"))


def dmi_wilder(high, low, close, period: int = 14) -> DmiResult:
    """Wilder DMI/ADX 全套序列；输入等长 high/low/close 序列。"""
    p = max(2, int(period))
    tr = true_range(high, low, close)
    plus_dm, minus_dm = directional_movement(high, low)
    sm_tr = wilder_smooth(tr, p)
    sm_plus = wilder_smooth(plus_dm, p)
    sm_minus = wilder_smooth(minus_dm, p)

    denom = sm_tr.replace(0, np.nan)
    plus_di = 100.0 * sm_plus / denom
    minus_di = 100.0 * sm_minus / denom
    di_sum = (plus_di + minus_di).replace(0, np.nan)
    dx = 100.0 * (plus_di - minus_di).abs() / di_sum
    adx = wilder_smooth(dx, p)
    atr = atr_wilder(high, low, close, p)
    return DmiResult(plus_di=plus_di.rename("plus_di"),
                     minus_di=minus_di.rename("minus_di"),
                     dx=dx.rename("dx"), adx=adx.rename("adx"), atr=atr)


__all__ = ["DmiResult", "directional_movement", "dmi_wilder"]
