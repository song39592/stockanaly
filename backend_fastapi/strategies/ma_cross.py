# -*- coding: utf-8 -*-
"""P0-1 双均线 + 量能过滤（趋势跟踪样板）—— 组合权重契约实现。

语义：短均线上穿长均线（金叉）进入多头状态、下穿（死叉）退出；
金叉那一刻可选「放量确认」与「长期趋势向上」两道**入场过滤**。
过滤只管入场，不逐日打散持仓：建仓后一直持有到死叉或跌出前 N。

组合矩阵与权重信号统一复用 `strategies/core/state_portfolio.py`
（P3-1 抽取：`build_state_matrices` + `state_portfolio_signals`，
本次改为调用它，行为逐位不变），均线只从 `formulas/ma_cross.py` 取
（底层复用 `formulas.market.moving_average`），本文件不写 rolling 口径。

⚠️ ST 前置过滤：股票池勾了 ST/*ST 且 `st_build_mode=block` 时，
风险警示股在**排名/截断前**剔除，下一名自然补位；已持有的票不受前置过滤影响
（戴帽后仍按死叉正常卖出），见 `core/st_filter.py`。
"""
from __future__ import annotations

from .core import data  # 单测按 mod.data 打补丁；与 state_portfolio.data 同一模块对象
from .core.base import strategy, ParamSpec
from .core.state_portfolio import build_state_matrices, state_portfolio_signals
from formulas.ma_cross import ma_cross_states


def _on(value) -> bool:
    """choice 控件传 'yes'/'no'；单测与代码直调也容忍 bool/数字。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in ("yes", "on", "true", "1")


@strategy(
    id="ma_cross",
    version="1",
    name="双均线+量能过滤",
    category="趋势",
    description="短均线上穿长均线金叉买入、死叉卖出；金叉日可选放量确认与"
                "长期趋势过滤，持仓按信号强度取前 N 只等权。",
    inputs=["close", "volume"],
    outputs="目标权重向量(组合占比) + 因子值(meta)",
    params=[
        ParamSpec("fast", "int", 5, min=2, max=120, label="短均线"),
        ParamSpec("slow", "int", 20, min=5, max=250, label="长均线"),
        ParamSpec("top_n", "int", 20, min=1, max=200, label="持仓数量上限"),
        ParamSpec("position", "float", 1.0, min=0.1, max=1.0, label="总仓位系数"),
        ParamSpec("use_volume_filter", "choice", "yes", choices=["yes", "no"],
                  label="金叉放量确认"),
        ParamSpec("vol_ma_period", "int", 20, min=5, max=120, label="均量窗口"),
        ParamSpec("vol_mult", "float", 1.5, min=1.0, max=5.0, label="放量倍数阈值"),
        ParamSpec("use_trend_filter", "choice", "no", choices=["yes", "no"],
                  label="长期趋势过滤"),
        ParamSpec("trend_period", "int", 200, min=20, max=500, label="长期均线窗口"),
    ],
)
def ma_cross(ctx, fast: int = 5, slow: int = 20, top_n: int = 20,
             position: float = 1.0, use_volume_filter="yes", vol_ma_period: int = 20,
             vol_mult: float = 1.5, use_trend_filter="no",
             trend_period: int = 200) -> list:
    codes = [str(c).strip() for c in (ctx.codes or []) if str(c).strip()]
    if not codes:
        return []

    fast, slow = int(fast), int(slow)
    top_n = max(1, int(top_n))
    pos = min(1.0, max(0.0, float(position)))   # 上限 1：同日 Σweight≤1 的硬契约
    use_vol = _on(use_volume_filter)
    use_trend = _on(use_trend_filter)
    vol_ma_period = max(2, int(vol_ma_period))
    trend_period = max(2, int(trend_period))
    need = max(fast, slow) + 1

    # 量能确认要 volume，趋势过滤只用 close；关掉量能时不额外省列（缓存按列并集命中）。
    fields = ["close", "volume"] if use_vol else ["close"]

    def _compute(df):
        # 缺列 = 不知道，不是「今天没放量」：由 build_state_matrices 显式留痕
        r = ma_cross_states(
            df["close"].astype(float), df["volume"] if use_vol else None,
            fast=fast, slow=slow, vol_ma_period=vol_ma_period,
            vol_mult=float(vol_mult), use_volume_filter=use_vol,
            trend_period=trend_period, use_trend_filter=use_trend)
        if not r.valid.any():
            return None
        return r.state, r.strength, {"vol_ratio": r.vol_ratio}

    built = build_state_matrices(ctx, fields=fields, need=need,
                                 tag="ma_cross", compute=_compute)
    if built is None:
        return []
    day_index, cols, state_m, strength_m, extras = built
    return state_portfolio_signals(
        ctx, day_index=day_index, cols=cols,
        state_m=state_m, strength_m=strength_m,
        top_n=top_n, position=pos,
        drop_reason="均线死叉/跌出前N", hold_reason="均线金叉（多头状态）",
        flag_key="ma_cross", extra_metas=extras)


__all__ = ["ma_cross"]
