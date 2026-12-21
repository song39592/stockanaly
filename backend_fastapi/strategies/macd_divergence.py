# -*- coding: utf-8 -*-
"""MACD 底背离选股策略（V1，抄底）。

百科口径（`docs/macd-div-proposal.md`）：股价逐波下行、一谷比一谷低，而 DIF 不创新低、
逐波抬升 → 底背离；低位（DIF<0）背离更可靠，第二个谷之后出现 DIF 上穿 DEA（金叉）
才确认买点。判定内核在 `formulas/macd_div.py`，MACD 序列复用 `formulas/macd.macd_series`
（与副图指标同一份，数值天然一致）。

⚠️ 底背离是**必要条件而非充分条件**（百科原话）：只作入场信号，不保证上涨。
买入后持有到止损（跌破谷底）、死叉、或跌破 exit_ma 均线（顺序见
`formulas.macd_div.exit_state_at`），不每日重选。卖出判定与止损位同用 hfq 口径。

⚠️ 纯技术形态，**不含基本面 / 成交量背离共振**（先做最小可用版，见方案文档 §限制）。

【组合权重契约】（样板 `strategies/vcp_breakout.py`、`rps_score.py`）：
  自己维护 held（含建仓日 / 止损位 / 买入 meta）；每个调仓日输出完整目标组合：
  持仓票未触发卖出 → 继续发正权重；触发 → 显式 weight=0；空槽位用当日背离金叉候选
  按 score 补入；空仓日发一条 0 权重登记调仓日。漏发一条 = 静默清仓。
"""
from __future__ import annotations

import numpy as np

from .core.base import strategy, ParamSpec, Signal, checkpoint
from .core import data
from formulas import macd as fmacd
from formulas import macd_div as fdiv

_FIELDS = ["close"]


