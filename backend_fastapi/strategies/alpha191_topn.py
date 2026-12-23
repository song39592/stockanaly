# -*- coding: utf-8 -*-
"""P2-1 Alpha191 价量因子 TopN 选股（日频横截面多因子）。

收盘后按四因子横截面百分位排名等权合成 score，进入 Top12 买、
跌出 Top36 卖（滞回降换手）；组合构建与 ST 前置过滤统一复用
`strategies/core/topn.py::topn_rebalance_signals`（P2-2 抽取，行为不变）。

纯计算统一走 `formulas/alpha191.py`（含 VWAP 单一来源 `formulas.market.vwap_series`），
本文件不写因子公式副本。ST 前置过滤只作用于新买入候选，已持有票戴帽不被强制卖出。
`sell_meta.exit_type` 区分 `factor_drop`（排名超退出线）与 `cap_drop`（被更好候选挤出槽位）。
"""
from __future__ import annotations

from .core.base import strategy, ParamSpec
from .core import data
from .core.topn import topn_rebalance_signals
from formulas.alpha191 import FACTORS, alpha191_scores


_FACTOR_CHOICES = ["all", *FACTORS]
_FIELDS = ["open", "high", "low", "close", "volume", "amount"]


@strategy(
    id="alpha191_topn",
    version="1",
    name="Alpha191 价量因子 TopN",
    category="选股",
    description="Alpha191 四因子（045/043/016/052）横截面百分位等权打分；"
                "进入 TopN 买入，跌出 TopN×退出倍数卖出，滞回降换手；可选单因子诊断。",
    inputs=_FIELDS,
    outputs="目标权重向量(组合占比) + 因子排名/得分(meta)",
    requires_pool=False,
    params=[
        ParamSpec("top_n", "int", 12, min=1, max=200, label="目标持仓数"),
        ParamSpec("exit_mult", "int", 3, min=1, max=10, label="退出线倍数(TopN×)"),
        ParamSpec("position", "float", 1.0, min=0.1, max=1.0, label="总仓位系数"),
        ParamSpec("factor", "choice", "all", choices=_FACTOR_CHOICES,
                  label="因子(单因子诊断用)"),
        ParamSpec("rebalance", "int", 1, min=1, max=60, label="调仓间隔(数据日)"),
    ],
)
def alpha191_topn(ctx, top_n: int = 12, exit_mult: int = 3,
                  position: float = 1.0, factor: str = "all",
                  rebalance: int = 1) -> list:
    codes = [str(c).strip() for c in (ctx.codes or []) if str(c).strip()]
    if not codes:
        return []

    f = str(factor).strip().lower()
    if f not in _FACTOR_CHOICES:
        raise ValueError(f"未知 Alpha191 因子: {factor}")
    top_n = max(1, int(top_n))
    exit_mult = max(1, int(exit_mult))
    pos = min(1.0, max(0.0, float(position)))
    rebalance = max(1, int(rebalance))
    # alpha_045 需 150 日均量 + 15 日相关；统一预热，单因子也不缩水。
    need = 150 + 15 + 2

    bars = data.load_bars(ctx.codes, ctx.start, ctx.end,
                          fields=_FIELDS, adjust=ctx.adjust)
    usable: dict[str, object] = {}
    day_index: set[str] = set()
    for code, df in bars.items():
        if df is None or getattr(df, "empty", True):
            continue
        missing = [col for col in _FIELDS if col not in df.columns]
        if missing:
            data.record_skip(str(code), f"alpha191_topn 缺 {'/'.join(missing)} 列")
            continue
        if len(df) < need:
            data.record_skip(str(code), f"alpha191_topn 数据不足 {len(df)}<{need}")
            continue
        usable[str(code)] = df
        day_index.update(str(d)[:10] for d in df.index)
    if not usable or not day_index:
        return []

    days = sorted(day_index)
    scores = alpha191_scores(usable, factor=f)
    scores.index = [str(d)[:10] for d in scores.index]
    scores = scores.reindex(days)

    return topn_rebalance_signals(
        ctx, days=days, scores=scores, top_n=top_n, exit_mult=exit_mult,
        position=pos, rebalance=rebalance, tag="Alpha191",
        common_meta={"alpha191": 1}, score_meta={"factor": f})


__all__ = ["alpha191_topn"]
