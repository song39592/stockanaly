# -*- coding: utf-8 -*-
"""JWZZ 全量上穿/下穿的**纯发单逻辑** —— 指标与策略共用的单一来源。

只依赖 `formulas/jwzz.py` 产出的 `JwzzPanel`，不做取数、不写文件。
`jwzz_cross_all` 与诊断版策略都调用本模块，避免两份「整组重发」状态机漂移。
"""
from __future__ import annotations

import numpy as np

from .base import Signal
from .st_filter import filter_buy_rows, st_buy_mask


BUY_REASON = "JWZZ 上穿阈值买入"
SELL_REASON = "JWZZ 下穿阈值卖出"
HOLD_REASON = "JWZZ 持有(事件日重发)"


def build_full_signals(panel, position: float = 1.0, ctx=None) -> list[Signal]:
    """按上穿买入 / 下穿卖出生成完整目标组合信号。

    契约与旧 `jwzz_cross_all` 一致：

    * 有事件的日子把全部持仓按 `position / len(new_held)` 重新等权；
    * 卖单先发，再把新持仓整组重发（少发一条 = 静默清仓）；
    * 新买入的 meta 带 `value` 与 `rank`（按当日 JWZZ 降序）；
    * ctx 带 ST 前置开关时，在候选排名/等权前去掉当日风险警示股。
    * 停牌日不产生事件，也不占买入名额。
    """
    codes = list(panel.cols)
    days = list(panel.days)
    if not codes or not days:
        return []
    up_m = panel.up
    dn_m = panel.dn
    bar_m = panel.bar
    val_m = panel.val
    row_of = {c: i for i, c in enumerate(codes)}
    pos = min(1.0, max(0.0, float(position)))
    st_mask = st_buy_mask(ctx, days, codes) if ctx is not None else None

    signals: list[Signal] = []
    held: set[str] = set()

    for t, day in enumerate(days):
        # 卖出：昨日持仓里当日下穿的票（只看事件，不看当前是否强势）
        to_sell = {c for c in held if dn_m[row_of[c], t]}

        # 买入：当日上穿 + 有行情 + 昨日未持有；按 JWZZ 降序登记 rank
        buy_rows = [int(i) for i in np.flatnonzero(up_m[:, t])
                    if bar_m[i, t] and codes[i] not in held]
        # ST/*ST 前置过滤：在排名/等权前去掉当日风险警示股，不进成交表。
        buy_rows = filter_buy_rows(ctx, buy_rows, st_mask, t, codes)
        to_buy = [codes[i] for i in buy_rows]
        to_buy.sort(key=lambda c: -float(val_m[row_of[c], t]))

        if not to_sell and not to_buy:
            continue                                # 无穿越事件 → 不发单（ffill 维持持仓）

        new_held = (held - to_sell) | set(to_buy)

        for code in sorted(to_sell):
            signals.append(Signal(
                code=code, time=day, weight=0.0,
                reason=SELL_REASON,
                meta={"value": round(float(val_m[row_of[code], t]), 3)},
            ))

        if new_held:
            w = pos / len(new_held)
            rank_of = {c: i + 1 for i, c in enumerate(to_buy)}
            for code in sorted(new_held):
                is_new = code in rank_of
                meta = {"value": round(float(val_m[row_of[code], t]), 3)}
                if is_new:
                    meta["rank"] = rank_of[code]
                signals.append(Signal(
                    code=code, time=day, weight=w,
                    reason=BUY_REASON if is_new else HOLD_REASON,
                    meta=meta,
                ))

        held = new_held

    return signals
