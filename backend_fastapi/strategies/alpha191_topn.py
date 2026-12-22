# -*- coding: utf-8 -*-
"""P2-1 Alpha191 价量因子 TopN 选股（日频横截面多因子）。

收盘后按四因子横截面百分位排名等权合成 score，进入 Top12 买、
跌出 Top36 卖（滞回降换手）；组合构建沿用 `rps_score.py` 的
「自己维护 held + 完整目标组合 + 掉出显式发 0」契约。

纯计算统一走 `formulas/alpha191.py`（含 VWAP 单一来源 `formulas.market.vwap_series`），
本文件不写因子公式副本。ST 前置过滤只作用于新买入候选，已持有票戴帽不被强制卖出。
`sell_meta.exit_type` 区分 `factor_drop`（排名超退出线）与 `cap_drop`（被更好候选挤出槽位）。
"""
from __future__ import annotations

import math

from .core.base import strategy, ParamSpec, Signal, checkpoint
from .core import data
from .core.st_filter import filter_buy_codes, st_buy_mask
from formulas.alpha191 import FACTORS, alpha191_scores


_FACTOR_CHOICES = ["all", *FACTORS]
_FIELDS = ["open", "high", "low", "close", "volume", "amount"]


def _f(value) -> float:
    v = float(value)
    return round(v, 6) if math.isfinite(v) else 0.0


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
    exit_rank = top_n * max(1, int(exit_mult))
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

    cols = list(usable.keys())
    code_index = {code: i for i, code in enumerate(cols)}
    st_mask = st_buy_mask(ctx, days, cols)

    signals: list[Signal] = []
    held: set[str] = set()
    rb_counter = 0

    for t, day in enumerate(days):
        if ctx.start and day < str(ctx.start)[:10]:
            continue
        if ctx.end and day > str(ctx.end)[:10]:
            continue
        rb_counter += 1
        if (rb_counter - 1) % rebalance != 0:
            continue
        checkpoint()

        row = scores.iloc[t].dropna()
        ranked = list(row.sort_values(ascending=False, kind="stable").index)
        rank_of = {code: i + 1 for i, code in enumerate(ranked)}

        # 新买入候选只取 TopN，且在排名/截断前做 ST 前置过滤
        new_candidates = [c for c in ranked[:top_n] if c not in held]
        new_candidates = filter_buy_codes(ctx, new_candidates, st_mask, t,
                                          code_index, held)

        # 老持仓跌出 TopN×退出倍数才卖；仍在退出线内的先保留
        keep = sorted((c for c in held if rank_of.get(c, 10 ** 9) <= exit_rank),
                      key=lambda c: rank_of.get(c, 10 ** 9))
        new_ordered = sorted(new_candidates,
                             key=lambda c: rank_of.get(c, 10 ** 9))
        # 滞回的关键：老持仓先占槽，新候选只抢剩余槽位；否则排名稍差的老票
        # 每天都会被更好的新票挤掉，TopN×退出倍数形同虚设。
        if len(keep) >= top_n:
            target = keep[:top_n]
        else:
            target = keep + new_ordered[:top_n - len(keep)]
        target_set = set(target)

        if target_set == held:
            continue

        for code in sorted(held - target_set):
            rank = rank_of.get(code, 0)
            exit_type = "factor_drop" if rank == 0 or rank > exit_rank else "cap_drop"
            signals.append(Signal(
                code=code, time=day, weight=0.0,
                reason=f"Alpha191 {exit_type}",
                meta={"dropped": 1, "exit_type": exit_type, "rank": rank,
                      "alpha191": 1}))

        w = (pos / len(target_set)) if target_set else 0.0
        for code in sorted(target_set):
            rank = rank_of.get(code, 0)
            score = float(row.get(code, float("nan")))
            signals.append(Signal(
                code=code, time=day, weight=w,
                reason=f"Alpha191评分{score:.4f}·排名{rank}",
                meta={"score": _f(score), "rank": rank, "factor": f,
                      "alpha191": 1}))
        held = target_set

    return signals


__all__ = ["alpha191_topn"]
