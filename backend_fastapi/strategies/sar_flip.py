# -*- coding: utf-8 -*-
"""P3-1 SAR 翻转（信号层，固定等权）。

Wilder 抛物线 SAR 由价格上方翻到下方（升态）买、反之为卖；多头状态逐日维持
到翻转日，排序强度取 `(close − sar) / close`（离止损线越远越靠前）。
纯计算统一走 `formulas/sar.py::sar_wilder`，组合矩阵与权重信号复用
`strategies/core/state_portfolio.py`。ST 前置过滤只作用于新买入候选。
观察级、不设默认。
"""
from __future__ import annotations

import numpy as np

from .core import data  # 单测按 mod.data 打补丁；与 state_portfolio.data 同一模块
from .core.base import strategy, ParamSpec
from .core.state_portfolio import build_state_matrices, state_portfolio_signals
from formulas.sar import sar_wilder


_FIELDS = ["high", "low", "close"]


@strategy(
    id="sar_flip",
    version="1",
    name="SAR 翻转",
    category="趋势",
    description="抛物线 SAR 翻到价格下方（升态）买入、翻到上方（降态）卖出，"
                "按离 SAR 距离取前 N 只等权。",
    inputs=_FIELDS,
    outputs="目标权重向量(组合占比) + SAR/AF(meta)",
    requires_pool=False,
    params=[
        ParamSpec("step", "float", 0.02, min=0.005, max=0.05, label="加速因子步长"),
        ParamSpec("max_af", "float", 0.2, min=0.05, max=0.5, label="加速因子上限"),
        ParamSpec("top_n", "int", 20, min=1, max=200, label="持仓数量上限"),
        ParamSpec("position", "float", 1.0, min=0.1, max=1.0, label="总仓位系数"),
    ],
)
def sar_flip(ctx, step: float = 0.02, max_af: float = 0.2,
             top_n: int = 20, position: float = 1.0) -> list:
    codes = [str(c).strip() for c in (ctx.codes or []) if str(c).strip()]
    if not codes:
        return []

    pos = min(1.0, max(0.0, float(position)))
    need = 5

    def _compute(df):
        h, l, c = (df[f].astype(float) for f in _FIELDS)
        r = sar_wilder(h, l, c, step=float(step), max_af=float(max_af))
        with np.errstate(divide="ignore", invalid="ignore"):
            dist = ((c - r.sar) / c.replace(0, np.nan)).to_numpy(dtype=float)
        strength = np.nan_to_num(dist, nan=0.0, posinf=0.0, neginf=0.0)
        return r.trend, strength, {"sar": r.sar.to_numpy(dtype=float),
                                   "af": r.af.to_numpy(dtype=float)}

    built = build_state_matrices(ctx, fields=_FIELDS, need=need,
                                 tag="sar_flip", compute=_compute)
    if built is None:
        return []
    day_index, cols, state_m, strength_m, extras = built
    return state_portfolio_signals(
        ctx, day_index=day_index, cols=cols,
        state_m=state_m, strength_m=strength_m,
        top_n=top_n, position=pos,
        drop_reason="SAR 翻到价格上方", hold_reason="SAR 翻到价格下方",
        flag_key="sar_flip", extra_metas=extras)


__all__ = ["sar_flip"]
