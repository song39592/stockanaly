# -*- coding: utf-8 -*-
"""Alpha191 四因子（045 / 043 / 016 / 052）—— **中立纯计算内核**。

供 `strategies/alpha191_topn.py` 使用。因子原文见
`docs/alpha191-proposal.md`（JoinQuant 与 BigQuant 两份文本交叉核对）。
本文件只放纯 pandas 面板计算，不取数、不注册。

## 算子口径（逐条写死）

* `DELAY(x,n)=x.shift(n)`，`DELTA(x,n)=x−x.shift(n)`；
* `MEAN/SUM/TSMAX` 为逐票时间序列滚动，窗口不足 → NaN；
* `CORR(a,b,n)` 为逐票时间序列滚动 Pearson，分母为 0 → NaN；
* `RANK(x)` 为**当日横截面百分位排名**（0~1），不是时间序列排名；
* `VWAP` 复用 `formulas.market.vwap_series`（指标侧唯一口径）。

四因子原始公式：

* `alpha_043 = SUM((CLOSE>DELAY(CLOSE,1)?VOLUME:(CLOSE<DELAY(CLOSE,1)?-VOLUME:0)),6)`
* `alpha_045 = RANK(DELTA(CLOSE*0.6+OPEN*0.4,1)) * RANK(CORR(VWAP,MEAN(VOLUME,150),15))`
* `alpha_016 = -1*TSMAX(RANK(CORR(RANK(VOLUME),RANK(VWAP),5)),5)`
* `alpha_052 = SUM(MAX(0,HIGH-DELAY((H+L+C)/3,1)),26)`
  `/SUM(MAX(0,DELAY((H+L+C)/3,1)-LOW),26)*100`

所有判定只用 ≤ t 的数据，引擎 t+1 执行；无前视。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .market import vwap_series


FACTORS = ("alpha_045", "alpha_043", "alpha_016", "alpha_052")


def cross_rank(frame: pd.DataFrame) -> pd.DataFrame:
    """当日横截面百分位排名（0~1）；NaN 不参与排名、仍返回 NaN。"""
    return frame.rank(axis=1, pct=True)


def _ts_corr(a: pd.DataFrame, b: pd.DataFrame, window: int) -> pd.DataFrame:
    """逐票时间序列滚动 Pearson（按列对齐）；分母为 0 → NaN。"""
    w = max(2, int(window))
    cov = a.rolling(w, min_periods=w).cov(b)
    sa = a.rolling(w, min_periods=w).std()
    sb = b.rolling(w, min_periods=w).std()
    denom = (sa * sb).replace(0, np.nan)
    return cov / denom


def alpha043(close: pd.DataFrame, volume: pd.DataFrame,
             window: int = 6) -> pd.DataFrame:
    """六日带符号成交量：涨记 +量、跌记 −量、平记 0。"""
    c = close.astype(float)
    v = volume.astype(float)
    prev = c.shift(1)
    signed = pd.DataFrame(
        np.where(c > prev, v.to_numpy(dtype=float),
                 np.where(c < prev, -v.to_numpy(dtype=float), 0.0)),
        index=c.index, columns=c.columns)
    w = max(2, int(window))
    return signed.rolling(w, min_periods=w).sum()


def alpha045(open_: pd.DataFrame, close: pd.DataFrame,
             volume: pd.DataFrame, vwap: pd.DataFrame, *,
             vol_mean_window: int = 150, corr_window: int = 15) -> pd.DataFrame:
    """价格加权动能的横截面排名 × VWAP/均量相关的横截面排名。"""
    price = close.astype(float) * 0.6 + open_.astype(float) * 0.4
    left = cross_rank(price.diff(1))
    vma = volume.astype(float).rolling(max(2, int(vol_mean_window)),
                                       min_periods=max(2, int(vol_mean_window))).mean()
    corr = _ts_corr(vwap.astype(float), vma, int(corr_window))
    return left * cross_rank(corr)


def alpha016(volume: pd.DataFrame, vwap: pd.DataFrame, *,
             corr_window: int = 5, tsmax_window: int = 5) -> pd.DataFrame:
    """量/VWAP 横截面排名的时序相关，再横截面排名、取 5 日最大值并反号。"""
    rv = cross_rank(volume.astype(float))
    rvwap = cross_rank(vwap.astype(float))
    corr = _ts_corr(rv, rvwap, int(corr_window))
    ranked = cross_rank(corr)
    w = max(2, int(tsmax_window))
    return -1.0 * ranked.rolling(w, min_periods=w).max()


def alpha052(high: pd.DataFrame, low: pd.DataFrame, close: pd.DataFrame, *,
             window: int = 26) -> pd.DataFrame:
    """上影强度 / 下影强度 ×100；分母为 0 → NaN。"""
    h, l, c = high.astype(float), low.astype(float), close.astype(float)
    tp = (h + l + c) / 3.0
    prev = tp.shift(1)
    up = (h - prev).clip(lower=0.0)
    down = (prev - l).clip(lower=0.0)
    w = max(2, int(window))
    num = up.rolling(w, min_periods=w).sum()
    den = down.rolling(w, min_periods=w).sum().replace(0, np.nan)
    return (num / den) * 100.0


def _panel(bars: dict, field: str) -> pd.DataFrame:
    """从 `{code: DataFrame}` 抽出同一字段的日期×代码面板。"""
    series = {str(code): df[field] for code, df in bars.items()
              if df is not None and not getattr(df, "empty", True) and field in df.columns}
    return pd.DataFrame(series).sort_index()


def alpha191_scores(bars: dict, *, factor: str = "all",
                    vol_mean_window: int = 150, corr045_window: int = 15,
                    corr016_window: int = 5, tsmax016_window: int = 5,
                    sum043_window: int = 6, sum052_window: int = 26) -> pd.DataFrame:
    """返回日期×代码的合成得分（0~1，越大越靠前）。

    `factor="all"` 时四因子各自横截面 RANK 后等权平均（当日 NaN 因子跳过）；
    指定单因子时只返回该因子的横截面 RANK，供单因子诊断。
    """
    f = str(factor).strip().lower()
    if f != "all" and f not in FACTORS:
        raise ValueError(f"未知 Alpha191 因子: {factor}")

    open_ = _panel(bars, "open")
    high = _panel(bars, "high")
    low = _panel(bars, "low")
    close = _panel(bars, "close")
    volume = _panel(bars, "volume")
    amount = _panel(bars, "amount")
    vwap = vwap_series(high, low, close, volume, amount)

    ranks: dict[str, pd.DataFrame] = {}
    if f in ("all", "alpha_045"):
        raw = alpha045(open_, close, volume, vwap,
                       vol_mean_window=vol_mean_window,
                       corr_window=corr045_window)
        ranks["alpha_045"] = cross_rank(raw)
    if f in ("all", "alpha_043"):
        ranks["alpha_043"] = cross_rank(
            alpha043(close, volume, window=sum043_window))
    if f in ("all", "alpha_016"):
        ranks["alpha_016"] = cross_rank(
            alpha016(volume, vwap, corr_window=corr016_window,
                     tsmax_window=tsmax016_window))
    if f in ("all", "alpha_052"):
        ranks["alpha_052"] = cross_rank(
            alpha052(high, low, close, window=sum052_window))

    if not ranks:
        return pd.DataFrame(index=close.index, columns=close.columns, dtype=float)
    if f != "all":
        return ranks[f]
    # 四张面板按 (日期, 代码) 对齐后等权平均；当日 NaN 的因子跳过。
    # 不能用 pd.DataFrame(dict_of_frames) —— pandas 会把它当成标量字典而报错。
    total = None
    count = None
    for frame in ranks.values():
        d = frame.reindex(index=close.index, columns=close.columns)
        total = d.copy() if total is None else total.add(d, fill_value=0.0)
        cnt = d.notna().astype(float)
        count = cnt if count is None else count.add(cnt, fill_value=0.0)
    score = total / count.where(count > 0)
    return score.reindex(index=close.index, columns=close.columns)


__all__ = ["FACTORS", "cross_rank", "alpha043", "alpha045", "alpha016",
           "alpha052", "alpha191_scores"]
