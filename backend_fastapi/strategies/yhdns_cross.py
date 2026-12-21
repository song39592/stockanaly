# -*- coding: utf-8 -*-
"""策略：YHDNS 有效动能慢 **上穿买入 / 下穿卖出**。

## 规则（本文件权威）

指标 `YHDNS` 的计算层在 `formulas/yhdns.py`，与副图指标 `indicators/yhdns.py`
**同一份代码**：

    HSL:=VOL/CAPITAL*100;
    HSL_MA:=MA(HSL,5);
    WINS:=REF(WINNER(CLOSE)*100,1);
    YHDNS:=EMA(WINS*(1+HSL_MA/MA系数),5);

策略在其上做**带迟滞的双阈值状态机**：

* **上穿买入**：`YHDNS` 从 `≤上穿阈值` 升到 `>上穿阈值` → 进入强势状态；
  **首个有效值**就算上穿（与 `jwzz_cross` 同口径），否则强势新股要白等一轮。
* **下穿卖出**：强势状态下，`YHDNS` 从 `≥下穿阈值` 跌到 `<下穿阈值` → 退出。
  下穿阈值默认低于上穿阈值（迟滞），避免在阈值附近来回打脸。
  若用户把两者配反/配成相等，运行时按下穿阈值 = 上穿阈值 − 1e-6 收敛，
  并在 `meta` 里落实际使用的阈值（不静默改报告口径）。
* 两个阈值都是**绝对值**（YHDNS 量纲 ≈ 获利盘百分数 0~100，换手放大后可能略高），
  不是收益率；别拿 95‰ / 80 这类 JWZZ / KL 阈值直接套。
* 停牌 / 无值日：状态沿用上一次有效值，但**不产生新的穿越事件**
  （与 `kl_pool_jwzz` / `jwzz_cross` 一致）。

## 组合权重契约

每日在强势票里按 `YHDNS` 降序取前 `top_n` 只，等权 `position / len(picks)`：
`top_n=0` 表示**不限持仓数**（只要仍在上穿后的强势状态就全持有）；
掉出强势状态或（有限制时）跌出前 N 的票显式发 `weight=0`；成分不变时不发信号
（引擎前向填充持仓）。Σweight ≤ 1 由 `position ≤ 1` 保证。

## 取数与复用

* 纯计算：`formulas.yhdns.yhdns_series` —— 与副图指标同源，
  策略文件不自己写 `REF / MA / EMA / MA系数`。
* 取数：`data.load_yhdns_panel()` —— 策略包唯一数据入口内做筹码矩阵、
  换手率、qfq 对齐；逐票失败由 `data.record_skip` 登记，不静默跳过。
* 复权：筹码矩阵与 close 都按 **qfq**（与指标一致）；HSL 用原始成交量 ÷ 流通股本。

## 性能

筹码矩阵约 0.25 s/只，**只能用股票池跑，不要挂全市场**。
"""
from __future__ import annotations

from .core import data
from .core.base import ParamSpec, Signal, checkpoint, strategy
from .core.st_filter import filter_buy_codes, st_buy_mask


