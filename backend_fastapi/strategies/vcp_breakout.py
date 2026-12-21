# -*- coding: utf-8 -*-
"""VCP（波动收缩形态）放量突破选股策略（V4，判定周期可选 日/周/月）。

⚠️ V3 → V4：`judge_period`（day/week/month，前端 choice 下拉框自动渲染）控制
**形态判定周期**——周/月线由 `data.resample_bars_df`（→ kline_service → core/periods
唯一合样实现）现算，所有周期参数（MA/年低点窗口/量能均期）按 1 根≈5/21 交易日换算。
**回测引擎仍固定日线**（年化 252、T+1、持仓天数语义不变）；合样后信号日 = 每桶最后
交易日（真实交易日），引擎 T+1 执行天然对齐。默认 day 保持 V3 行为（逐位一致）。

算法（逐日、全市场横截面筛选；判定内核在 `formulas/vcp.py`）：
  对每个交易日、每只**未持有**的票，用因果已确认摆动点判断：
  第二阶段多头排列 → 2~4 次回调幅度逐次收敛 + 区间宽度收敛 + 不破 MA150
  → 末段量能萎缩 + 地量 → 放量突破收缩上沿。符合者按形态质量分排序，
  score≥门槛且排名靠前、有空槽位的补入（等权、槽位制）。

  **持有期**（V2 起）：买入后**不再每天重选**，一直持有到触发卖出条件。
  V3 改动 = 卖出条件**判定顺序**：stop → 放量滞涨 → MA20/MA50（V2 是 stop→MA→stall）：
    ① 跌破建仓日的止损位（末次收缩低点，记在 meta.stop）；
    ② 放量滞涨：量 ≥ 均量×倍数 且当日涨幅 ≤ 阈值（含收跌）——先判；
    ③ 趋势走坏：收盘跌破 MA20 或 MA50——后判。
  依据：V2 报告里 stall 是正贡献（+6.3 万/胜率 58%）、MA20 是主要拖累
  （−4.0 万/胜率 17%），stall 排最后会被 MA 抢先卖掉。参数默认值不变。
  卖出条件见 `formulas.vcp.exit_state_at`（纯计算、无前视、收盘判定）。

⚠️ V1 → V2 的原因（实测 2026-12-21 默认参数报告 `20261221-100621`）：
  V1 每日重选 → 突破次日就不再满足"突破日"条件 → 权重归零 → 平均持有 1.8 天、
  824 笔中 815 笔"跌出目标组合"卖出、换手成本 0.32、夏普 −0.83。这是**持有逻辑缺陷**，
  不是参数问题（胜率 37%、单笔 −0.49%）。V2 改为状态机持有，bump version 1→2。
  同时收紧形态参数（min_score 60→70、末次回调上限 0.08→0.06、量能萎缩比 0.7→0.6）
  让信号更少更精。两者一起改，需换池验证后才知道是否有效。

⚠️ 范围（见 `docs/vcp-strategy-proposal.md`）：
  · **不含净利润断层**：项目无财报表，V1/V2/V3 只用行情。
  · **止损位只进 meta、收盘判定**：不模拟盘中触发价止损单（需改成交模型，另行评审）。
  · **日线**：回测固定日线；摆动点由因果 zigzag 确认，无未来数据回填。

【组合权重契约】（样板 `strategies/rps_score.py:17-26`、`jwzz_hold.py`）：
  自己维护 held（含建仓日 / 止损位 / 买入 meta）；每个调仓日输出完整目标组合：
  持仓票未触发卖出 → 继续发正权重；触发 → 显式 weight=0；无持仓也无候选 →
  发一条 0 权重登记调仓日。漏发一条 = 静默清仓。
"""
from __future__ import annotations

from .core.base import strategy, ParamSpec, Signal, checkpoint
from .core import data
from formulas import vcp as fvcp

_FIELDS = ["high", "low", "close", "volume"]


