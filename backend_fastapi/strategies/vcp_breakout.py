# -*- coding: utf-8 -*-
"""VCP（波动收缩形态）放量突破选股策略（V1，纯技术形态）。

算法（逐日、全市场横截面筛选；判定内核在 `formulas/vcp.py`，与指标共用同一份口径）：
  对每个交易日、每只票，用**因果**已确认摆动点判断：第二阶段多头排列 → 2~4 次回调
  幅度逐次收敛 + 区间宽度收敛 + 不破 MA150 → 末段量能萎缩 + 地量 → 放量突破收缩上沿。
  当日构成突破的票按形态质量分排序，score≥门槛且前 top_n 的等权持有；
  掉出形态的票显式发 weight=0（整组重发，漏发=静默清仓）。

⚠️ 范围（见 `docs/vcp-strategy-proposal.md`）：
  · **不含净利润断层**：项目无财报表，V1 只用行情；形态与基本面共振不在本版。
  · **止损位只进 meta**：`formulas.vcp.VcpState.stop` 是末次收缩低点，供归因分析；
    引擎按权重 diff 派生卖出，不模拟盘中止损单。
  · **日线**：回测固定日线；摆动点由因果 zigzag 确认，无未来数据回填。

【组合权重契约】（样板 `strategies/rps_score.py:17-26`）：
  自己维护 held；每个调仓日输出完整目标组合，掉出的票显式 weight=0，
  零信号日也要发一条 0 权重登记调仓日，否则清仓不被引擎记录。
"""
from __future__ import annotations

from .core.base import strategy, ParamSpec, Signal, checkpoint
from .core import data
from formulas import vcp as fvcp

_FIELDS = ["high", "low", "close", "volume"]


