# -*- coding: utf-8 -*-
"""P0-1 双均线 + 量能过滤（趋势跟踪样板）—— 组合权重契约实现。

语义：短均线上穿长均线（金叉）进入多头状态、下穿（死叉）退出；
金叉那一刻可选「放量确认」与「长期趋势向上」两道**入场过滤**。
过滤只管入场，不逐日打散持仓：建仓后一直持有到死叉或跌出前 N。

实现与 `strategies/macd.py` 同构（状态矩阵 + 完整目标组合 + 整组重发）：
  1. 逐票算双均线状态，规约到统一交易日轴，堆成 `state` / `strength` / `vol_ratio` 矩阵；
  2. 每交易日取处于多头状态的票，按 strength 降序取前 `top_n` 只构成目标组合；
  3. 目标组合变化时才发信号（不变靠引擎 ffill 维持）；
  4. 掉出的票显式发 `weight=0`，入选的发 `position / len(picks)`。
  漏发一条不会「静默少卖」——引擎会把调仓日未输出的 code 记为 0；
  反过来若整日不发信号，这一天不进 `rebalance_dates`，卖单就丢了（第 4 条的意义）。

均线只从 `formulas/ma_cross.py` 取（其底层复用 `formulas.market.moving_average`），
本文件不写 rolling 口径，避免指标与策略各算一条线。

⚠️ ST 前置过滤：股票池勾了 ST/*ST 且 `st_build_mode=block` 时，
风险警示股在**排名/截断前**剔除，下一名自然补位；已持有的票不受前置过滤影响
（戴帽后仍按死叉正常卖出），见 `core/st_filter.py`。
"""
from __future__ import annotations

import numpy as np

from .core.base import strategy, ParamSpec, Signal
from .core import data
from .core.st_filter import filter_buy_rows, st_buy_mask
from formulas.ma_cross import ma_cross_states


