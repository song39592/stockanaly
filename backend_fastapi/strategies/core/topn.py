# -*- coding: utf-8 -*-
"""横截面 TopN 滞回组合的**共用骨架**（P2-1 抽取，供多因子策略复用）。

策略层只负责算好日期×代码的 `scores`（越大越靠前），本模块统一负责：
排序、ST 买入前置过滤、老持仓先占槽的滞回截断、整组重发、掉出显式发 0、
`exit_type=factor_drop/cap_drop` 落痕与 `checkpoint()`。

契约与 `rps_score.py` 一致：策略自己维护 `held`，整组重发完整目标组合，
掉出票显式发 `weight=0`；事件日 Σweight ≤ `position`。
"""
from __future__ import annotations

import math

import pandas as pd

from .base import Signal, checkpoint
from .st_filter import filter_buy_codes, st_buy_mask


def _f(value) -> float:
    v = float(value)
    return round(v, 6) if math.isfinite(v) else 0.0


def topn_rebalance_signals(
    ctx, *, days: list[str], scores: pd.DataFrame,
    top_n: int, exit_mult: int, position: float, rebalance: int,
    tag: str, common_meta: dict | None = None,
    score_meta: dict | None = None,
) -> list[Signal]:
    """按 `scores` 生成 TopN 滞回目标权重信号。

    `days` 与 `scores.index` 一一对应（YYYY-MM-DD 字符串），`scores.columns`
    为代码列表。`common_meta` 落进所有信号（含掉出），`score_meta` 只落进
    目标持仓信号。`tag` 用于人读 reason 前缀（如 "Alpha191" / "RPV"）。
    """
    days = [str(d)[:10] for d in days]
    exit_rank = max(1, int(top_n)) * max(1, int(exit_mult))
    top_n = max(1, int(top_n))
    position = min(1.0, max(0.0, float(position)))
    rebalance = max(1, int(rebalance))
    cols = list(scores.columns)
    code_index = {code: i for i, code in enumerate(cols)}
    st_mask = st_buy_mask(ctx, days, cols)

    common = dict(common_meta or {})
    extra = dict(score_meta or {})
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
                reason=f"{tag} {exit_type}",
                meta={"dropped": 1, "exit_type": exit_type, "rank": rank,
                      **common}))

        w = (position / len(target_set)) if target_set else 0.0
        for code in sorted(target_set):
            rank = rank_of.get(code, 0)
            score = float(row.get(code, float("nan")))
            signals.append(Signal(
                code=code, time=day, weight=w,
                reason=f"{tag}评分{score:.4f}·排名{rank}",
                meta={"score": _f(score), "rank": rank, **common, **extra}))
        held = target_set

    return signals


__all__ = ["topn_rebalance_signals"]