@strategy(
    id="vcp_breakout",
    name="VCP 波动收缩突破(持有到走坏)",
    category="选股",
    description="Mark Minervini VCP 形态：第二阶段上升趋势中 2~4 次回调幅度与量能逐次"
                "收缩，放量突破最后收缩区间上沿买入；买入后持有到跌破止损位、放量滞涨、"
                "或跌破 MA20/MA50 才卖（三者按序判定，stall 优先于均线；不再每日重选）。"
                "V3 纯技术形态，不含净利润断层。",
    inputs=_FIELDS,
    outputs="目标权重向量(组合占比) + 形态因子(meta: contractions/vol_ratio/stop/score/exit_reason)",
    requires_pool=False,
    params=[
        ParamSpec("judge_period", "choice", "day", choices=["day", "week", "month"],
                  label="形态判定周期(回测引擎仍日线)"),
        ParamSpec("top_n", "int", 10, min=1, max=200, label="持仓槽位数"),
        ParamSpec("position", "float", 1.0, min=0.1, max=1.0, label="总仓位系数"),
        ParamSpec("min_score", "float", 70.0, min=0.0, max=100.0, label="入选评分门槛"),
        ParamSpec("pivot_pct", "float", 0.03, min=0.01, max=0.20, label="zigzag反转阈值"),
        ParamSpec("min_contractions", "int", 2, min=2, max=6, label="最少回调次数"),
        ParamSpec("max_contractions", "int", 4, min=2, max=6, label="最多回调次数"),
        ParamSpec("contraction_tol", "float", 0.005, min=0.0, max=0.05, label="递减容差"),
        ParamSpec("last_contraction_max", "float", 0.06, min=0.01, max=0.30, label="末次回调上限"),
        ParamSpec("range_shrink_max", "float", 1.05, min=1.0, max=2.0, label="区间宽度收敛系数"),
        ParamSpec("vol_shrink_ratio", "float", 0.60, min=0.1, max=1.5, label="量能萎缩比"),
        ParamSpec("vol_dryup_ratio", "float", 0.80, min=0.1, max=2.0, label="地量阈值(末段均量/均量)"),
        ParamSpec("breakout_buffer", "float", 0.005, min=0.0, max=0.05, label="突破缓冲"),
        ParamSpec("breakout_vol_mult", "float", 1.50, min=1.0, max=5.0, label="突破放量倍数"),
        ParamSpec("min_advance_pct", "float", 0.30, min=0.0, max=3.0, label="距一年低点最低涨幅"),
        ParamSpec("exit_ma_short", "int", 20, min=2, max=250, label="卖出均线短(跌破即卖)"),
        ParamSpec("exit_ma_long", "int", 50, min=2, max=250, label="卖出均线长(跌破即卖)"),
        ParamSpec("stall_vol_mult", "float", 1.5, min=1.0, max=5.0, label="放量滞涨量能倍数"),
        ParamSpec("stall_max_gain", "float", 0.01, min=-0.05, max=0.10, label="放量滞涨最大涨幅"),
    ],
    version="4",
)
def vcp_breakout(ctx, judge_period: str = "day", top_n: int = 10, position: float = 1.0, min_score: float = 70.0,
                 pivot_pct: float = 0.03, min_contractions: int = 2,
                 max_contractions: int = 4, contraction_tol: float = 0.005,
                 last_contraction_max: float = 0.06, range_shrink_max: float = 1.05,
                 vol_shrink_ratio: float = 0.60, vol_dryup_ratio: float = 0.80,
                 breakout_buffer: float = 0.005, breakout_vol_mult: float = 1.50,
                 min_advance_pct: float = 0.30, exit_ma_short: int = 20,
                 exit_ma_long: int = 50, stall_vol_mult: float = 1.5,
                 stall_max_gain: float = 0.01) -> list:
    codes = [str(c).strip() for c in (ctx.codes or []) if str(c).strip()]
    if not codes:
        return []

    slots = max(1, int(top_n))
    pos = min(1.0, max(0.0, float(position)))
    min_sc = float(min_score)
    if min_contractions > max_contractions:
        min_contractions, max_contractions = max_contractions, min_contractions

    bars = data.load_bars(codes, ctx.start, ctx.end, fields=_FIELDS, adjust=ctx.adjust)
    if not bars:
        return []

    # 周期合样：只用于**形态判定**，回测引擎仍日线（年化 252 / T+1 不变）。
    # 合样走 data.resample_bars_df → kline_service.resample → core/periods 唯一实现；
    # 合样后的 index = 每桶最后交易日（真实交易日），引擎按 T+1 执行语义天然对齐。
    judge_period = str(judge_period or "day").strip().lower()
    if judge_period not in ("day", "week", "month"):
        judge_period = "day"
    if judge_period != "day":
        bars = {code: data.resample_bars_df(df, judge_period) for code, df in bars.items()}
        bars = {code: df for code, df in bars.items() if df is not None and not df.empty}
        if not bars:
            return []

    dates = sorted({d for df in bars.values() for d in df.index})
    if not dates:
        return []

    # ⚠️ 周期换算：vcp_state_at / exit_state_at 的所有周期参数都是**根数**语义。
    # 日线 1 根 = 1 交易日；周线 1 根 ≈ 5 交易日；月线 1 根 ≈ 21 交易日。
    # 不换算会把"1 年低点窗口 250 根"在周线上变成 250 周（≈5 年）→ 涨幅基准错。
    # ⚠️ 不用统一除法：month 档 1 根≈21 交易日，若把 ma_fast=50 机械除 21 得 2 根
    # （退化成两点均线，失去意义）、year_window=250 除 21 得 12 个月（=1 年，碰巧对），
    # 但 exit_ma_short=20 除 21 也退化为 2 → 卖出条件失真。故按周期给**绝对根数**表：
    #   day  = 日线原值（V3 行为，逐位一致）
    #   week ≈ 日线 /5（10/30/40 周、4 周斜率、50 周≈1 年）
    #   month≈ 日线 /10~12（5/12/18 月、3 月斜率、24 月≈2 年；比机械 /21 保守，
    #          避免短均线退化成 2 根；month 档样本少，本就是观察级）
    _PERIOD_BARS = {
        "day":   dict(ma_fast=50, ma_mid=150, ma_slow=200, slope=20, vol_ma=50, year=250),
        "week":  dict(ma_fast=10, ma_mid=30,  ma_slow=40,  slope=4,  vol_ma=10, year=50),
        "month": dict(ma_fast=5,  ma_mid=12,  ma_slow=18,  slope=3,  vol_ma=5,  year=24),
    }
    pb = _PERIOD_BARS[judge_period]
    kw = dict(pivot_pct=float(pivot_pct),
              min_contractions=int(min_contractions), max_contractions=int(max_contractions),
              contraction_tol=float(contraction_tol),
              last_contraction_max=float(last_contraction_max),
              range_shrink_max=float(range_shrink_max),
              vol_shrink_ratio=float(vol_shrink_ratio), vol_dryup_ratio=float(vol_dryup_ratio),
              breakout_buffer=float(breakout_buffer),
              breakout_vol_mult=float(breakout_vol_mult),
              min_advance_pct=float(min_advance_pct),
              ma_fast=pb["ma_fast"], ma_mid=pb["ma_mid"], ma_slow=pb["ma_slow"],
              ma_slope_window=pb["slope"], vol_ma_period=pb["vol_ma"],
              year_window=pb["year"])
    # 用户可调的 exit_ma 也按周期换算；week /5、month /10，并保底 3 根（防退化）
    ma_div = {"day": 1, "week": 5, "month": 10}[judge_period]
    exit_kw = dict(ma_short=max(3, int(round(exit_ma_short / ma_div))),
                   ma_long=max(3, int(round(exit_ma_long / ma_div))),
                   stall_vol_mult=float(stall_vol_mult), stall_max_gain=float(stall_max_gain),
                   vol_ma_period=pb["vol_ma"])

    # code -> [(date, df, j), ...] 按日期升序；供持有期按当日下标取数
    rows_by_code: dict[str, list[tuple[str, object, int]]] = {}
    for code, df in bars.items():
        if df is None or df.empty:
            continue
        rows_by_code[code] = [(str(d)[:10], df, j) for j, d in enumerate(df.index)]
    # date -> {code: (df, j)}
    by_date: dict[str, dict[str, tuple[object, int]]] = {}
    for code, rows in rows_by_code.items():
        for ds, df, j in rows:
            by_date.setdefault(ds, {})[code] = (df, j)
    # code -> 当日位置（用于 exit_state_at）
    pos_by_code_day: dict[tuple[str, str], int] = {
        (code, ds): j for code, rows in rows_by_code.items() for ds, _, j in rows
    }

    # held: code -> {stop, meta, entry_day}
    held: dict[str, dict] = {}
    signals: list[Signal] = []
    for k, day in enumerate(dates):
        if k % 40 == 0:
            checkpoint()
        today = by_date.get(day, {})
        w = pos / slots

        # ---- 1) 持有票：先判卖出 ----
        still: dict[str, dict] = {}
        for code, info in held.items():
            j = pos_by_code_day.get((code, day))
            if j is None:
                # 当日停牌/无行情 → 继续持有（不因缺失数据误卖）
                still[code] = info
                continue
            df = rows_by_code[code][j][1]
            ex = fvcp.exit_state_at(df, j, stop=info["stop"], **exit_kw)
            if ex.should_exit:
                signals.append(Signal(
                    code=code, time=day, weight=0.0,
                    reason=f"VCP卖出({ex.reason}: 止损{info['stop']:.2f}/收{ex.close:.2f}/"
                           f"MA{exit_kw['ma_short']}={ex.ma20:.2f}/"
                           f"MA{exit_kw['ma_long']}={ex.ma50:.2f})",
                    meta={"exit_reason": ex.reason, "stop": round(info["stop"], 6),
                          "close": round(ex.close, 6), "held_bars": k - info["k_index"],
                          "judge_period": judge_period, "entry_day": info["entry_day"]},
                ))
            else:
                still[code] = info
        held = still

        # ---- 2) 空槽位：用当日 VCP 突破候选补入 ----
        free = slots - len(held)
        cands: list[tuple[float, str, object]] = []
        if free > 0:
            for code, (df, j) in today.items():
                if code in held:
                    continue
                st = fvcp.vcp_state_at(df, j, **kw)
                if st.valid and st.score >= min_sc:
                    cands.append((st.score, code, st))
            cands.sort(key=lambda x: (-x[0], x[1]))
            for score, code, st in cands[:free]:
                held[code] = {"stop": st.stop, "meta": st, "entry_day": day, "k_index": k}

        # ---- 3) 输出完整目标组合 ----
        if held:
            for code in sorted(held):
                info = held[code]
                st = info["meta"]
                signals.append(Signal(
                    code=code, time=day, weight=w,
                    reason=f"VCP持有(建仓{info['entry_day']}/止损{st.stop:.2f}/"
                           f"收缩{st.contractions}次)",
                    meta={"score": round(st.score, 4), "contractions": st.contractions,
                          "last_contraction": round(st.last_contraction, 6),
                          "vol_ratio": round(st.vol_ratio, 6),
                          "breakout_mult": round(st.breakout_mult, 6),
                          "stop": round(st.stop, 6), "entry_day": info["entry_day"],
                          "judge_period": judge_period},
                ))
        else:
            # 空仓日也要发一条 0 权重登记调仓日
            anchor = next(iter(today), codes[0])
            signals.append(Signal(code=anchor, time=day, weight=0.0,
                                  reason="VCP无持仓无候选(空仓)",
                                  meta={"score": 0.0, "candidates": 0}))
    return signals