@strategy(
    id="yhdns_cross",
    version="2",
    name="YHDNS上下穿",
    category="筹码",
    description="YHDNS 有效动能慢上穿阈值买入、下穿阈值（迟滞）卖出；"
                "强势票按 YHDNS 降序取前 N 只等权持有（top_n=0 表示不限）。",
    inputs=["close", "volume"],
    outputs="目标权重向量(组合占比) + YHDNS 因子值(meta)",
    requires_pool=False,
    params=[
        ParamSpec("upper_threshold", "float", 60.0, min=0.0, max=200.0, step=1.0,
                  label="上穿阈值(YHDNS上穿买入)"),
        ParamSpec("lower_threshold", "float", 40.0, min=0.0, max=200.0, step=1.0,
                  label="下穿阈值(YHDNS下穿卖出)"),
        ParamSpec("ma_coef", "float", 200.0, min=1.0, max=1000.0,
                  label="MA系数(HSL均线调节分母)"),
        ParamSpec("hsl_ma_period", "int", 5, min=2, max=250,
                  label="HSL均线周期"),
        ParamSpec("ema_period", "int", 5, min=2, max=250,
                  label="YHDNS的EMA周期"),
        ParamSpec("formula", "choice", "tri_decay", label="筹码公式"),
        ParamSpec("bins", "int", 80, min=20, max=200, label="价格分箱数"),
        ParamSpec("top_n", "int", 10, min=0, max=200, label="持仓数量上限(0=不限)"),
        ParamSpec("position", "float", 1.0, min=0.1, max=1.0, label="总仓位系数"),
    ],
)
def yhdns_cross(ctx, upper_threshold: float = 60.0, lower_threshold: float = 40.0,
                ma_coef: float = 200.0, hsl_ma_period: int = 5, ema_period: int = 5,
                formula: str = "tri_decay", bins: int = 80, top_n: int = 10,
                position: float = 1.0) -> list:
    codes = [str(c).strip() for c in (ctx.codes or []) if str(c).strip()]
    if not codes:
        return []

    upper = float(upper_threshold)
    lower = float(lower_threshold)
    if lower >= upper:
        lower = upper - 1e-6
    coef = max(1.0, float(ma_coef))
    n_ma = max(2, int(hsl_ma_period))
    n_ema = max(2, int(ema_period))
    top_n = max(0, int(top_n))       # 0 = 不限持仓数
    pos = min(1.0, max(0.1, float(position)))

    start = str(ctx.start)[:10] if ctx.start else None
    end = str(ctx.end)[:10] if ctx.end else None
    panel, err = data.load_yhdns_panel(
        codes, start, end, formula_id=formula, bins=bins,
        hsl_ma_period=n_ma, ema_period=n_ema, ma_coef=coef)
    if err or not panel:
        return []

    # 统一交易日轴：与 jwzz_cross 同口径（各标的交易日并集）。
    days = sorted({str(d)[:10] for s in panel.values() for d in s.index})
    if start:
        days = [d for d in days if d >= start]
    if end:
        days = [d for d in days if d <= end]
    if not days:
        return []

    active: set[str] = set()      # 强势状态（上穿后、未下穿）
    held: set[str] = set()        # 实际目标组合（强势 + 前 N）
    last: dict[str, float] = {}   # 上一**有效**值（停牌日不更新）
    signals: list[Signal] = []
    st_codes = sorted(panel.keys())
    st_mask = st_buy_mask(ctx, days, st_codes)
    st_index = {str(c): i for i, c in enumerate(st_codes)}

    for i, day in enumerate(days):
        checkpoint()
        value_of: dict[str, float] = {}
        for code, s in panel.items():
            if day not in s.index:
                continue
            v = s.at[day]
            try:
                v = float(v)
            except (TypeError, ValueError):
                continue
            if v != v:                # NaN / 无值：沿状态、不更新 last、不触发穿越
                continue
            value_of[code] = v
            prev = last.get(code)
            if code not in active:
                # 首个有效值 > 上穿阈值也算上穿（避免强势票白等一轮）
                if v > upper and (prev is None or prev <= upper):
                    active.add(code)
            else:
                if v < lower and (prev is None or prev >= lower):
                    active.discard(code)
            last[code] = v

        if not value_of:
            continue
        candidates = filter_buy_codes(ctx, (c for c in active if c in value_of),
                                      st_mask, i, st_index, held)
        order = sorted(candidates, key=lambda c: (-value_of[c], c))
        selected = order if top_n == 0 else order[:top_n]
        picks = set(selected)
        if picks == held:
            continue

        for code in sorted(held - picks):
            signals.append(Signal(
                code=code, time=day, weight=0.0,
                reason="YHDNS下穿阈值/跌出目标组合",
                meta={"dropped": 1, "upper": upper, "lower": lower},
            ))
        if picks:
            w = pos / len(picks)
            rank = {c: i + 1 for i, c in enumerate(selected)}
            for code in sorted(picks):
                signals.append(Signal(
                    code=code, time=day, weight=w,
                    reason="YHDNS上穿阈值",
                    meta={"value": round(value_of[code], 4),
                          "rank": rank[code], "upper": upper, "lower": lower,
                          "ma_coef": coef},
                ))
        held = picks

    return signals
