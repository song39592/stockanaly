# -*- coding: utf-8 -*-
"""RPS 三线红策略：三线同时达标买入，任一跌破三线卖出。

## 三线定义（本文件权威）

三线 = RPS50 / RPS120 / RPS250（与 RPS 页面同一套横截面口径：
全市场 N 日涨幅百分比排名 ×100）。策略不自己 import indicators，
统一走 `data.load_strong_pool(..., periods=(50, 120, 250))`，
该函数内部复用 `indicators.rps_data.market_rps`，避免「页面一套、策略一套」。

## 买卖口径

* **三线红（买入）**：RPS50、RPS120、RPS250 **全部 ≥ 阈值**（默认 90）。
  候选按 `min(三线)` 降序 → `avg(三线)` 降序 → 代码升序排名；
  只对尚未持仓、且槽位未满的票建仓。
* **低于三线（卖出）**：已持仓票**任一** RPS 低于阈值，或三线值不可得 /
  当日不在横截面池 → 立即发 `weight=0` 清仓。
  🔴 这里按「任一跌破」解释「低于三线」；三条全跌破才卖会明显放宽卖出条件。
* **持有**：买入后不因排名下滑卖出 —— 只要仍满足三线红就继续持有，
  槽位让给新入池票只发生在「卖出腾出槽位」之后。

## 仓位口径

每只固定 `M`（默认 0.05 = 1/20），最大持仓数 =
`min(top_n, floor(1 / M))`，因此同一日 `Σweight ≤ 1` 恒成立。
引擎的「单股仓位上限」如更严，仍由引擎取更严者（两层独立）。

## 组合重发契约

有买入或卖出事件的日子，除显式给卖出票 `weight=0` 外，
还会把**当前完整目标组合**逐只重发；无事件的日子不发信号，
由引擎前向填充既有权重（不会凭空清仓）。

## 归因

`reason` 人读；`meta` 落 `rps50/rps120/rps250/min_rps/rank/M`，
卖出侧落 `exit/trigger/threshold` 与上一交易日已知的三线值。
"""
from __future__ import annotations

import math

from .core.base import strategy, ParamSpec, Signal, checkpoint
from .core.st_filter import filter_buy_codes, st_buy_mask
from .core import data

_PERIODS = (50, 120, 250)
_KEYS = ("rps50", "rps120", "rps250")


@strategy(
    id="rps_three_red",
    name="RPS三线红买入/低于三线卖出",
    category="选股",
    description="RPS50/RPS120/RPS250 三线全部≥阈值（默认90）时按三线强度排名买入，"
                "每只固定仓位 M；持有期间任一 RPS 低于阈值即清仓，排名下滑不卖。",
    inputs=["close"],
    outputs="目标权重向量(组合占比) + 三线RPS因子(meta)",
    requires_pool=False,
    params=[
        ParamSpec("rps_threshold", "int", 90, min=50, max=100,
                  label="三线红阈值(三条RPS均≥)"),
        ParamSpec("top_n", "int", 10, min=1, max=200, label="最大持仓数"),
        ParamSpec("M", "float", 0.05, min=0.01, max=0.2,
                  label="单股仓位M(0.05=1/20)"),
    ],
    version="2",
)
def rps_three_red(ctx, rps_threshold: int = 90, top_n: int = 10,
                  M: float = 0.05) -> list:
    codes = [str(c).strip() for c in (ctx.codes or []) if str(c).strip()]
    if not codes:
        return []

    thr = max(50, min(100, int(rps_threshold)))
    top_n = max(1, int(top_n))
    w = min(0.2, max(0.01, float(M)))
    max_holdings = min(top_n, int(math.floor((1.0 + 1e-9) / w)))
    universe = set(codes)

    start = str(ctx.start)[:10] if ctx.start else None
    end = str(ctx.end)[:10] if ctx.end else None
    pool, _change, err = data.load_strong_pool(
        start, end, threshold=thr, periods=_PERIODS, warmup_days=30)
    if err or not pool:
        return []

    def in_range(d: str) -> bool:
        if start and d < start:
            return False
        if end and d > end:
            return False
        return True

    dates = [d for d in sorted(pool) if in_range(d)]
    signals: list[Signal] = []
    held: set[str] = set()
    last_vals: dict[str, dict] = {}
    st_mask = st_buy_mask(ctx, dates, universe)
    code_index = {str(c): i for i, c in enumerate(universe)}

    for i, day in enumerate(dates):
        checkpoint()
        row = pool.get(day, {})

        # 当日三线红候选（load_strong_pool 只返回 max≥阈值 的票，这里再收紧到「三条均≥」）
        candidates: dict[str, dict] = {}
        for code in universe:
            raw = row.get(code)
            if not raw:
                continue
            vals = [raw.get(k) for k in _KEYS]
            if any(v is None for v in vals):
                data.record_skip(code, "RPS三线值不可得")
                continue
            r50, r120, r250 = (round(float(v), 2) for v in vals)
            if min(r50, r120, r250) < thr:
                continue
            candidates[code] = {
                "rps50": r50,
                "rps120": r120,
                "rps250": r250,
                "min_rps": round(min(r50, r120, r250), 2),
                "avg_rps": round((r50 + r120 + r250) / 3.0, 2),
            }

        candidate_codes = filter_buy_codes(ctx, candidates.keys(), st_mask, i,
                                           code_index, held)
        ordered = sorted(
            candidate_codes,
            key=lambda c: (-candidates[c]["min_rps"], -candidates[c]["avg_rps"], c),
        )
        rank_map = {c: i + 1 for i, c in enumerate(ordered)}

        # 低于三线：任一 RPS 跌破阈值 / 数据不可得 / 不在横截面池 → 显式清仓
        exits = sorted(held - set(candidates))
        if exits:
            for code in exits:
                meta = {"exit": 1, "trigger": "below_three_lines", "threshold": thr}
                known = last_vals.get(code, {})
                for k in ("rps50", "rps120", "rps250", "min_rps"):
                    if k in known:
                        meta[k] = known[k]
                signals.append(Signal(
                    code=code, time=day, weight=0.0,
                    reason="低于RPS三线（任一RPS低于阈值/不可得）卖出",
                    meta=meta,
                ))
            held.difference_update(exits)

        # 三线红买入：按三线强度从强到弱补槽，只买尚未持仓的新票
        room = max_holdings - len(held)
        entries = [c for c in ordered if c not in held][:max(0, room)]
        if entries:
            held.update(entries)

        # 有事件的日子整组重发：退出票已发 0，其余持仓按固定 M 重发
        if exits or entries:
            for code in sorted(held):
                vals = candidates.get(code) or last_vals.get(code) or {}
                meta = {k: vals[k] for k in ("rps50", "rps120", "rps250", "min_rps")
                        if k in vals}
                if code in rank_map:
                    meta["rank"] = rank_map[code]
                meta["M"] = w
                signals.append(Signal(
                    code=code, time=day, weight=w,
                    reason="RPS三线红买入/持有",
                    meta=meta,
                ))

        last_vals = {c: dict(candidates[c]) for c in held if c in candidates}

    return signals
