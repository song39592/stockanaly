# -*- coding: utf-8 -*-
"""P3-2 个股组合轮动（ETF 动量轮动的个股版，信号层固定等权）。

按 `momentum_window` 日区间收益率横截面排序，TopN 新买入、老持仓跌出
`top_n × exit_mult` 才卖（滞回降换手），`rebalance` 日调仓，整组重发、
掉出显式发 `weight=0`；组合构建与 ST 前置过滤统一复用
`strategies/core/topn.py::topn_rebalance_signals`（与 P2-1/P2-2 同一骨架）。

纯计算统一走 `formulas/momentum.py::momentum_scores`；`requires_pool=False`
（本机 `pool_members` 仅覆盖 11 天，若设 True 会被 `_require_pool` 挡下所有长区间；
改走默认 `interval_data` 池并照常声明幸存者偏差，见 `docs/stock-rotation-proposal.md`）。
观察级、不设默认。
"""
from __future__ import annotations

from .core import data  # 单测按 mod.data 打补丁；与 core/topn.py 同一模块
from .core.base import strategy, ParamSpec
from .core.topn import topn_rebalance_signals
from formulas.momentum import momentum_scores


_FIELDS = ["close"]


@strategy(
    id="stock_rotation",
    version="1",
    name="个股动量轮动",
    category="轮动",
    description="按近 N 日价格动量横截面排序，TopN 买入、跌出 TopN×退出倍数卖出，"
                "定期调仓、固定等权。",
    inputs=_FIELDS,
    outputs="目标权重向量(组合占比) + 动量/排名(meta)",
    requires_pool=False,
    params=[
        ParamSpec("momentum_window", "int", 60, min=5, max=250, label="动量窗口(日)"),
        ParamSpec("top_n", "int", 10, min=1, max=50, label="目标持仓数"),
        ParamSpec("exit_mult", "int", 3, min=1, max=10, label="退出线倍数(TopN×)"),
        ParamSpec("rebalance", "int", 20, min=1, max=60, label="调仓间隔(数据日)"),
        ParamSpec("position", "float", 1.0, min=0.1, max=1.0, label="总仓位系数"),
    ],
)
def stock_rotation(ctx, momentum_window: int = 60, top_n: int = 10,
                   exit_mult: int = 3, rebalance: int = 20,
                   position: float = 1.0) -> list:
    codes = [str(c).strip() for c in (ctx.codes or []) if str(c).strip()]
    if not codes:
        return []

    window = max(1, int(momentum_window))
    top_n = max(1, int(top_n))
    exit_mult = max(1, int(exit_mult))
    rebalance = max(1, int(rebalance))
    pos = min(1.0, max(0.0, float(position)))
    need = window + 1

    bars = data.load_bars(ctx.codes, ctx.start, ctx.end,
                          fields=_FIELDS, adjust=ctx.adjust)
    usable: dict[str, object] = {}
    day_index: set[str] = set()
    for code, df in bars.items():
        if df is None or getattr(df, "empty", True):
            continue
        if "close" not in df.columns:
            data.record_skip(str(code), "stock_rotation 缺 close 列")
            continue
        if len(df) < need:
            data.record_skip(str(code), f"stock_rotation 数据不足 {len(df)}<{need}")
            continue
        usable[str(code)] = df
        day_index.update(str(d)[:10] for d in df.index)
    if not usable or not day_index:
        return []

    days = sorted(day_index)
    scores = momentum_scores(usable, window=window)
    scores.index = [str(d)[:10] for d in scores.index]
    scores = scores.reindex(days)

    return topn_rebalance_signals(
        ctx, days=days, scores=scores, top_n=top_n, exit_mult=exit_mult,
        position=pos, rebalance=rebalance, tag="动量轮动",
        common_meta={"stock_rotation": 1})


__all__ = ["stock_rotation"]