def _on(value) -> bool:
    """choice 控件传 'yes'/'no'；单测与代码直调也容忍 bool/数字。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in ("yes", "on", "true", "1")


@strategy(
    id="ma_cross",
    version="1",
    name="双均线+量能过滤",
    category="趋势",
    description="短均线上穿长均线金叉买入、死叉卖出；金叉日可选放量确认与"
                "长期趋势过滤，持仓按信号强度取前 N 只等权。",
    inputs=["close", "volume"],
    outputs="目标权重向量(组合占比) + 因子值(meta)",
    params=[
        ParamSpec("fast", "int", 5, min=2, max=120, label="短均线"),
        ParamSpec("slow", "int", 20, min=5, max=250, label="长均线"),
        ParamSpec("top_n", "int", 20, min=1, max=200, label="持仓数量上限"),
        ParamSpec("position", "float", 1.0, min=0.1, max=1.0, label="总仓位系数"),
        ParamSpec("use_volume_filter", "choice", "yes", choices=["yes", "no"],
                  label="金叉放量确认"),
        ParamSpec("vol_ma_period", "int", 20, min=5, max=120, label="均量窗口"),
        ParamSpec("vol_mult", "float", 1.5, min=1.0, max=5.0, label="放量倍数阈值"),
        ParamSpec("use_trend_filter", "choice", "no", choices=["yes", "no"],
                  label="长期趋势过滤"),
        ParamSpec("trend_period", "int", 200, min=20, max=500, label="长期均线窗口"),
    ],
)
def ma_cross(ctx, fast: int = 5, slow: int = 20, top_n: int = 20,
             position: float = 1.0, use_volume_filter="yes", vol_ma_period: int = 20,
             vol_mult: float = 1.5, use_trend_filter="no",
             trend_period: int = 200) -> list:
    codes = [str(c).strip() for c in (ctx.codes or []) if str(c).strip()]
    if not codes:
        return []

    fast, slow = int(fast), int(slow)
    top_n = max(1, int(top_n))
    pos = min(1.0, max(0.0, float(position)))   # 上限 1：同日 Σweight≤1 的硬契约
    use_vol = _on(use_volume_filter)
    use_trend = _on(use_trend_filter)
    vol_ma_period = max(2, int(vol_ma_period))
    trend_period = max(2, int(trend_period))
    need = max(fast, slow) + 1

    # 量能确认要 volume，趋势过滤只用 close；但 inputs 声明了 close+volume，
    # 关掉量能时也不额外省列（缓存按列并集命中，无重复读盘）。
    bars = data.load_bars(ctx.codes, ctx.start, ctx.end,
                          fields=["close", "volume"], adjust=ctx.adjust)

    # ---- 统一交易日轴（组合决策必须在同一天做）----
    seen: set[str] = set()
    for df in bars.values():
        for d in df.index:
            seen.add(str(d)[:10])
    if not seen:
        return []
    day_index = sorted(seen)
    day_pos = {d: i for i, d in enumerate(day_index)}
    T = len(day_index)

    cols: list[str] = []
    rows_state: list[np.ndarray] = []
    rows_strength: list[np.ndarray] = []
    rows_vol: list[np.ndarray] = []

    for code, df in bars.items():
        if df is None or df.empty or "close" not in df.columns:
            continue
        close = df["close"].astype(float)
        if len(close) < need:
            continue
        if use_vol and "volume" not in df.columns:
            # 缺列 = 不知道，不是「今天没放量」：显式留痕，别静默不出信号
            data.record_skip(code, "ma_cross 缺 volume 列（金叉放量确认不可用）")
            continue
        vol = df["volume"] if use_vol else None
        r = ma_cross_states(
            close, vol, fast=fast, slow=slow,
            vol_ma_period=vol_ma_period, vol_mult=float(vol_mult),
            use_volume_filter=use_vol, trend_period=trend_period,
            use_trend_filter=use_trend)
        if not r.valid.any():
            continue

        idx = np.fromiter((day_pos[str(d)[:10]] for d in close.index),
                          dtype=np.int64, count=len(close))
        srow = np.zeros(T, dtype=bool)
        srow[idx] = r.state
        frow = np.zeros(T, dtype=np.float32)
        frow[idx] = r.strength
        vrow = np.zeros(T, dtype=np.float32)
        vrow[idx] = r.vol_ratio

        cols.append(code)
        rows_state.append(srow)
        rows_strength.append(frow)
        rows_vol.append(vrow)

    if not cols:
        return []

    state_m = np.stack(rows_state, axis=0)       # C × T
    strength_m = np.stack(rows_strength, axis=0) # C × T，float32
    vol_m = np.stack(rows_vol, axis=0)           # C × T，float32

    signals: list[Signal] = []
    held: set[str] = set()                       # 自己维护持仓集合
    st_mask = st_buy_mask(ctx, day_index, cols)

    for t, day in enumerate(day_index):
        day_bull = np.flatnonzero(state_m[:, t])
        # ST 前置过滤：排名/截断之前去掉当日风险警示股，下一名自然补位
        day_bull = filter_buy_rows(ctx, day_bull, st_mask, t, cols, held)
        # ⚠️ 不能在候选为空时提前 continue：全部持仓同日死叉时，
        # 早退会让 weight=0 一条都发不出去 → 该日不进 rebalance_dates → 该卖没卖。
        # 强度降序；同强度保持列序（stable），保证可复现、不依赖 dict 顺序
        order = day_bull[np.argsort(-strength_m[day_bull, t], kind="stable")]
        top = order[:top_n]
        picks = {cols[i] for i in top}

        if picks == held:
            continue                              # 成分没变 → 不发信号（ffill 维持）

        # 掉出的票显式 weight=0：不发的话这一天不进 rebalance_dates，卖单丢。
        for code in sorted(held - picks):
            signals.append(Signal(code=code, time=day, weight=0.0,
                                  reason="均线死叉/跌出前N",
                                  meta={"dropped": 1, "ma_cross": 1}))

        w = (pos / len(picks)) if picks else 0.0
        info = {cols[i]: (float(strength_m[i, t]), float(vol_m[i, t])) for i in top}
        for rank, code in enumerate(sorted(picks), start=1):
            strength, vol_ratio = info[code]
            signals.append(Signal(
                code=code, time=day, weight=w, reason="均线金叉（多头状态）",
                meta={"strength": round(strength, 6),
                      "vol_ratio": round(vol_ratio, 6), "rank": rank,
                      "ma_cross": 1},
            ))
        held = picks

    return signals


__all__ = ["ma_cross"]
