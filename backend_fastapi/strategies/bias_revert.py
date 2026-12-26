# -*- coding: utf-8 -*-
"""P1-2 BIAS 乖离率回归（多头版）。

负乖离过大后**回升穿越阈值**才建仓，正乖离过大或跌破长期均线退出。
语义沿用 `mean_revert.py` / `ma_cross.py`：状态矩阵 + 完整目标组合 +
整组重发 + ST 前置过滤；候选为空仍走「掉出显式发 0」。

纯计算统一走 `formulas/bias.py`，本文件不写 BIAS 公式副本。
`sell_meta.exit_type` 从第一版就区分 `kernel_exit` 与 `rank_drop`
（P1-1 报告踩过两者混写、归因不可查的坑）；v2 在 `kernel_exit` 内用
`exit_reason=bias_take/trend_break/both` 再拆开，供 P1-2 验证退出规则归因；
v3 把 MA200 趋势过滤的入场与退出作用拆成 `trend_entry` / `trend_exit` 两个开关
（`use_trend_filter` 保留为总开关），以定位趋势过滤在哪一端起作用。
"""
from __future__ import annotations

import numpy as np

from .core.base import strategy, ParamSpec, Signal
from .core import data
from .core.st_filter import filter_buy_rows, st_buy_mask
from formulas.bias import bias_states


def _on(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in ("yes", "on", "true", "1")


def _f(value) -> float:
    v = float(value)
    return round(v, 6) if np.isfinite(v) else 0.0


@strategy(
    id="bias_revert",
    version="3",
    name="BIAS 乖离率回归",
    category="反转",
    description="价格负乖离过大后回升穿越买入，正乖离过大或跌破长期均线卖出；"
                "按负乖离深度取前 N 等权，可选 MA200 趋势过滤。",
    inputs=["close"],
    outputs="目标权重向量(组合占比) + BIAS/强度/退出类型(meta)",
    params=[
        ParamSpec("period", "int", 20, min=2, max=250, label="BIAS 均线周期"),
        ParamSpec("buy_bias", "float", -0.08, min=-0.50, max=-0.01, label="负乖离买入阈值"),
        ParamSpec("sell_bias", "float", 0.08, min=0.01, max=0.50, label="正乖离卖出阈值"),
        ParamSpec("top_n", "int", 20, min=1, max=200, label="持仓数量上限"),
        ParamSpec("position", "float", 1.0, min=0.1, max=1.0, label="总仓位系数"),
        ParamSpec("use_trend_filter", "choice", "yes", choices=["yes", "no"],
                  label="MA 趋势过滤总开关"),
        ParamSpec("trend_entry", "choice", "yes", choices=["yes", "no"],
                  label="MA 入场过滤"),
        ParamSpec("trend_exit", "choice", "yes", choices=["yes", "no"],
                  label="MA 退出过滤"),
        ParamSpec("trend_period", "int", 200, min=20, max=500, label="趋势均线周期"),
    ],
)
def bias_revert(ctx, period: int = 20, buy_bias: float = -0.08,
                sell_bias: float = 0.08, top_n: int = 20, position: float = 1.0,
                use_trend_filter="yes", trend_entry="yes", trend_exit="yes",
                trend_period: int = 200) -> list:
    codes = [str(c).strip() for c in (ctx.codes or []) if str(c).strip()]
    if not codes:
        return []

    top_n = max(1, int(top_n))
    pos = min(1.0, max(0.0, float(position)))
    trend_on = _on(use_trend_filter)
    entry_on = trend_on and _on(trend_entry)
    exit_on = trend_on and _on(trend_exit)
    trend_period = max(2, int(trend_period))
    # 任一端用 MA 就需要 trend_period 根预热，保证拆开前后可比池子一致
    need = max(int(period), trend_period if (entry_on or exit_on) else 0) + 1

    bars = data.load_bars(ctx.codes, ctx.start, ctx.end,
                          fields=["close"], adjust=ctx.adjust)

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
    rows_exit: list[np.ndarray] = []
    rows_take: list[np.ndarray] = []
    rows_break: list[np.ndarray] = []
    rows_strength: list[np.ndarray] = []
    rows_bias: list[np.ndarray] = []

    for code, df in bars.items():
        if df is None or df.empty or "close" not in df.columns:
            continue
        close = df["close"].astype(float)
        if len(close) < need:
            continue
        r = bias_states(
            close, period=int(period), buy_bias=float(buy_bias),
            sell_bias=float(sell_bias), trend_period=trend_period,
            use_trend_filter=trend_on, use_trend_entry=entry_on,
            use_trend_exit=exit_on)
        if not r.valid.any():
            continue

        idx = np.fromiter((day_pos[str(d)[:10]] for d in close.index),
                          dtype=np.int64, count=len(close))
        srow = np.zeros(T, dtype=bool)
        erow = np.zeros(T, dtype=bool)
        trow = np.zeros(T, dtype=bool)
        krow = np.zeros(T, dtype=bool)
        frow = np.zeros(T, dtype=np.float32)
        brow = np.zeros(T, dtype=np.float32)
        srow[idx] = r.state
        erow[idx] = r.exit_
        trow[idx] = r.exit_bias_take
        krow[idx] = r.exit_trend_break
        frow[idx] = r.strength
        brow[idx] = r.bias
        cols.append(code)
        rows_state.append(srow)
        rows_exit.append(erow)
        rows_take.append(trow)
        rows_break.append(krow)
        rows_strength.append(frow)
        rows_bias.append(brow)

    if not cols:
        return []

    state_m = np.stack(rows_state, axis=0)        # C × T
    exit_m = np.stack(rows_exit, axis=0)
    take_m = np.stack(rows_take, axis=0)
    break_m = np.stack(rows_break, axis=0)
    strength_m = np.stack(rows_strength, axis=0)  # C × T，float32
    bias_m = np.stack(rows_bias, axis=0)
    col_of = {code: i for i, code in enumerate(cols)}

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
            i = col_of[code]
            exit_type = "kernel_exit" if exit_m[i, t] else "rank_drop"
            if exit_type == "kernel_exit":
                is_take = bool(take_m[i, t])
                is_break = bool(break_m[i, t])
                exit_reason = ("both" if is_take and is_break else
                               "bias_take" if is_take else
                               "trend_break" if is_break else "unknown")
            else:
                exit_reason = "rank_drop"
            signals.append(Signal(
                code=code, time=day, weight=0.0,
                reason="BIAS 回归退出/跌出前N",
                meta={"dropped": 1, "exit_type": exit_type,
                      "exit_reason": exit_reason, "bias_revert": 1}))

        w = (pos / len(picks)) if picks else 0.0
        for rank, code in enumerate(sorted(picks), start=1):
            i = col_of[code]
            signals.append(Signal(
                code=code, time=day, weight=w,
                reason="BIAS 负乖离回升",
                meta={"signal": "bias", "bias": _f(bias_m[i, t]),
                      "strength": _f(strength_m[i, t]), "rank": rank,
                      "bias_revert": 1}))
        held = picks

    return signals


__all__ = ["bias_revert"]
