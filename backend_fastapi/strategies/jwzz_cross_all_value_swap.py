# -*- coding: utf-8 -*-
"""策略：JWZZ 抄底 + VALUE 买入门槛 + **持仓上限内按 VALUE 换仓**。

## 与 `jwzz_cross_all_value` 的关系

信号与 VALUE 门槛完全同源（同一 `formulas/jwzz.jwzz_panel`、同一 `up/dn/bar/val`
面板、同一 `max_buy_value` 买入掩码），**只多一条持仓上限约束**：

> 同时最多持 `top_n` 只；某日有达标新上穿票、但名额已满时，若新票的 VALUE
> 比持仓中最差（VALUE 最大）的那只更小（更接近 −150、质量更好），则**卖掉最差
> 那只、换入新票**；否则不动。名额没满则直接买入。

`top_n=0`（默认）时**不设上限**，行为与 `jwzz_cross_all_value` 逐条信号一致
（单测断言），这样"加约束 vs 不加"可以做干净的单变量 A/B。

## 为什么换仓判据是 VALUE 而不是 JWZZ 排序

抄底口径里 VALUE（信号日 JWZZ 值，单位 ‰）越小 = 上穿时偏离阈值越小 =
`jwzz_cross_all_diag` 诊断出的 ρ=−0.546 方向（越低越好），且 §10.4 扫阈值已验证
`-140` 优于更宽的 `-135`。所以"谁更值得留在组合里"用同一把尺子 VALUE 量，
不引入第二套排序口径（跨策略共用口径只此一份，见 ARCHITECTURE.md）。
新票必须**严格小于**被换票的 VALUE 才换（相等不换 → 避免无意义换手）。

## 发单口径（写死，否则与共用内核漂移）

* 面板：`jwzz_panel(cp, thr, sm)`；买入先把不达标的上穿从 `up` 掩掉
  （`up & (val <= max_buy_value)`），`build_full_signals` 那套不复用——本策略
  自己维护 `held`，因为换仓要跨持仓比较 VALUE，共用内核没有这个状态。
* **卖出①（下穿）**：持仓中当日 `dn` 的票 → weight=0，reason="JWZZ 下穿阈值卖出"。
  卖出永远优先于换仓：一只票当日既下穿又是最差，按"下穿卖"处理，不记成换出。
* **换出②（满仓换仓）**：名额满且发生替换时，被换掉的持仓 → weight=0，
  reason="VALUE换出(更优候选)"，`meta` 带 `swapped_out=1` 与新票 `code` 便于归因。
* **买入**：达标 `up` 且 `bar`（非停牌）且未在持仓中的票。名额有空则按 VALUE
  升序补入；名额满则用候选中最小的 vs 持仓中最大的逐个替换（每轮换一只，直到
  候选 VALUE 不再更小或无候选）。新买/换入的 `meta` 带 `value` 与 `rank`
  （按当日候选 VALUE 升序），换入的额外带 `swapped_in=1`。
* **整组重发**：任一事件日（有买/有卖/有换）把最终持仓按 `position / len(held)`
  整组重发；无事件日不发单（ffill 维持）。少发一条 = 静默清仓，故整组必须发齐。
* 权重分母 = **实际持仓数**（不是 top_n）：名额没补满时差额是现金，与引擎
  "买不进的份额留现金、不重分配"同一口径。
* 逐票跳过（无行情/停牌）不单独调用 `record_skip` ——本策略用 `panel.bar` 过滤，
  与 `jwzz_cross_all` 同源；`bar=False` 的票不占名额、不发信号。

## 边界

* `threshold=-150` 时上穿当日 value 必 > −150；`max_buy_value=-140` 即只买
  `(-150,-140]` 的刚上穿票；设 `<= threshold` 等于不买（预期退化）。
* 这是**事件驱动 + 名额上限**，不是每日横截面取前 N（`jwzz_cross` 那套）——
  无新上穿、无下穿、名次没变就不发单，换手天然受限。
* 与 `jwzz_cross_all_value` 同为抄底家族，数字可对照（同池同参唯一变量=持仓上限），
  但不与追高族 `jwzz_cross` 混算。
* v1：2026-12-18 新增；`top_n=0` 默认（与母策略等价），无历史版本。
"""
from __future__ import annotations

import dataclasses as dc

import numpy as np

from formulas.jwzz import jwzz_panel

from .core.base import strategy, ParamSpec, Signal
from .core import data

BUY_REASON = "JWZZ 上穿阈值买入"
SELL_REASON = "JWZZ 下穿阈值卖出"
HOLD_REASON = "JWZZ 持有(事件日重发)"
SWAP_REASON = "VALUE换出(更优候选)"


