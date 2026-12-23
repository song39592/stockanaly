# -*- coding: utf-8 -*-
"""P3-1 海龟突破（信号层，固定等权）。

前 `entry_window` 日最高之上进、前 `exit_window` 日最低之下出（唐奇安通道，
不含当日，无前视）；ATR 20 日只用于突破强度排序 `(close−前N日高)/ATR` 与
`meta` 诊断，**不改权重口径**。TODO 明确的 ATR 仓位（波动率倒数加权）另议。

TR/ATR 统一走 `formulas/atr.py::atr_wilder` 单一来源，组合矩阵与权重信号复用
`strategies/core/state_portfolio.py`。ST 前置过滤只作用于新买入候选。
观察级、不设默认。
"""
from __future__ import annotations

import numpy as np

from .core import data  # 单测按 mod.data 打补丁；与 state_portfolio.data 同一模块
from .core.base import strategy, ParamSpec
from .core.state_portfolio import build_state_matrices, state_portfolio_signals
from formulas.atr import atr_wilder


_FIELDS = ["high", "low", "close"]


@strategy(
    id="turtle_breakout",
    version="1",
    name="海龟突破",
    category="趋势",
    description="收盘突破前 N 日最高买入、跌破前 M 日最低卖出；ATR 仅用于"
                "突破强度排序（信号层、固定等权，不做 ATR 仓位）。",
    inputs=_FIELDS,
    outputs="目标权重向量(组合占比) + ATR/突破强度(meta)",
    requires_pool=False,
    params=[
        ParamSpec("entry_window", "int", 20, min=5, max=120, label="入场突破窗口(20/55)"),
        ParamSpec("exit_window", "int", 10, min=2, max=120, label="出场窗口"),
        ParamSpec("atr_period", "int", 20, min=5, max=120, label="ATR 周期"),
        ParamSpec("top_n", "int", 20, min=1, max=200, label="持仓数量上限"),
        ParamSpec("position", "float", 1.0, min=0.1, max=1.0, label="总仓位系数"),
    ],
)
def turtle_breakout(ctx, entry_window: int = 20, exit_window: int = 10,
                    atr_period: int = 20, top_n: int = 20,
                    position: float = 1.0) -> list:
    codes = [str(c).strip() for c in (ctx.codes or []) if str(c).strip()]
    if not codes:
        return []

    ew = max(2, int(entry_window))
    xw = max(2, int(exit_window))
    ap = max(2, int(atr_period))
    pos = min(1.0, max(0.0, float(position)))
    need = max(ew, xw, ap) + 2

    def _compute(df):
        h, l, c = (df[f].astype(float) for f in _FIELDS)
        prior_high = h.rolling(ew, min_periods=ew).max().shift(1)
        prior_low = l.rolling(xw, min_periods=xw).min().shift(1)
        atr = atr_wilder(h, l, c, ap)
        enter = (c > prior_high).fillna(False).to_numpy(dtype=bool)
        leave = (c < prior_low).fillna(False).to_numpy(dtype=bool)
        state = np.zeros(len(df), dtype=bool)
        active = False
        for t in range(len(df)):
            if not active and enter[t]:
                active = True
            elif active and leave[t]:
                active = False
            state[t] = active
        with np.errstate(divide="ignore", invalid="ignore"):
            brk = ((c - prior_high) / atr.replace(0, np.nan)).to_numpy(dtype=float)
        strength = np.nan_to_num(brk, nan=0.0, posinf=0.0, neginf=0.0)
        return state, strength, {"atr": atr.to_numpy(dtype=float),
                                 "breakout_atr": strength}

    built = build_state_matrices(ctx, fields=_FIELDS, need=need,
                                 tag="turtle_breakout", compute=_compute)
    if built is None:
        return []
    day_index, cols, state_m, strength_m, extras = built
    return state_portfolio_signals(
        ctx, day_index=day_index, cols=cols,
        state_m=state_m, strength_m=strength_m,
        top_n=top_n, position=pos,
        drop_reason="海龟跌破出场通道", hold_reason="海龟突破入场通道",
        flag_key="turtle_breakout", extra_metas=extras)


__all__ = ["turtle_breakout"]
