# -*- coding: utf-8 -*-
"""策略：JWZZ **隔日涨停预判**（用「次日涨停价」算偏离度并排序）。

## 这个策略在做什么

用户设想（2026-12-08）：JWZZ 之前是「信号日收盘成交」，成交假设不可执行；
若改成「**信号日收盘挂出涨停价条件单**，次日盘中触及涨停价即成交」，
则成交假设**可执行**（涨停价在信号日收盘就算得出，条件单挂得住、触板能成交）。

本策略把「预判」做进**信号**里：

    信号日 t 收盘：
        成本线  X3(t) = 0.01 × EMA(amount, p)(t) / EMA(volume, p)(t)     ← 只用 t 及之前
        涨停价  UP(t+1) ≈ close(t) × (1 + 幅度(code))                      ← t 收盘即可知
        预测JWZZ(t→t+1) = (UP(t+1) − X3(t)) / X3(t) × 1000
        按预测JWZZ 降序取前 N 只 → 目标组合 → **t+1 执行**（涨停价买入）
    次日 t+1 收盘：
        用**实际** JWZZ（t+1 真实数据）重新排名 → 掉出前 N 的票 → t+2 卖出

## 为什么时序是**可执行**的（这是本策略成立的前提）

1. **涨停价在 t 日收盘就算得出**：交易所规则 = round(昨收 × (1+幅度), 2)，
   昨收 = t 日收盘 → t 日收盘后就知道 t+1 的涨停价。
2. **预测只用 t 日及之前的数据**：t+1 的成交额/成交量在 t 日不可知 →
   成本线**必须**截止到 t 日（EMA 是递推的，用 t 日的完整量额）。
   → 预测值在 t 日收盘**当场可算**，不需要任何未来信息。
3. **成交在 t+1**：t 日收盘挂涨停价条件单 → t+1 盘中触及涨停价即成交
   （引擎侧 `buy_mode=limit_trigger` + `core/limit_price.limit_trigger_buy`）。

## 与既有 JWZZ 策略的关系

- **信号公式同源**：成本线与偏离度的计算复用 `formulas/jwzz.py`
  （`ema_cost_line` / `jwzz_panel`）—— 与副图 JWZZ 指标逐日可对照。
- **不同的只有「close 用什么价」**：本策略把信号日的 close 换成**次日涨停价**。
- **卖出用实际 JWZZ 排名**（与 `jwzz_cross` 同结构）：信号日收盘时用当日真实
  JWZZ 重新排前 N，掉出的票显式 `weight=0` → 次日执行卖出。
  「买入用预测口径、卖出用实际口径」是**刻意**的：买入必须在盘前决定（只能用
  预测），卖出在收盘后决定（实际值已知、更准）。

## ⚠️ 三个必须知道的局限

1. **阈值在这里没有意义**（所以本策略**不设** threshold 参数）：
   涨停溢价本身就值 1000×幅度‰（主板 100、双创 200），
   预测 JWZZ 恒 > 95 → 「是否强势」这个筛子等于没有 → **筛选完全靠排序**。
   （这与「用涨停价算 JWZZ」在既有策略上失效是同一件事，但这里排序仍然有效。）
2. **排序被板块污染**（已知）：20% 涨停的双创比 10% 的主板天生多 100‰
   → 预测值天然偏向双创。要消除需按幅度归一化（未实现，参数位见下）。
3. **涨停价取整到分的误差**：交易所涨停价四舍五入到分，而策略侧是复权价
   （复权空间没有「分」的概念）→ 只能用比例 (1+幅度) 近似，误差 ≤0.2%
   （与 `core/limit_price.BROKEN_TOL` 同量级）。引擎侧成交用**精确的 raw 涨停价**
   （`limit_trigger_buy`），两边差这一点点取整误差 —— 只影响排序的微小扰动。

## 参数

- `cost_period`：成本线 EMA 周期（默认 5，与 `jwzz_cross` 对齐；
  注意 `formulas.jwzz.DEFAULT_PERIOD` 是 13，那是指标与其它策略的默认值）。
- `top_n` / `offset` / `position`：与 `jwzz_cross` 同义（买前 N 名 / 排序偏移 / 总仓位）。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .core.base import strategy, ParamSpec, Signal
from .core import data
from .core.st_filter import filter_buy_rows, st_buy_mask
from formulas.jwzz import jwzz_panel, ema_cost_line
from core.limit_price import limit_pct

# 与 jwzz_cross 同：§五.8 生产口径复测定下的默认值（formulas 里默认 13，不共用）
DEFAULT_COST_PERIOD = 5


@strategy(
    id="jwzz_limit_pre",
    version="3",
    name="JWZZ 隔日涨停预判",
    category="趋势",
    description="用「次日涨停价」替代信号日收盘价算 JWZZ 偏离度并排序，"
                "取前 N 只；次日盘中触及涨停价即成交（需回测买入价口径选"
                "「隔日涨停触发买入」）。卖出用当日实际 JWZZ 排名。",
    inputs=["close", "volume", "amount"],
    outputs="目标权重向量(组合占比) + 因子值(meta)",
    requires_pool=False,
    params=[
        ParamSpec("cost_period", "int", DEFAULT_COST_PERIOD, min=2, max=250,
                  label="成本EMA周期"),
        ParamSpec("top_n", "int", 10, min=1, max=200, label="持仓数量上限"),
        ParamSpec("offset", "int", 0, min=0, max=200,
                  label="持仓排序偏移(0=买第1~N名；1=买第2~N+1名)"),
        ParamSpec("position", "float", 1.0, min=0.1, max=1.0, label="总仓位系数"),
    ],
)
def jwzz_limit_pre(ctx, cost_period: int = DEFAULT_COST_PERIOD,
                   top_n: int = 10, offset: int = 0,
                   position: float = 1.0) -> list:
    codes = [str(c).strip() for c in (ctx.codes or []) if c]
    if not codes:
        return []
    period = max(2, int(cost_period))
    top_n = max(1, int(top_n))
    offset = max(0, int(offset))
    pos = min(1.0, max(0.0, float(position)))

    # 主动拉取所需字段（inputs=["close","volume","amount"]）；缓存命中，无额外 I/O
    bars = data.load_bars(ctx.codes, ctx.start, ctx.end,
                          fields=["close", "volume", "amount"], adjust=ctx.adjust)
    if not bars:
        return []

    # ---- 实际 JWZZ 面板（卖出侧用；口径与 jwzz_cross 同源）----
    # threshold=0：实际口径下「是否强势」在本策略里不参与筛选（买入靠预测排序），
    #   但面板的 val（偏离度值）与 bar（当日有行情）必须一致 → 仍走同一个函数。
    panel = jwzz_panel(bars, period=period, threshold=0.0, smooth_period=0)
    if not panel.cols:
        return []
    day_index = panel.days
    cols = panel.cols
    actual_m = panel.val                          # C × T 实际偏离度
    bar_m = panel.bar                             # 当日是否有行情（停牌 False）

    # ---- 预测 JWZZ（买入侧）：close 换成**次日涨停价** ----
    # 成本线只用到**信号日**为止（EMA 递推，t 日的完整量额）→ t 日收盘当场可算。
    pred_m, ok_m = _predicted_panel(bars, cols, day_index, period)

    signals: list[Signal] = []
    held: set[str] = set()
    col_i = {c: i for i, c in enumerate(cols)}
    st_mask = st_buy_mask(ctx, day_index, cols)

    for t, day in enumerate(day_index):
        # ---- 目标组合：按**预测** JWZZ 降序取前 N（买入与卖出同一套口径）----
        # 与 jwzz_cross 完全对称，只把「排序依据」从当日实际偏离度换成
        # 「若次日涨停、当日偏离度会是多少」。掉出预测前 N → weight=0 → 次日卖出。
        pred_day = pred_m[:, t]
        valid = ok_m[:, t] & bar_m[:, t] & np.isfinite(pred_day)
        idx = np.flatnonzero(valid)
        # ST 前置过滤：在排序/截断前去掉，下一名自然补位。
        idx = filter_buy_rows(ctx, idx, st_mask, t, cols, held)
        if idx.size:
            order = idx[np.argsort(-pred_day[idx], kind="stable")]
            picks = {cols[i] for i in order[offset:offset + top_n]}
            rank_of = {cols[i]: j for j, i in enumerate(order, start=1)}
        else:
            picks = set()
            rank_of = {}

        if picks == held:
            continue                                # 成分没变 → 不发信号（ffill 维持）

        # 掉出的票显式 weight=0：不发的话这一天不会进入引擎的 rebalance_dates，
        # 「移出」根本没被登记，上一期持仓会继续持有。
        for code in sorted(held - picks):
            signals.append(Signal(code=code, time=day, weight=0.0,
                                  reason="跌出预测前N",
                                  meta={"dropped": 1}))

        if picks:
            w = pos / len(picks)
            for code in sorted(picks):
                i = col_i[code]
                signals.append(Signal(
                    code=code, time=day, weight=w,
                    reason="JWZZ 隔日涨停预判",
                    # meta 同时带**预测**与**当日实际**偏离度：
                    # 两者差得远 = 预判与现实背离（次日没涨停 / 冲高回落），
                    # 回测报告里可直接看「预判准不准」。
                    meta={"pred_jwzz": round(float(pred_day[i]), 3),
                          "actual_jwzz": round(float(actual_m[i, t]), 3),
                          "rank": rank_of.get(code, 0)},
                ))
        held = picks

    return signals


def _predicted_panel(bars: dict[str, pd.DataFrame], cols: list[str],
                     days: list[str], period: int) -> tuple[np.ndarray, np.ndarray]:
    """「预测 JWZZ」面板 = (C×T float32 值, C×T bool 可判)。

    预测值(t) = (次日涨停价(t+1) − 成本线(t)) / 成本线(t) × 1000

    - 成本线 `X3(t)` = `0.01 × EMA(amount, p)(t) / EMA(volume, p)(t)`
      —— **只用 t 日及之前**的完整量额（t+1 的量额在 t 日不可知）。
    - 次日涨停价 `UP(t+1) ≈ close(t) × (1 + 幅度(code))`
      —— 交易所规则是 round(昨收×(1+幅度), 2)，昨收 = t 日收盘；
      复权空间没有「分」的概念 → 只能用比例近似（误差 ≤0.2%）。
    - `ok(t)` = 该票 t 日有有效成本线与收盘价（否则预测不出来）。

    ⚠️ **最后一天没有次日**（`t+1` 越界）→ 该日不可判（ok=False）。
    """
    C, T = len(cols), len(days)
    out = np.zeros((C, T), dtype=np.float32)
    ok = np.zeros((C, T), dtype=bool)
    day_pos = {str(d)[:10]: i for i, d in enumerate(days)}

    for r, code in enumerate(cols):
        df = (bars or {}).get(code)
        if df is None or getattr(df, "empty", True):
            continue
        if any(c not in df.columns for c in ("close", "volume", "amount")):
            continue
        cost = ema_cost_line(df, period)
        close = pd.to_numeric(df["close"], errors="coerce")
        thr = limit_pct(code)
        # 把每票自己的交易日映射到统一轴
        idx = np.fromiter((day_pos.get(str(d)[:10], -1) for d in df.index),
                          dtype=np.int64, count=len(df))
        sel = idx >= 0
        if not sel.any():
            continue
        cost_v = cost.to_numpy(dtype=float)[sel]
        close_v = close.to_numpy(dtype=float)[sel]
        day_v = idx[sel]
        # 涨停价近似 = 收盘价 × (1+幅度)（复权口径；取整到分的误差 ≤0.2%）
        up_v = close_v * (1.0 + thr)
        good = np.isfinite(cost_v) & (np.abs(cost_v) > 1e-12) & np.isfinite(up_v) & (up_v > 0)
        with np.errstate(divide="ignore", invalid="ignore"):
            pred = np.where(good, (up_v - cost_v) / np.where(good, cost_v, 1.0) * 1000.0,
                            np.nan)
        # 「次日涨停价」对应的是**次日**（t+1）的买入 → 预测值挂在 t 日，
        # 引擎会把 t 日发出的权重右移到 t+1 执行 → 时序自洽。
        for j, d in enumerate(day_v):
            if good[j] and d >= 0:
                out[r, d] = np.float32(pred[j])
                ok[r, d] = True
    return out, ok
