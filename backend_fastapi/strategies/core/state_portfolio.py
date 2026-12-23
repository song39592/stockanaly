# -*- coding: utf-8 -*-
"""状态矩阵 → 组合权重信号的**共用骨架**（从 `strategies/ma_cross.py` 抽取）。

策略层只负责逐票算出「多头状态」与「排序强度」矩阵，本模块统一负责：
ST 买入前置过滤、按强度 stable 降序取前 `top_n`、整组重发完整目标组合、
掉出显式发 `weight=0`、`checkpoint()` 与策略标记 `meta`。

契约（与 `ma_cross.py` 一致）：策略自己维护 `held`；目标组合不变时不发信号
（引擎 ffill 维持）；掉出票必须显式发 0，否则当日不进 `rebalance_dates`、
卖单会丢。ST 过滤只作用于新买入候选，已持有票戴帽不被强制卖出。
"""
from __future__ import annotations

import numpy as np

from . import data
from .base import Signal, checkpoint
from .st_filter import filter_buy_rows, st_buy_mask


def build_state_matrices(ctx, *, fields: list[str], need: int, tag: str,
                         compute):
    """加载日线 → 统一交易日轴 → 逐票算 `(state, strength, extras)` 矩阵。

    `compute(df)` 返回 `(state[bool], strength[float], extras[dict[str, array]])`；
    缺列 / 短历史票显式 `data.record_skip` 留痕，不猜信号。
    返回 `(day_index, cols, state_m, strength_m, extras_m)`（均为 C×T）；
    无可用标的返回 None。
    """
    codes = [str(c).strip() for c in (ctx.codes or []) if str(c).strip()]
    if not codes:
        return None
    bars = data.load_bars(ctx.codes, ctx.start, ctx.end,
                          fields=fields, adjust=ctx.adjust)
    seen: set[str] = set()
    for df in bars.values():
        if df is None or getattr(df, "empty", True):
            continue
        seen.update(str(d)[:10] for d in df.index)
    if not seen:
        return None
    day_index = sorted(seen)
    day_pos = {d: i for i, d in enumerate(day_index)}
    T = len(day_index)

    cols: list[str] = []
    rows_state: list[np.ndarray] = []
    rows_strength: list[np.ndarray] = []
    extra_keys: list[str] | None = None
    extra_rows: dict[str, list[np.ndarray]] = {}
    for raw_code, df in bars.items():
        code = str(raw_code)
        if df is None or getattr(df, "empty", True):
            continue
        missing = [col for col in fields if col not in df.columns]
        if missing:
            data.record_skip(code, f"{tag} 缺 {'/'.join(missing)} 列")
            continue
        if len(df) < need:
            data.record_skip(code, f"{tag} 数据不足 {len(df)}<{need}")
            continue
        res = compute(df)
        if res is None:
            continue
        state, strength, extras = res
        idx = np.fromiter((day_pos[str(d)[:10]] for d in df.index),
                          dtype=np.int64, count=len(df))
        srow = np.zeros(T, dtype=bool)
        srow[idx] = np.asarray(state, dtype=bool)
        frow = np.zeros(T, dtype=np.float32)
        frow[idx] = np.nan_to_num(np.asarray(strength, dtype=np.float32),
                                  nan=0.0, posinf=0.0, neginf=0.0)
        cols.append(code)
        rows_state.append(srow)
        rows_strength.append(frow)
        if extra_keys is None and extras:
            extra_keys = list(extras.keys())
            extra_rows = {k: [] for k in extra_keys}
        for k in (extra_keys or []):
            v = np.zeros(T, dtype=np.float32)
            v[idx] = np.nan_to_num(np.asarray(extras.get(k, np.zeros(len(df))),
                                              dtype=np.float32),
                                   nan=0.0, posinf=0.0, neginf=0.0)
            extra_rows[k].append(v)
    if not cols:
        return None
    return (day_index, cols, np.stack(rows_state, axis=0),
            np.stack(rows_strength, axis=0),
            {k: np.stack(v, axis=0) for k, v in extra_rows.items()})


def state_portfolio_signals(
    ctx, *, day_index: list[str], cols: list[str],
    state_m: np.ndarray, strength_m: np.ndarray,
    top_n: int, position: float,
    drop_reason: str, hold_reason: str, flag_key: str,
    extra_metas: dict[str, np.ndarray] | None = None,
) -> list[Signal]:
    """由 `C×T` 的 `state_m`（bool）与 `strength_m` 生成目标权重信号。

    `extra_metas` 为 `{meta键: C×T 数值矩阵}`，按代码落进目标持仓信号（保留 6 位）。
    """
    top_n = max(1, int(top_n))
    pos = min(1.0, max(0.0, float(position)))
    st_mask = st_buy_mask(ctx, day_index, cols)
    extras = dict(extra_metas or {})

    signals: list[Signal] = []
    held: set[str] = set()
    for t, day in enumerate(day_index):
        checkpoint()
        day_bull = np.flatnonzero(state_m[:, t])
        # ST 前置过滤：排名/截断之前去掉当日风险警示股，下一名自然补位
        day_bull = filter_buy_rows(ctx, day_bull, st_mask, t, cols, held)
        # ⚠️ 候选为空也不能提前 continue：全部持仓同日退出时，
        # 早退会让 weight=0 一条都发不出去 → 该日不进 rebalance_dates → 卖单丢。
        # 强度降序；同强度保持列序（stable），保证可复现、不依赖 dict 顺序
        order = day_bull[np.argsort(-strength_m[day_bull, t], kind="stable")]
        top = order[:top_n]
        picks = {cols[i] for i in top}

        if picks == held:
            continue

        for code in sorted(held - picks):
            signals.append(Signal(code=code, time=day, weight=0.0,
                                  reason=drop_reason,
                                  meta={"dropped": 1, flag_key: 1}))

        w = (pos / len(picks)) if picks else 0.0
        info = {cols[i]: (float(strength_m[i, t]),
                          {k: round(float(m[i, t]), 6) for k, m in extras.items()})
                for i in top}
        for rank, code in enumerate(sorted(picks), start=1):
            strength, extra = info[code]
            signals.append(Signal(
                code=code, time=day, weight=w, reason=hold_reason,
                meta={"strength": round(strength, 6), "rank": rank,
                      flag_key: 1, **extra}))
        held = picks

    return signals


__all__ = ["build_state_matrices", "state_portfolio_signals"]
