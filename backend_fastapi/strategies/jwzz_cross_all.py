# -*- coding: utf-8 -*-
"""策略：JWZZ 上穿阈值买入 / 下穿阈值卖出（全量、无持仓上限）。

通达信原始语义：

    X_3  := 0.01 * EMA(AMOUNT, 13) / EMA(VOL, 13);
    JWZZ := (CLOSE - X_3) / X_3 * 1000;
    强势 := 95;

JWZZ = 收盘价相对「N 日资金成本线」的偏离度（‰），+95 表示股价高出成本线 9.5%。
本策略把它当**穿越事件**：上穿阈值那天买入，下穿阈值那天卖出。

⚠️ **v2 修正口径**：v1 用 `bull`（当前 JWZZ > 阈值的**状态**）构造买入集合，
   靠「强势集合变化」才发单 —— 表达的是「大于即持有」，不是文档宣称的「上穿事件」。
   v2 改用 `formulas/jwzz.py` 的**上穿事件** `up` 触发买入、**下穿事件** `dn`
   触发卖出；停牌日没有行情（`bar=False`），不产生事件、不占买入名额。
   （`bull` 本身由 `up`/`dn` 派生，常规数据下两版信号接近；v2 的价值是把口径
   写成显式事件、补上停牌过滤，并 bump 版本让两版报告可区分。）

## 与 jwzz_cross（取前 N）的区别

`jwzz_cross` 是「每日取当日强势票按 JWZZ 降序取前 top_n 只」的**组合选股**口径，
带持仓数量上限、便于横向对比。本策略是**直接的信号口径**：

    · 不做持仓数量上限（top_n），上穿事件的票全部买入、等权持有；
    · 只有上穿那天买、下穿那天卖，已在强势区但没事件的票不重复发单；
    · 有事件的那天把全部持仓按 `position / 持仓数` 重新等权；
    · 持仓数随市场强弱自然伸缩（上穿多就拿得多，下穿了就少）。

二者底层共用 `formulas/jwzz.py` 的同一份状态机与穿越判定，与副图指标逐日可对照，
只是「取哪些票 / 何时发单」的口径不同。

## 实盘注意

与 jwzz_cross 同样：原始 JWZZ 在震荡期被反复穿越，持仓可能只有 1~2 天、
交易成本吃掉收益。缓解手段（沿用其设计）：
  * smooth_period > 0：改用 JW_M = SMA(JWZZ, N, 1) 触发，假突破减少；
    量级约为原始 1/5~1/6，阈值需相应调到 20~30；
  * 调高 threshold：只在偏离度显著走强时才建仓。
"""
from __future__ import annotations

from .core.base import strategy, ParamSpec
from .core import data
from .core.jwzz_full import build_full_signals
from formulas.jwzz import DEFAULT_PERIOD, jwzz_panel


@strategy(
    id="jwzz_cross_all",
    name="JWZZ 上穿/下穿(全量)",
    category="趋势",
    description="价量偏离度 JWZZ 上穿阈值（默认 95‰）那天买入、下穿那天卖出；"
                "不限制持仓数量，有事件的日子全部持仓等权（直接的『上穿买、下穿卖』）。",
    inputs=["close", "volume", "amount"],
    outputs="目标权重向量(组合占比) + 因子值(meta)",
    requires_pool=False,
    # v2：买入由「当前强势状态」改为「上穿事件」（dn 早已是下穿事件）；口径变了必须 bump
    version="4",
    params=[
        ParamSpec("cost_period", "int", DEFAULT_PERIOD, min=2, max=250,
                   label="成本EMA周期"),
        ParamSpec("threshold", "float", 95.0, min=-500.0, max=2000.0,
                   label="触发阈值(‰)"),
        ParamSpec("smooth_period", "int", 0, min=0, max=250,
                   label="平滑周期(0=原始JWZZ；>0需把阈值调低约5倍)"),
        ParamSpec("position", "float", 1.0, min=0.1, max=1.0, label="总仓位系数"),
    ],
)
def jwzz_cross_all(ctx, cost_period: int = DEFAULT_PERIOD, threshold: float = 95.0,
                   smooth_period: int = 0, position: float = 1.0) -> list:
    codes = [str(c).strip() for c in (ctx.codes or []) if str(c).strip()]
    if not codes:
        return []
    period = max(2, int(cost_period))
    thr = float(threshold)
    smooth_n = max(0, int(smooth_period))
    pos = min(1.0, max(0.0, float(position)))

    # 主动拉取所需字段（inputs=["close","volume","amount"]）；缓存命中，无额外 I/O
    bars = data.load_bars(ctx.codes, ctx.start, ctx.end,
                          fields=["close", "volume", "amount"], adjust=ctx.adjust)

    # ---- 统一交易日轴 + 强势状态（**口径在 formulas/jwzz.py**，与本策略同源）----
    # 穿越判定 / 状态机 / 停牌沿用 / 统一轴对齐都在公式层，
    # 与 `jwzz_cross`、`jwzz_hold` 共用同一份实现 —— 各写一份 = 同一口径两个数、
    # 两边都不报错。
    panel = jwzz_panel(bars, period=period, threshold=thr, smooth_period=smooth_n)
    if not panel.cols:
        return []

    # 发单契约与诊断版共用同一份实现：上穿买、下穿卖、事件日整组等权重发。
    return build_full_signals(panel, position=pos, ctx=ctx)
