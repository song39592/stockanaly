# -*- coding: utf-8 -*-
"""策略：JWZZ 抄底全量买入 + 买入信号日筹码诊断。

与 `jwzz_cross_all` 完全相同的信号口径（上穿买、下穿卖、有事件日整组等权重发），
默认参数取当前抄底稳健基准：`cost_period=10 / threshold=-150 / smooth_period=10 /
position=1`。止损不在策略默认里，由回测范围的止盈止损档位单独配置。

新增能力：只对**新买入信号**在 `Signal.meta` 写入信号日诊断值：

    signal_date   信号发生日（执行日是下一交易日，两者不能混）
    PEAKDEV       峰位价相对当日收盘价偏离（%）
    WIN           当日收盘价对应的筹码获利比例（0~100）
    SCR           SCR90（越小越集中）

这些值只做归因 / IC 分析，**不参与目标权重、不改变买卖时点**。
计算统一走 `strategies/core/chip_signal_meta.py`，与指标层共用公式内核。
"""
from __future__ import annotations

from formulas.jwzz import jwzz_panel

from .core.base import strategy, ParamSpec
from .core import data
from .core.chip_signal_meta import attach_buy_chip_meta
from .core.jwzz_full import build_full_signals


@strategy(
    id="jwzz_cross_all_diag",
    name="JWZZ抄底·全量(信号诊断)",
    category="趋势",
    description="JWZZ 上穿负阈值全量等权买入、下穿卖出；默认用抄底稳健基准 "
                "cp10/thr−150/sm10。买入信号 meta 带信号日 PEAKDEV/WIN/SCR，仅用于归因。",
    inputs=["close", "volume", "amount"],
    outputs="目标权重向量(组合占比) + 买入信号日 PEAKDEV/WIN/SCR(meta)",
    requires_pool=False,
    version="2",
    params=[
        ParamSpec("cost_period", "int", 10, min=2, max=250, label="成本EMA周期"),
        ParamSpec("threshold", "float", -150.0, min=-500.0, max=2000.0,
                  label="触发阈值(‰)"),
        ParamSpec("smooth_period", "int", 10, min=0, max=250, label="平滑周期"),
        ParamSpec("position", "float", 1.0, min=0.1, max=1.0, label="总仓位系数"),
    ],
)
def jwzz_cross_all_diag(ctx, cost_period: int = 10,
                        threshold: float = -150.0, smooth_period: int = 10,
                        position: float = 1.0) -> list:
    codes = [str(c).strip() for c in (ctx.codes or []) if str(c).strip()]
    if not codes:
        return []
    bars = data.load_bars(ctx.codes, ctx.start, ctx.end,
                          fields=["close", "volume", "amount"], adjust=ctx.adjust)
    panel = jwzz_panel(bars, period=max(2, int(cost_period)),
                       threshold=float(threshold),
                       smooth_period=max(0, int(smooth_period)))
    signals = build_full_signals(panel, position=position, ctx=ctx)
    # 诊断值按信号日截止取行情；失败只丢 meta，不影响交易信号。
    attach_buy_chip_meta(signals)
    return signals
