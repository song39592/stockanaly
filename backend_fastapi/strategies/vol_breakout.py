# -*- coding: utf-8 -*-
"""P1-1 量价突破族（long_breakout / dryup_breakout / dry_low / vol_rise 四选一）。

语义与组合构建沿用 `ma_cross.py` / `mean_revert.py`：状态矩阵 + 完整目标组合 +
整组重发 + ST 前置过滤；候选为空仍走「掉出显式发 0」（全部持仓同日退出时卖单不能丢）。
纯计算统一走 `formulas/vol_breakout.py`（固定窗口横盘/地量/放量判定），
本文件不写量价口径副本。
"""
from __future__ import annotations

import numpy as np

from .core.base import strategy, ParamSpec, Signal
from .core import data
from .core.st_filter import filter_buy_rows, st_buy_mask
from formulas.vol_breakout import vol_breakout_states


_SIGNALS = ["long_breakout", "dryup_breakout", "dry_low", "vol_rise"]


@strategy(
    id="vol_breakout",
    version="1",
    name="量价突破族",
    category="选股",
    description="四种量价突破信号四选一：放量长阳 / 缩量横盘突破 / 地量地价反弹 /"
                "量价齐升（放量滞涨卖）；入场后持有到止损、最长持有到期或自带退出。",
    inputs=["close", "high", "low", "volume"],
    outputs="目标权重向量(组合占比) + 因子值(meta)",
    params=[
        ParamSpec("signal", "choice", "long_breakout", choices=_SIGNALS, label="突破信号"),
        ParamSpec("top_n", "int", 10, min=1, max=200, label="持仓数量上限"),
        ParamSpec("position", "float", 1.0, min=0.1, max=1.0, label="总仓位系数"),
        ParamSpec("min_gain", "float", 0.03, min=0.0, max=0.30, label="长阳最小涨幅"),
        ParamSpec("vol_mult", "float", 2.0, min=1.0, max=5.0, label="长阳放量倍数(MA5)"),
        ParamSpec("breakout_lookback", "int", 20, min=5, max=120, label="长阳前高窗口"),
        ParamSpec("box_window", "int", 20, min=5, max=120, label="横盘箱体窗口"),
        ParamSpec("box_width_max", "float", 0.10, min=0.01, max=0.50, label="箱体最大宽度"),
        ParamSpec("dryup_ratio", "float", 0.70, min=0.1, max=1.5, label="缩量比(末段/前段)"),
        ParamSpec("breakout_vol_mult", "float", 1.5, min=1.0, max=5.0, label="箱体突破放量倍数"),
        ParamSpec("buffer", "float", 0.005, min=0.0, max=0.05, label="突破缓冲"),
        ParamSpec("dry_window", "int", 60, min=10, max=250, label="地量窗口"),
        ParamSpec("dryup_abs", "float", 1.2, min=0.5, max=3.0, label="地量阈值(最低量倍数)"),
        ParamSpec("price_buffer", "float", 1.05, min=1.0, max=1.5, label="低价阈值(最低价倍数)"),
        ParamSpec("rebound_vol_mult", "float", 1.5, min=1.0, max=5.0, label="地量反弹放量倍数"),
        ParamSpec("rise_vol_mult", "float", 1.2, min=1.0, max=5.0, label="量价齐升放量倍数"),
        ParamSpec("rise_days", "int", 2, min=1, max=10, label="量价齐升连续日数"),
        ParamSpec("stall_vol_mult", "float", 1.5, min=1.0, max=5.0, label="放量滞涨量能倍数"),
        ParamSpec("stall_max_gain", "float", 0.01, min=-0.05, max=0.10, label="放量滞涨最大涨幅"),
        ParamSpec("stop_pct", "float", 0.08, min=0.01, max=0.50, label="止损幅度"),
        ParamSpec("max_hold", "int", 20, min=2, max=250, label="最长持有日"),
    ],
)
def vol_breakout(ctx, signal: str = "long_breakout", top_n: int = 10,
                 position: float = 1.0, min_gain: float = 0.03, vol_mult: float = 2.0,
                 breakout_lookback: int = 20, box_window: int = 20,
                 box_width_max: float = 0.10, dryup_ratio: float = 0.70,
                 breakout_vol_mult: float = 1.5, buffer: float = 0.005,
                 dry_window: int = 60, dryup_abs: float = 1.2,
                 price_buffer: float = 1.05, rebound_vol_mult: float = 1.5,
                 rise_vol_mult: float = 1.2, rise_days: int = 2,
                 stall_vol_mult: float = 1.5, stall_max_gain: float = 0.01,
                 stop_pct: float = 0.08, max_hold: int = 20) -> list:
    codes = [str(c).strip() for c in (ctx.codes or []) if str(c).strip()]
    if not codes:
        return []
    sig = str(signal).strip().lower()
    if sig not in _SIGNALS:
        raise ValueError(f"未知量价突破信号: {signal}")
    top_n = max(1, int(top_n))
    pos = min(1.0, max(0.0, float(position)))
    need = max(int(breakout_lookback), int(box_window), int(dry_window)) + 1

    bars = data.load_bars(ctx.codes, ctx.start, ctx.end,
                          fields=["close", "high", "low", "volume"], adjust=ctx.adjust)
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
    rows_stop: list[np.ndarray] = []

    for code, df in bars.items():
        if df is None or df.empty or "close" not in df.columns:
            continue
        missing = [c for c in ("high", "low", "volume") if c not in df.columns]
        if missing:
            data.record_skip(code, f"vol_breakout {sig} 缺 {'/'.join(missing)} 列")
            continue
        close = df["close"].astype(float)
        if len(close) < need:
            continue
        r = vol_breakout_states(
            close, df["high"], df["low"], df["volume"], signal=sig,
            min_gain=float(min_gain), vol_mult=float(vol_mult),
            breakout_lookback=int(breakout_lookback), box_window=int(box_window),
            box_width_max=float(box_width_max), dryup_ratio=float(dryup_ratio),
            breakout_vol_mult=float(breakout_vol_mult), buffer=float(buffer),
            dry_window=int(dry_window), dryup_abs=float(dryup_abs),
            price_buffer=float(price_buffer), rebound_vol_mult=float(rebound_vol_mult),
            rise_vol_mult=float(rise_vol_mult), rise_days=int(rise_days),
            stall_vol_mult=float(stall_vol_mult), stall_max_gain=float(stall_max_gain),
            stop_pct=float(stop_pct), max_hold=int(max_hold))
        if not r.valid.any():
            continue
        idx = np.fromiter((day_pos[str(d)[:10]] for d in close.index),
                          dtype=np.int64, count=len(close))
        srow = np.zeros(T, dtype=bool)
        srow[idx] = r.state
        frow = np.zeros(T, dtype=np.float32)
        frow[idx] = r.strength
        stop = np.zeros(T, dtype=np.float32)
        stop[idx] = r.stop
        cols.append(code)
        rows_state.append(srow)
        rows_strength.append(frow)
        rows_stop.append(stop)

    if not cols:
        return []

    state_m = np.stack(rows_state, axis=0)
    strength_m = np.stack(rows_strength, axis=0)
    stop_m = np.stack(rows_stop, axis=0)

    signals: list[Signal] = []
    held: set[str] = set()
    st_mask = st_buy_mask(ctx, day_index, cols)

    for t, day in enumerate(day_index):
        day_bull = np.flatnonzero(state_m[:, t])
        day_bull = filter_buy_rows(ctx, day_bull, st_mask, t, cols, held)
        # 候选为空也不早退：全部持仓同日退出时 weight=0 必须发出去
        order = day_bull[np.argsort(-strength_m[day_bull, t], kind="stable")]
        picks = {cols[i] for i in order[:top_n]}
        if picks == held:
            continue

        for code in sorted(held - picks):
            signals.append(Signal(code=code, time=day, weight=0.0,
                                  reason="量价信号退出/跌出前N",
                                  meta={"dropped": 1, "vol_breakout": 1}))
        w = (pos / len(picks)) if picks else 0.0
        info = {cols[i]: (float(strength_m[i, t]), float(stop_m[i, t]))
                for i in order[:len(picks)]}
        for rank, code in enumerate(sorted(picks), start=1):
            strength, stop = info[code]
            signals.append(Signal(
                code=code, time=day, weight=w, reason=f"{sig} 量价突破",
                meta={"signal": sig, "strength": round(strength, 6),
                      "stop": round(stop, 4) if stop > 0 else 0.0,
                      "rank": rank, "vol_breakout": 1},
            ))
        held = picks

    return signals


__all__ = ["vol_breakout"]