@strategy(
    id="macd_divergence",
    name="MACD底背离(金叉买入持有到死叉)",
    category="选股",
    description="MACD 底背离抄底：因果确认的两个价格谷一谷比一谷低、而 DIF 不创新低"
                "逐波抬升（DIF 需在零轴下方），第二个谷后 DIF 上穿 DEA 金叉买入；"
                "买入后持有到跌破谷底止损、DIF 死叉、或跌破均线，不每日重选。",
    inputs=_FIELDS,
    outputs="目标权重向量(组合占比) + 背离因子(meta: score/price1/price2/dif1/dif2/stop/exit_reason)",
    requires_pool=False,
    params=[
        ParamSpec("fast", "int", 12, min=2, max=60, label="快线EMA"),
        ParamSpec("slow", "int", 26, min=5, max=120, label="慢线EMA"),
        ParamSpec("signal", "int", 9, min=2, max=60, label="信号EMA"),
        ParamSpec("top_n", "int", 10, min=1, max=200, label="持仓槽位数"),
        ParamSpec("position", "float", 1.0, min=0.1, max=1.0, label="总仓位系数"),
        ParamSpec("min_score", "float", 50.0, min=0.0, max=100.0, label="入选评分门槛"),
        ParamSpec("pivot_pct", "float", 0.03, min=0.01, max=0.20, label="zigzag反转阈值"),
        ParamSpec("price_drop_min", "float", 0.0, min=0.0, max=0.30, label="后谷最小跌幅"),
        ParamSpec("dif_rise_min", "float", 0.0, min=-1.0, max=1.0, label="DIF最小抬升量"),
        ParamSpec("require_dif_below_zero", "choice", "yes", choices=["yes", "no"],
                  label="DIF谷需在零轴下方(假背离过滤)"),
        ParamSpec("cross_lookback", "int", 5, min=0, max=60, label="金叉有效窗口(根)"),
        ParamSpec("exit_ma", "int", 20, min=2, max=250, label="卖出均线(跌破即卖)"),
        ParamSpec("use_ma_exit", "choice", "yes", choices=["yes", "no"],
                  label="启用跌破均线卖出"),
    ],
    version="1",
)
def macd_divergence(ctx, fast: int = 12, slow: int = 26, signal: int = 9,
                    top_n: int = 10, position: float = 1.0, min_score: float = 50.0,
                    pivot_pct: float = 0.03, price_drop_min: float = 0.0,
                    dif_rise_min: float = 0.0, require_dif_below_zero: str = "yes",
                    cross_lookback: int = 5, exit_ma: int = 20,
                    use_ma_exit: str = "yes") -> list:
    codes = [str(c).strip() for c in (ctx.codes or []) if str(c).strip()]
    if not codes:
        return []

    slots = max(1, int(top_n))
    pos = min(1.0, max(0.0, float(position)))
    min_sc = float(min_score)
    fast, slow, sig = int(fast), int(slow), int(signal)
    need = max(fast, slow, sig) + 1
    below_zero = str(require_dif_below_zero).strip().lower() in ("yes", "true", "1")
    use_ma = str(use_ma_exit).strip().lower() in ("yes", "true", "1")

    bars = data.load_bars(codes, ctx.start, ctx.end, fields=_FIELDS, adjust=ctx.adjust)
    if not bars:
        return []

    # 每票算一次 MACD + 背离触发日（批量扫描，谷列表只算一次）
    # sig_by_code: code -> {date_str: Divergence}
    sig_by_code: dict[str, dict[str, object]] = {}
    series_by_code: dict[str, tuple[object, object, object]] = {}
    date_index_by_code: dict[str, list[str]] = {}
    for code, df in bars.items():
        if df is None or df.empty or "close" not in df.columns:
            continue
        close = df["close"].astype(float)
        if len(close) < need:
            continue
        dif_s, dea_s, _ = fmacd.macd_series(close, fast, slow, sig)
        dif_v = dif_s.to_numpy(dtype=np.float64)
        dea_v = dea_s.to_numpy(dtype=np.float64)
        c_v = close.to_numpy(dtype=np.float64)
        series_by_code[code] = (c_v, dif_v, dea_v)
        ds = [str(d)[:10] for d in df.index]
        date_index_by_code[code] = ds
        hits = fdiv.divergence_signals(
            c_v, dif_v, dea_v, pivot_pct=float(pivot_pct),
            price_drop_min=float(price_drop_min), dif_rise_min=float(dif_rise_min),
            require_dif_below_zero=below_zero, cross_lookback=int(cross_lookback),
        )
        if hits:
            sig_by_code[code] = {ds[i]: st for i, st in hits.items() if i < len(ds)}

    dates = sorted({d for ds in date_index_by_code.values() for d in ds})
    if not dates:
        return []
    # date -> 当日有行情的 code 集合（供空仓日锚定）
    by_date: dict[str, set[str]] = {}
    for code, ds in date_index_by_code.items():
        for d in ds:
            by_date.setdefault(d, set()).add(code)
    # (code, date) -> 该票当日下标
    pos_by_code_day: dict[tuple[str, str], int] = {
        (code, d): j for code, ds in date_index_by_code.items() for j, d in enumerate(ds)
    }

    held: dict[str, dict] = {}
    signals: list[Signal] = []
    for k, day in enumerate(dates):
        if k % 40 == 0:
            checkpoint()
        w = pos / slots

        # ---- 1) 持有票：先判卖出（止损 → 死叉 → 均线）----
        still: dict[str, dict] = {}
        for code, info in held.items():
            j = pos_by_code_day.get((code, day))
            if j is None:
                still[code] = info                     # 停牌/无行情 → 继续持有
                continue
            c_v, dif_v, dea_v = series_by_code[code]
            ex = fdiv.exit_state_at(c_v, dif_v, dea_v, j, stop=info["stop"],
                                    exit_ma=int(exit_ma), use_ma=use_ma)
            if ex.should_exit:
                signals.append(Signal(
                    code=code, time=day, weight=0.0,
                    reason=f"MACD背离卖出({ex.reason}: 止损{info['stop']:.2f}/收{ex.close:.2f})",
                    meta={"exit_reason": ex.reason, "stop": round(info["stop"], 6),
                          "close": round(ex.close, 6), "held_bars": k - info["k_index"],
                          "entry_day": info["entry_day"]},
                ))
            else:
                still[code] = info
        held = still

        # ---- 2) 空槽位：当日背离金叉候选按 score 补入 ----
        free = slots - len(held)
        cands: list[tuple[float, str, object]] = []
        if free > 0:
            for code in by_date.get(day, ()):
                if code in held:
                    continue
                st = sig_by_code.get(code, {}).get(day)
                if st is not None and getattr(st, "valid", False) and st.score >= min_sc:
                    cands.append((st.score, code, st))
            cands.sort(key=lambda x: (-x[0], x[1]))
            for _score, code, st in cands[:free]:
                held[code] = {"stop": st.stop, "meta": st, "entry_day": day, "k_index": k}

        # ---- 3) 输出完整目标组合 ----
        if held:
            for code in sorted(held):
                info = held[code]
                st = info["meta"]
                signals.append(Signal(
                    code=code, time=day, weight=w,
                    reason=f"MACD背离持有(建仓{info['entry_day']}/止损{st.stop:.2f})",
                    meta={"score": round(st.score, 4), "price1": round(st.price1, 6),
                          "price2": round(st.price2, 6), "dif1": round(st.dif1, 6),
                          "dif2": round(st.dif2, 6), "stop": round(st.stop, 6),
                          "entry_day": info["entry_day"]},
                ))
        else:
            anchor = next(iter(by_date.get(day, ())), codes[0])
            signals.append(Signal(code=anchor, time=day, weight=0.0,
                                  reason="MACD背离无持仓无候选(空仓)",
                                  meta={"score": 0.0, "candidates": 0}))
    return signals
