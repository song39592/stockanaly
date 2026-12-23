# -*- coding: utf-8 -*-
"""P2-2 RPV 价量相关性因子 TopN 选股（东吴证券，日线近似）。

用 20 日滚动 `CCOIV`（日内涨跌 vs 日内成交量）与 `COV`（隔夜涨跌 vs 昨日成交量）
各自横截面标准化后相减得 `RPV = z(CCOIV) − z(COV)`，值越小越好；
打分 `score = RANK(−RPV)` 复用共用 TopN 滞回骨架 `strategies/core/topn.py`。

日线口径与偏差见 `docs/rpv-proposal.md`：无开盘集合竞价换手率、无分钟数据、
无 PIT 市值中性化；研报多空收益不得当本项目预期。观察级、不设默认。
"""
from __future__ import annotations

from .core.base import strategy, ParamSpec
from .core import data
from .core.topn import topn_rebalance_signals
from formulas.rpv import rpv_scores


_FIELDS = ["open", "close", "volume"]


@strategy(
    id="rpv_topn",
    version="1",
    name="RPV 价量相关性 TopN",
    category="选股",
    description="日内与隔夜价量相关性之差（RPV=z(CCOIV)−z(COV)）横截面打分，"
                "取 RPV 最小 TopN 买入、跌出 TopN×退出倍数卖出（日线近似）。",
    inputs=_FIELDS,
    outputs="目标权重向量(组合占比) + 因子排名/得分(meta)",
    requires_pool=False,
    params=[
        ParamSpec("top_n", "int", 10, min=1, max=200, label="目标持仓数"),
        ParamSpec("exit_mult", "int", 3, min=1, max=10, label="退出线倍数(TopN×)"),
        ParamSpec("rebalance", "int", 20, min=1, max=60, label="调仓间隔(数据日)"),
        ParamSpec("window", "int", 20, min=5, max=120, label="相关系数回看窗口"),
        ParamSpec("position", "float", 1.0, min=0.1, max=1.0, label="总仓位系数"),
    ],
)
def rpv_topn(ctx, top_n: int = 10, exit_mult: int = 3,
             rebalance: int = 20, window: int = 20,
             position: float = 1.0) -> list:
    codes = [str(c).strip() for c in (ctx.codes or []) if str(c).strip()]
    if not codes:
        return []

    top_n = max(1, int(top_n))
    exit_mult = max(1, int(exit_mult))
    rebalance = max(1, int(rebalance))
    window = max(2, int(window))
    pos = min(1.0, max(0.0, float(position)))
    # 隔夜涨跌需 shift(1)，滚动相关需 window 根 → window+1；多留 1 根预热。
    need = window + 2

    bars = data.load_bars(ctx.codes, ctx.start, ctx.end,
                          fields=_FIELDS, adjust=ctx.adjust)
    usable: dict[str, object] = {}
    day_index: set[str] = set()
    for code, df in bars.items():
        if df is None or getattr(df, "empty", True):
            continue
        missing = [col for col in _FIELDS if col not in df.columns]
        if missing:
            data.record_skip(str(code), f"rpv_topn 缺 {'/'.join(missing)} 列")
            continue
        if len(df) < need:
            data.record_skip(str(code), f"rpv_topn 数据不足 {len(df)}<{need}")
            continue
        usable[str(code)] = df
        day_index.update(str(d)[:10] for d in df.index)
    if not usable or not day_index:
        return []

    days = sorted(day_index)
    scores = rpv_scores(usable, window=window)
    scores.index = [str(d)[:10] for d in scores.index]
    scores = scores.reindex(days)

    return topn_rebalance_signals(
        ctx, days=days, scores=scores, top_n=top_n, exit_mult=exit_mult,
        position=pos, rebalance=rebalance, tag="RPV",
        common_meta={"rpv": 1})


__all__ = ["rpv_topn"]
