# -*- coding: utf-8 -*-
"""策略：JWZZ 抄底全量买入 + 买入信号日 VALUE 门槛。

信号口径与 `jwzz_cross_all` 相同（上穿买、下穿卖、事件日整组等权重发），
默认参数取抄底稳健基准 `cost_period=10 / threshold=-150 / smooth_period=10 /
position=1`，再加一道 **VALUE 门槛**：只有当日 JWZZ 值 <= `max_buy_value` 的
上穿才买。

## VALUE 是什么

`value` = 信号日的 JWZZ 值（平滑口径 `JW_M = SMA(JWZZ, smooth_period, 1)`，
单位 ‰，见 `formulas/jwzz.py`），就是 `jwzz_cross_all_diag` 挂在买入信号
`meta.value` 上的那个数。它不是新指标，也不重新取数——发单状态机直接读面板
`panel.val`，与报告里 `buy_meta.value` 同源。

threshold=-150 时上穿当日 value 必 > -150；设 `max_buy_value=-140` 即只买
**刚过阈值、偏离还很小**（value 落在 (-150, -140]）的那批，过滤掉大幅跳空上穿。

## 默认值来自哪儿（v2：-145 → -140）

起点是 `jwzz_cross_all_diag` 诊断报告（2026-12-17）的 post-hoc 归因：value
越低越接近 -150 越好（Spearman ρ=-0.546）。随后按 `docs/jwzz-dip.md` §10.4 完成
验证并定档：

* **单变量稳健**：3 年默认池扫 `-150/-145/-140/-135`，`-145/-140/-135` 夏普全正，
  `-140` 样本 92 笔（`-145` 仅 33）、夏普 0.758、剔前 5 后 +5.3%，最优。
* **跨池稳健**：3 年 10 组随机子集 10/10 正夏普；6 年 10 组 × 两档同池配对，
  `-140` 与 `-145` 都 10/10 正，但 `-140` **10 组全部胜过 `-145`**（夏普均值
  1.002 vs 0.881、笔数 34.7 vs 23.1）。
* 据此 v2 把默认从 `-145` bump 到 `-140`。

⚠️ 仍未过闸：每组已平仓 28~42 笔（<300 少样本）、6 年成本占比偏高、
日均持仓 20~40 只（§9.13 非可执行集中组合）。这是**跨池稳健的正面观察**，
不是"已验证 alpha"，也不与 `jwzz_cross_all` 的数字混算。看夏普/回撤/笔数、
不看总收益。

## 与同类策略的区别

* `jwzz_cross_all`：无 VALUE 门槛，所有上穿都买。
* `jwzz_cross_all_diag`：发单口径同 `jwzz_cross_all`，只在 meta 挂诊断因子
  （PEAKDEV / WIN / SCR），**不参与筛选**。
* 本策略：把 value 从"只写进 meta 供归因"提升为**买入筛选条件**；卖出仍只看
  下穿，不受 VALUE 门槛影响；meta 仍带 `value` / `rank`，报告可继续做归因。

三者共用 `formulas/jwzz.jwzz_panel` 的同一份状态机与
`strategies/core/jwzz_full.build_full_signals` 的发单逻辑，口径不会漂移。

## 门槛落在哪里（为什么不动共用内核）

门槛在**本策略文件内**实现：把不达标的上穿事件从面板 `up` 矩阵里掩掉，再把
改过的面板交给原封不动的 `build_full_signals`。`build_full_signals` 只消费
`up/dn/bar/val`（不读 `bull`），所以掩 `up` 恰好只挡买入、不挡卖出，整组重发
与 held 维护仍是那份共用逻辑。这样 value 门槛作为**单一策略的专属约束**留在
策略层，不进共用内核（共用函数只服务一个调用方的约束属于过度抽象）。
注意 `meta.value` 仍取原面板的当日值（掩码只改 `up`，不改 `val`）。
"""
from __future__ import annotations

import dataclasses as dc

from formulas.jwzz import jwzz_panel

from .core.base import strategy, ParamSpec
from .core import data
from .core.jwzz_full import build_full_signals


@strategy(
    id="jwzz_cross_all_value",
    name="JWZZ抄底·VALUE门槛(全量)",
    category="趋势",
    description="JWZZ 上穿负阈值全量等权买入、下穿卖出；默认 cp10/thr−150/sm10，"
                "并只买信号日 VALUE(JWZZ 值)≤−140 的刚上穿票。VALUE 门槛经 3 年/6 年 "
                "跨池重复验证方向稳健（跨池正面观察，非已验证 alpha；少样本、成本与"
                "集中度仍未过闸）。v1 默认 −145 → v2 −140。",
    inputs=["close", "volume", "amount"],
    outputs="目标权重向量(组合占比) + 因子值(meta)",
    requires_pool=False,
    version="3",
    params=[
        ParamSpec("cost_period", "int", 10, min=2, max=250, label="成本EMA周期"),
        ParamSpec("threshold", "float", -150.0, min=-500.0, max=2000.0,
                  label="触发阈值(‰)"),
        ParamSpec("smooth_period", "int", 10, min=0, max=250, label="平滑周期"),
        ParamSpec("position", "float", 1.0, min=0.1, max=1.0, label="总仓位系数"),
        ParamSpec("max_buy_value", "float", -140.0, min=-500.0, max=2000.0,
                  label="买入VALUE上限(‰，仅刚上穿票可买；≤阈值等于不买)"),
    ],
)
def jwzz_cross_all_value(ctx, cost_period: int = 10,
                         threshold: float = -150.0, smooth_period: int = 10,
                         position: float = 1.0,
                         max_buy_value: float = -140.0) -> list:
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
    # VALUE 门槛只作用于新买入：把不达标的上穿事件从 up 矩阵里掩掉。
    # build_full_signals 只看 up/dn/bar/val（不读 bull），故卖出与整组重发不受影响。
    up = panel.up & (panel.val <= float(max_buy_value))
    return build_full_signals(dc.replace(panel, up=up), position=position, ctx=ctx)
