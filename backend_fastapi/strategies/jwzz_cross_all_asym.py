# -*- coding: utf-8 -*-
"""策略：JWZZ **不对称上下穿阈值**（上穿买 / 下穿卖可分别设阈值）+ 可选 VALUE 门槛。

## 与对称版的关系

`jwzz_cross_all` / `jwzz_cross_all_value` 的买入与卖出共用一条 `threshold`：
上穿它买、下穿它卖。本策略把两条线拆开：

* `buy_threshold`  —— 上穿建仓线（默认 −150）
* `sell_threshold` —— 下穿卖出线（默认 −150，与买入相同即退化为对称版）

`sell_threshold != buy_threshold` 时形成**滞回带（hysteresis）**：
* 卖线**高于**买线（如买 −150 / 卖 −120）：信号一走弱就退出，回撤小、换手高；
* 卖线**低于**买线（如买 −150 / 卖 −180）：让利润奔跑、亏损也扛更久，换手低。

⚠️ "下穿买线"不是按买入价止损，而是 JWZZ 重新跌破某条成本线偏离阈值——
它跟随动态成本线、只在穿越事件日发单。盈亏意义上，卖线贴着买线时近似"小亏认赔"。

## 底座策略：VALUE 版 vs 无门槛版

`max_buy_value` 保留为 VALUE 买入门槛（与 `jwzz_cross_all_value` 同语义）：
* 设 −140（默认）→ 只买刚上穿且 `value ≤ −140` 的票 = **VALUE 底座**；
* 设为大于 `buy_threshold` 的任意值（如 2000）→ 门槛恒真 = **无门槛底座**。

两版只差这一个参数，可在同池同参下做干净 A/B。

## 口径（写死，避免与共用内核漂移）

* **两条穿越线都来自同一份 `formulas/jwzz.py`**：用同一批 bars / period / smooth_period
  构造两个面板（仅 `threshold` 不同），`up` 取买面板、`dn` 取卖面板，`val`/`bar` 两面板
  逐位相同（同输入同平滑）。严格穿越、首值不算、停牌沿用等口径全部继承内核。
* VALUE 门槛只掩 `up`（`up & (val <= max_buy_value)`），`dn` 不受影响。
* 发单交给共用的 `build_full_signals`（上穿买 / 下穿卖 / 事件日整组等权），
  本策略不自己维护 `held`——把 `up`/`dn` 换掉即可，其余口径零改动。
* `sell_threshold == buy_threshold` 且 `max_buy_value > buy_threshold` 时，与
  `jwzz_cross_all` 逐条信号全等；`max_buy_value == 买阈值档` 时与
  `jwzz_cross_all_value` 全等（单测/脚本验证）。

## 边界

* 卖线高于买线时，建仓后 JWZZ 只需回落到卖线即卖，不等跌回买线 → 持有期更短；
  卖线低于买线时相反。
* 两条阈值线都要在参数范围内；极端设置（卖线极高/极低）会让持有期趋近 0 或无限，
  属预期行为，不是 bug。
* 这是抄底家族（负阈值），不与追高族 `jwzz_cross`（正阈值）混算。
* v1：2026-12-18 新增。
"""
from __future__ import annotations

import dataclasses as dc

from formulas.jwzz import jwzz_panel

from .core.base import strategy, ParamSpec
from .core import data
from .core.jwzz_full import build_full_signals


@strategy(
    id="jwzz_cross_all_asym",
    name="JWZZ抄底·不对称上下穿(±VALUE)",
    category="趋势",
    description="JWZZ 上穿 buy_threshold 买入、下穿 sell_threshold 卖出，两条线可分别调；"
                "VALUE 门槛 max_buy_value 可切 VALUE 底座(−140)/无门槛底座(>买线)。"
                "其余口径与 jwzz_cross_all 共用同一份发单逻辑。",
    inputs=["close", "volume", "amount"],
    outputs="目标权重向量(组合占比) + 因子值(meta)",
    requires_pool=False,
    version="2",
    params=[
        ParamSpec("cost_period", "int", 10, min=2, max=250, label="成本EMA周期"),
        ParamSpec("buy_threshold", "float", -150.0, min=-500.0, max=2000.0,
                  label="上穿建仓阈值(‰)"),
        ParamSpec("sell_threshold", "float", -150.0, min=-500.0, max=2000.0,
                  label="下穿卖出阈值(‰，>买线=早卖，<买线=晚卖)"),
        ParamSpec("smooth_period", "int", 10, min=0, max=250, label="平滑周期"),
        ParamSpec("position", "float", 1.0, min=0.1, max=1.0, label="总仓位系数"),
        ParamSpec("max_buy_value", "float", -140.0, min=-500.0, max=2000.0,
                  label="买入VALUE上限(‰；>买线=无门槛底座)"),
    ],
)
def jwzz_cross_all_asym(ctx, cost_period: int = 10,
                        buy_threshold: float = -150.0,
                        sell_threshold: float = -150.0,
                        smooth_period: int = 10,
                        position: float = 1.0,
                        max_buy_value: float = -140.0) -> list:
    codes = [str(c).strip() for c in (ctx.codes or []) if str(c).strip()]
    if not codes:
        return []
    bars = data.load_bars(ctx.codes, ctx.start, ctx.end,
                          fields=["close", "volume", "amount"], adjust=ctx.adjust)
    period = max(2, int(cost_period))
    smooth_n = max(0, int(smooth_period))
    buy_thr = float(buy_threshold)
    sell_thr = float(sell_threshold)

    # 两条穿越线都来自同一份内核：同 bars/period/smooth，仅 threshold 不同。
    # val/bar 两面板逐位相同（同输入同平滑），只取买面板的 val/bar 即可。
    buy_panel = jwzz_panel(bars, period=period, threshold=buy_thr,
                           smooth_period=smooth_n)
    if not buy_panel.cols:
        return []
    if sell_thr == buy_thr:
        sell_panel = buy_panel                      # 对称：共用一份，省一次计算
    else:
        sell_panel = jwzz_panel(bars, period=period, threshold=sell_thr,
                                smooth_period=smooth_n)

    up = buy_panel.up & (buy_panel.val <= float(max_buy_value))   # VALUE 门槛只挡买入
    merged = dc.replace(buy_panel, up=up, dn=sell_panel.dn)
    return build_full_signals(merged, position=position, ctx=ctx)
