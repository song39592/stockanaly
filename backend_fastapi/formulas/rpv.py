# -*- coding: utf-8 -*-
"""RPV（Renewed Correlation of Price and Volume）—— **中立纯计算内核**。

来源：东吴金工「技术分析拥抱选股因子」系列（十一，2022-10-11）及
2026-12-18 月度更新 §5.1；口径推导见 `docs/rpv-proposal.md`。

日线可得口径与近似（必须显式声明偏差）：
* 日内涨跌 `= close[t] − open[t]`；日内换手率代理 `= volume[t]`
  （**无开盘集合竞价换手率**，用全天量近似，日内相关性被摊薄）；
* 隔夜涨跌 `= open[t] − close[t−1]`；昨日换手率代理 `= volume[t−1]`
  （无流通股本表，以成交量代替，横截面标准化后比例常数消去）；
* 各自滚动 `window` 日 Pearson 相关 → `CCOIV` / `COV`；
* 月末（本项目滚动 + `rebalance` 近似）各自横截面 z 标准化后相减：
  `RPV = z(CCOIV) − z(COV)`；**不做市值中性化**（无 PIT 市值表）；
* RPV 越小越好，故策略打分 `score = RANK(−RPV) ∈ [0,1]`，越大越靠前。

只用 ≤ t 的数据，引擎 t+1 执行；无前视。
"""
from __future__ import annotations

import pandas as pd

from .panel import cross_rank, cross_z, panel_from_bars, ts_corr


def rpv_components(open_: pd.DataFrame, close: pd.DataFrame,
                   volume: pd.DataFrame, *, window: int = 20) -> dict[str, pd.DataFrame]:
    """返回 CCOIV / COV 及其横截面标准化与合成 RPV 面板。

    入参均为日期×代码面板；滚动窗口不足或分母为 0 → NaN；
    横截面 std=0 → NaN。
    """
    o, c, v = open_.astype(float), close.astype(float), volume.astype(float)
    intraday_ret = c - o
    overnight_ret = o - c.shift(1)
    prev_vol = v.shift(1)
    w = max(2, int(window))
    ccoiv = ts_corr(intraday_ret, v, w)
    cov = ts_corr(overnight_ret, prev_vol, w)
    ccoiv_z = cross_z(ccoiv)
    cov_z = cross_z(cov)
    return {"ccoiv": ccoiv, "cov": cov,
            "ccoiv_z": ccoiv_z, "cov_z": cov_z,
            "rpv": ccoiv_z - cov_z}


def rpv_scores(bars: dict, *, window: int = 20) -> pd.DataFrame:
    """由 `{code: DataFrame}` 返回日期×代码的打分（0~1，越大越靠前）。"""
    open_ = panel_from_bars(bars, "open")
    close = panel_from_bars(bars, "close")
    volume = panel_from_bars(bars, "volume")
    rpv = rpv_components(open_, close, volume, window=window)["rpv"]
    return cross_rank(-rpv).reindex(index=close.index, columns=close.columns)


__all__ = ["rpv_components", "rpv_scores"]
