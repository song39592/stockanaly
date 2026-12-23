# -*- coding: utf-8 -*-
"""P3-1 DMI/ADX 趋势确认（信号层，固定等权）。

多头状态机：确认日 `+DI > −DI` 且 `ADX > adx_min` 且 `ADX` 上升 → 进入多头；
`+DI < −DI` 或 `ADX < adx_min` → 退出；ADX 回落但未破阈值且 `+DI > −DI` 时
维持持仓（不逐日打散）。排序强度取 ADX。

纯计算统一走 `formulas/dmi.py::dmi_wilder`（TR/ATR/Wilder 平滑单一来源），
组合矩阵与权重信号复用 `strategies/core/state_portfolio.py`（与 `ma_cross` 同源）。
ST 前置过滤只作用于新买入候选，已持有票戴帽不被强制卖出。观察级、不设默认。
"""
from __future__ import annotations

import numpy as np

from .core import data  # 单测按 mod.data 打补丁；与 state_portfolio.data 同一模块
from .core.base import strategy, ParamSpec
from .core.state_portfolio import build_state_matrices, state_portfolio_signals
from formulas.dmi import dmi_wilder


_FIELDS = ["high", "low", "close"]


@strategy(
    id="dmi_adx",
    version="1",
    name="DMI/ADX 趋势确认",
    category="趋势",
    description="+DI>−DI 且 ADX 高于阈值并上升确认趋势进入多头，+DI<−DI 或 "
                "ADX 跌破阈值退出；按 ADX 强度取前 N 只等权。",
    inputs=_FIELDS,
    outputs="目标权重向量(组合占比) + DI/ADX(meta)",
    requires_pool=False,
    params=[
        ParamSpec("period", "int", 14, min=5, max=60, label="DMI/ADX 周期"),
        ParamSpec("adx_min", "float", 20.0, min=10.0, max=50.0, label="ADX 趋势阈值"),
        ParamSpec("top_n", "int", 20, min=1, max=200, label="持仓数量上限"),
        ParamSpec("position", "float", 1.0, min=0.1, max=1.0, label="总仓位系数"),
    ],
)
def dmi_adx(ctx, period: int = 14, adx_min: float = 20.0,
            top_n: int = 20, position: float = 1.0) -> list:
    codes = [str(c).strip() for c in (ctx.codes or []) if str(c).strip()]
    if not codes:
        return []

    p = max(2, int(period))
    threshold = float(adx_min)
    pos = min(1.0, max(0.0, float(position)))
    # ADX 首个有效下标 2p−2；上升判定还要前一日 → 至少 2p 根
    need = 2 * p

    def _compute(df):
        r = dmi_wilder(df["high"].astype(float), df["low"].astype(float),
                       df["close"].astype(float), period=p)
        plus = r.plus_di.to_numpy(dtype=float)
        minus = r.minus_di.to_numpy(dtype=float)
        adx = r.adx.to_numpy(dtype=float)
        state = np.zeros(len(df), dtype=bool)
        active = False
        for t in range(len(df)):
            if not np.isfinite(adx[t]):
                continue
            rising = (t > 0 and np.isfinite(adx[t - 1]) and adx[t] > adx[t - 1])
            if not active and (plus[t] > minus[t]) and rising and adx[t] > threshold:
                active = True
            elif active and ((plus[t] < minus[t]) or adx[t] < threshold):
                active = False
            state[t] = active
        strength = np.nan_to_num(adx, nan=0.0, posinf=0.0, neginf=0.0)
        return state, strength, {"adx": adx, "plus_di": plus, "minus_di": minus}

    built = build_state_matrices(ctx, fields=_FIELDS, need=need,
                                 tag="dmi_adx", compute=_compute)
    if built is None:
        return []
    day_index, cols, state_m, strength_m, extras = built
    return state_portfolio_signals(
        ctx, day_index=day_index, cols=cols,
        state_m=state_m, strength_m=strength_m,
        top_n=top_n, position=pos,
        drop_reason="DMI/ADX 退出", hold_reason="DMI/ADX 趋势确认",
        flag_key="dmi_adx", extra_metas=extras)


__all__ = ["dmi_adx"]