@strategy(
    id="vcp_breakout",
    name="VCP 波动收缩突破",
    category="选股",
    description="Mark Minervini VCP 形态：第二阶段上升趋势中 2~4 次回调幅度与量能逐次"
                "收缩，放量突破最后收缩区间上沿买入，末次收缩低点为止损参考（仅 meta，"
                "不模拟止损单）。全市场横截面按形态质量分取前 top_n 等权，跌出形态移出。"
                "V1 纯技术形态，不含净利润断层（项目无财报表）。",
    inputs=_FIELDS,
    outputs="目标权重向量(组合占比) + 形态因子(meta: contractions/vol_ratio/stop/score)",
    requires_pool=False,
    params=[
        ParamSpec("top_n", "int", 10, min=1, max=200, label="持仓数量上限"),
        ParamSpec("position", "float", 1.0, min=0.1, max=1.0, label="总仓位系数"),
        ParamSpec("min_score", "float", 60.0, min=0.0, max=100.0, label="入选评分门槛"),
        ParamSpec("pivot_pct", "float", 0.03, min=0.01, max=0.20, label="zigzag反转阈值"),
        ParamSpec("min_contractions", "int", 2, min=2, max=6, label="最少回调次数"),
        ParamSpec("max_contractions", "int", 4, min=2, max=6, label="最多回调次数"),
        ParamSpec("contraction_tol", "float", 0.005, min=0.0, max=0.05, label="递减容差"),
        ParamSpec("last_contraction_max", "float", 0.08, min=0.01, max=0.30, label="末次回调上限"),
        ParamSpec("range_shrink_max", "float", 1.05, min=1.0, max=2.0, label="区间宽度收敛系数"),
        ParamSpec("vol_shrink_ratio", "float", 0.70, min=0.1, max=1.5, label="量能萎缩比"),
        ParamSpec("vol_dryup_ratio", "float", 0.80, min=0.1, max=2.0, label="地量阈值(末日量/均量)"),
        ParamSpec("breakout_buffer", "float", 0.005, min=0.0, max=0.05, label="突破缓冲"),
        ParamSpec("breakout_vol_mult", "float", 1.50, min=1.0, max=5.0, label="突破放量倍数"),
        ParamSpec("min_advance_pct", "float", 0.30, min=0.0, max=3.0, label="距一年低点最低涨幅"),
    ],
    version="1",
)
def vcp_breakout(ctx, top_n: int = 10, position: float = 1.0, min_score: float = 60.0,
                 pivot_pct: float = 0.03, min_contractions: int = 2,
                 max_contractions: int = 4, contraction_tol: float = 0.005,
                 last_contraction_max: float = 0.08, range_shrink_max: float = 1.05,
                 vol_shrink_ratio: float = 0.70, vol_dryup_ratio: float = 0.80,
                 breakout_buffer: float = 0.005, breakout_vol_mult: float = 1.50,
                 min_advance_pct: float = 0.30) -> list:
    codes = [str(c).strip() for c in (ctx.codes or []) if str(c).strip()]
    if not codes:
        return []

    top_n = max(1, int(top_n))
    pos = min(1.0, max(0.0, float(position)))
    min_sc = float(min_score)
    if min_contractions > max_contractions:
        min_contractions, max_contractions = max_contractions, min_contractions

    bars = data.load_bars(codes, ctx.start, ctx.end, fields=_FIELDS, adjust=ctx.adjust)
    if not bars:
        return []

    # 调仓日 = 所有票交易日的并集（与 rps_score 同口径）
    dates = sorted({d for df in bars.values() for d in df.index})
    if not dates:
        return []

    kw = dict(pivot_pct=float(pivot_pct),
              min_contractions=int(min_contractions), max_contractions=int(max_contractions),
              contraction_tol=float(contraction_tol),
              last_contraction_max=float(last_contraction_max),
              range_shrink_max=float(range_shrink_max),
              vol_shrink_ratio=float(vol_shrink_ratio), vol_dryup_ratio=float(vol_dryup_ratio),
              breakout_buffer=float(breakout_buffer),
              breakout_vol_mult=float(breakout_vol_mult),
              min_advance_pct=float(min_advance_pct))

    # code -> 该票在哪些日期位置可判定（DataFrame index 是 YYYY-MM-DD 字符串、升序）
    by_date: dict[str, list[tuple[str, object]]] = {}
    for code, df in bars.items():
        if df is None or df.empty:
            continue
        for j, d in enumerate(df.index):
            ds = str(d)[:10]
            by_date.setdefault(ds, []).append((code, (df, j)))

    signals: list[Signal] = []
    held: set[str] = set()
    for k, day in enumerate(dates):
        if k % 40 == 0:
            checkpoint()
        rows = by_date.get(day, [])
        cands: list[tuple[float, str, object]] = []
        for code, (df, j) in rows:
            st = fvcp.vcp_state_at(df, j, **kw)
            if st.valid and st.score >= min_sc:
                cands.append((st.score, code, st))
        cands.sort(key=lambda x: (-x[0], x[1]))
        picks = [c for _, c, _ in cands[:top_n]]
        meta_of = {c: st for _, c, st in cands[:top_n]}

        held = set(picks)
        w = pos / len(held) if held else 0.0
        if held:
            for code in sorted(held):
                st = meta_of[code]
                signals.append(Signal(
                    code=code, time=day, weight=w,
                    reason=f"VCP放量突破(收缩{st.contractions}次/末次{st.last_contraction:.1%}/"
                           f"量比{st.vol_ratio:.2f}/止损{st.stop:.2f})",
                    meta={"score": round(st.score, 4),
                          "contractions": st.contractions,
                          "last_contraction": round(st.last_contraction, 6),
                          "vol_ratio": round(st.vol_ratio, 6),
                          "dryup_ratio": round(st.dryup_ratio, 6),
                          "breakout_mult": round(st.breakout_mult, 6),
                          "breakout_high": round(st.breakout_high, 6),
                          "stop": round(st.stop, 6),
                          "rank": sorted(held).index(code) + 1},
                ))
        else:
            # 空仓日也要发一条 0 权重：登记调仓日，否则上一期持仓继续持有
            # （rps_score.py:23-26 的坑）。选一个当日有数据的 code 承载即可。
            anchor = rows[0][0] if rows else codes[0]
            signals.append(Signal(code=anchor, time=day, weight=0.0,
                                  reason="VCP无候选(空仓)", meta={"score": 0.0, "candidates": 0}))
    return signals
