# -*- coding: utf-8 -*-
"""P0-2 超卖反弹（均值回归）—— BOLL / RSI / KDJ / CCI 四选一。

语义：票在超卖区待过之后**回升穿越阈值**才建仓（不是「正在超卖就买」），
之后持有到超买（KDJ 另含死叉）或跌破长期均线；可选 MA200 趋势过滤
（单边下跌里持续抄底是均值回归最大的坑）。

实现与 `ma_cross.py` 同构：纯计算统一走 `formulas/oscillators.py`
（指标侧 BOLL/RSI/KDJ 也用同一份序列），组合权重 + 整组重发 + ST 前置过滤。
候选为空时仍然走「掉出显式发 0」——全部持仓同日退出时，那天的卖单不能丢。
"""
from __future__ import annotations

import numpy as np

from .core.base import strategy, ParamSpec, Signal
from .core import data
from .core.st_filter import filter_buy_rows, st_buy_mask
from formulas.oscillators import reversion_states


def _on(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in ("yes", "on", "true", "1")


@strategy(
    id="mean_revert",
    version="1",
    name="超卖反弹(均值回归)",
    category="反转",
    description="BOLL/RSI/KDJ/CCI 四选一：超卖后回升穿越阈值买入，"
                "超买或跌破长期均线卖出；可选 MA200 趋势过滤，按反转强度取前 N 等权。",
    inputs=["close", "high", "low"],
    outputs="目标权重向量(组合占比) + 因子值(meta)",
    params=[
        ParamSpec("signal", "choice", "rsi", choices=["boll", "rsi", "kdj", "cci"],
                  label="超卖信号"),
        ParamSpec("period", "int", 14, min=2, max=120, label="信号周期"),
        ParamSpec("boll_mult", "float", 2.0, min=1.0, max=4.0, label="BOLL 轨道倍数"),
        ParamSpec("oversold", "float", 20.0, min=1.0, max=50.0, label="RSI/KDJ 超卖阈值"),
        ParamSpec("overbought", "float", 80.0, min=50.0, max=99.0, label="RSI/KDJ 超买阈值"),
        ParamSpec("cci_level", "float", -100.0, min=-300.0, max=0.0, label="CCI 超卖阈值"),
        ParamSpec("cci_exit", "float", 100.0, min=0.0, max=300.0, label="CCI 超买阈值"),
        ParamSpec("top_n", "int", 20, min=1, max=200, label="持仓数量上限"),
        ParamSpec("position", "float", 1.0, min=0.1, max=1.0, label="总仓位系数"),
        ParamSpec("use_trend_filter", "choice", "yes", choices=["yes", "no"],
                  label="MA 趋势过滤"),
        ParamSpec("trend_period", "int", 200, min=20, max=500, label="趋势均线周期"),
    ],
)
def mean_revert(ctx, signal: str = "rsi", period: int = 14, boll_mult: float = 2.0,
                oversold: float = 20.0, overbought: float = 80.0,
                cci_level: float = -100.0, cci_exit: float = 100.0,
                top_n: int = 20, position: float = 1.0,
                use_trend_filter="yes", trend_period: int = 200) -> list:
    codes = [str(c).strip() for c in (ctx.codes or []) if str(c).strip()]
    if not codes:
        return []

    sig = str(signal).strip().lower()
    if sig not in ("boll", "rsi", "kdj", "cci"):
        raise ValueError(f"未知均值回归信号: {signal}")
    top_n = max(1, int(top_n))
    pos = min(1.0, max(0.0, float(position)))
    trend_on = _on(use_trend_filter)
    trend_period = max(2, int(trend_period))
    need = max(int(period), trend_period if trend_on else 0) + 1

    bars = data.load_bars(ctx.codes, ctx.start, ctx.end,
                          fields=["close", "high", "low"], adjust=ctx.adjust)

    # ---- 统一交易日轴 ----
    seen: set[str] = set()
    for df in bars.values():
        for d in df.index:
            seen.add(str(d)[:10])
    if not seen:
        return []
    day_index = sorted(seen)
    day_pos = {d: i for i, d in enumerate(day_index)}
    T = len(day_index)

    cols: list[str] = []
    rows_state: list[np.ndarray] = []
    rows_strength: list[np.ndarray] = []

    for code, df in bars.items():
        if df is None or df.empty or "close" not in df.columns:
            continue
        close = df["close"].astype(float)
        if len(close) < need:
            continue
        high = low = None
        if sig in ("kdj", "cci"):
            missing = [c for c in ("high", "low") if c not in df.columns]
            if missing:
                data.record_skip(code, f"mean_revert {sig} 缺 {'/'.join(missing)} 列")
                continue
            high, low = df["high"], df["low"]
        r = reversion_states(
            close, high, low, signal=sig, period=int(period),
            boll_mult=float(boll_mult), oversold=float(oversold),
            overbought=float(overbought), cci_level=float(cci_level),
            cci_exit=float(cci_exit), trend_period=trend_period,
            use_trend_filter=trend_on)
        if not r.valid.any():
            continue

        idx = np.fromiter((day_pos[str(d)[:10]] for d in close.index),
                          dtype=np.int64, count=len(close))
        srow = np.zeros(T, dtype=bool)
        srow[idx] = r.state
        frow = np.zeros(T, dtype=np.float32)
        frow[idx] = r.strength
        cols.append(code)
        rows_state.append(srow)
        rows_strength.append(frow)

    if not cols:
        return []

    state_m = np.stack(rows_state, axis=0)        # C × T
    strength_m = np.stack(rows_strength, axis=0)  # C × T，float32

    signals: list[Signal] = []
    held: set[str] = set()
    st_mask = st_buy_mask(ctx, day_index, cols)

    for t, day in enumerate(day_index):
        day_bull = np.flatnonzero(state_m[:, t])
        # ST 前置过滤：排名/截断前去掉风险警示股，下一名自然补位
        day_bull = filter_buy_rows(ctx, day_bull, st_mask, t, cols, held)
        # ⚠️ 候选为空也不能早退：全部持仓同日退出时 weight=0 必须发出去
        order = day_bull[np.argsort(-strength_m[day_bull, t], kind="stable")]
        picks = {cols[i] for i in order[:top_n]}

        if picks == held:
            continue

        for code in sorted(held - picks):
            signals.append(Signal(code=code, time=day, weight=0.0,
                                  reason="超卖信号退出/跌出前N",
                                  meta={"dropped": 1, "mean_revert": 1}))

        w = (pos / len(picks)) if picks else 0.0
        strength_of = {cols[i]: float(strength_m[i, t]) for i in order[:len(picks)]}
        for rank, code in enumerate(sorted(picks), start=1):
            signals.append(Signal(
                code=code, time=day, weight=w,
                reason=f"{sig} 超卖回升（均值回归）",
                meta={"strength": round(strength_of.get(code, 0.0), 6),
                      "signal": sig, "rank": rank, "mean_revert": 1},
            ))
        held = picks

    return signals


__all__ = ["mean_revert"]