@strategy(
    id="jwzz_cross_all_value_swap",
    name="JWZZ抄底·VALUE门槛+持仓换仓",
    category="趋势",
    description="JWZZ 上穿负阈值全量等权 + VALUE 买入门槛；默认 cp10/thr−150/sm10/"
                "value≤−140。多一条可选持仓上限 top_n（0=不限，与 jwzz_cross_all_value "
                "逐条等价）：满仓时新上穿票 VALUE 更小则换掉持仓中最差的那只。"
                "top_n>0 时是事件驱动换仓，不是每日横截面排序。",
    inputs=["close", "volume", "amount"],
    outputs="目标权重向量(组合占比) + 因子值(meta)",
    requires_pool=False,
    version="1",
    params=[
        ParamSpec("cost_period", "int", 10, min=2, max=250, label="成本EMA周期"),
        ParamSpec("threshold", "float", -150.0, min=-500.0, max=2000.0,
                  label="触发阈值(‰)"),
        ParamSpec("smooth_period", "int", 10, min=0, max=250, label="平滑周期"),
        ParamSpec("position", "float", 1.0, min=0.1, max=1.0, label="总仓位系数"),
        ParamSpec("max_buy_value", "float", -140.0, min=-500.0, max=2000.0,
                  label="买入VALUE上限(‰，仅刚上穿票可买；≤阈值等于不买)"),
        ParamSpec("top_n", "int", 0, min=0, max=200,
                  label="持仓上限(0=不限，与jwzz_cross_all_value等价)"),
    ],
)
def jwzz_cross_all_value_swap(ctx, cost_period: int = 10,
                              threshold: float = -150.0, smooth_period: int = 10,
                              position: float = 1.0,
                              max_buy_value: float = -140.0,
                              top_n: int = 0) -> list:
    codes = [str(c).strip() for c in (ctx.codes or []) if str(c).strip()]
    if not codes:
        return []
    bars = data.load_bars(ctx.codes, ctx.start, ctx.end,
                          fields=["close", "volume", "amount"], adjust=ctx.adjust)
    panel = jwzz_panel(bars, period=max(2, int(cost_period)),
                       threshold=float(threshold),
                       smooth_period=max(0, int(smooth_period)))
    if not panel.cols:
        return []

    cols = list(panel.cols)
    days = list(panel.days)
    up_m = panel.up & (panel.val <= float(max_buy_value))   # VALUE 门槛只挡买入
    dn_m, bar_m, val_m = panel.dn, panel.bar, panel.val
    row_of = {c: i for i, c in enumerate(cols)}
    pos = min(1.0, max(0.0, float(position)))
    cap = max(0, int(top_n))

    signals: list[Signal] = []
    held: set[str] = set()

    for t, day in enumerate(days):
        # ① 下穿卖出（优先于换仓）
        to_sell = {c for c in held if dn_m[row_of[c], t]}
        # ② 达标新上穿候选（VALUE 升序 = 越接近阈值越优先），停牌不占名额
        cand = [cols[i] for i in np.flatnonzero(up_m[:, t])
                if bar_m[i, t] and cols[i] not in held]
        cand.sort(key=lambda c: float(val_m[row_of[c], t]))

        swapped_out: dict[str, str] = {}   # 被换出的票 → 换入它的新票 code
        to_buy: list[str] = []
        new_held = held - to_sell

        if cap > 0:
            for code in cand:                       # VALUE 升序逐个处理
                room = cap - len(new_held)
                if room > 0:
                    to_buy.append(code)             # 有名额：直接买
                    new_held.add(code)
                else:
                    # 满仓：与持仓中 VALUE 最大者比较，严格更小才换
                    if not new_held:
                        break
                    worst = max(new_held,
                                key=lambda c: float(val_m[row_of[c], t]))
                    if float(val_m[row_of[code], t]) < float(val_m[row_of[worst], t]):
                        new_held.remove(worst)
                        new_held.add(code)
                        swapped_out[worst] = code
                        to_buy.append(code)
                    # 否则不换，继续看下一个候选（后面 VALUE 更大，也换不动）
        else:
            to_buy = list(cand)                     # top_n=0：不限，与母策略一致
            new_held = new_held | set(cand)

        if not to_sell and not to_buy and not swapped_out:
            continue                                # 无事件 → 不发单（ffill 维持）

        rank_of = {c: i + 1 for i, c in enumerate(to_buy)}
        for code in sorted(to_sell):
            signals.append(Signal(
                code=code, time=day, weight=0.0, reason=SELL_REASON,
                meta={"value": round(float(val_m[row_of[code], t]), 3)}))
        for worst, new_code in sorted(swapped_out.items()):
            signals.append(Signal(
                code=worst, time=day, weight=0.0, reason=SWAP_REASON,
                meta={"value": round(float(val_m[row_of[worst], t]), 3),
                      "swapped_out": 1, "swapped_in": new_code}))

        if new_held:
            w = pos / len(new_held)                 # 分母=实际持仓数，未补满留现金
            for code in sorted(new_held):
                is_new = code in rank_of
                meta = {"value": round(float(val_m[row_of[code], t]), 3)}
                if is_new:
                    meta["rank"] = rank_of[code]
                    if code in swapped_out.values():
                        meta["swapped_in"] = 1
                signals.append(Signal(
                    code=code, time=day, weight=w,
                    reason=BUY_REASON if is_new else HOLD_REASON,
                    meta=meta))

        held = new_held

    return signals
