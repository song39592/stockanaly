# -*- coding: utf-8 -*-
"""有效动能慢（YHDNS，下方副图）：获利盘比例经换手率调节后的 5 日 EMA。

通达信原式：

    HSL:=VOL/CAPITAL*100;
    HSL_MA:=MA(HSL,5);
    WINS:=REF(WINNER(CLOSE)*100,1), NODRAW;
    有效动能慢:=WINS*(1+HSL_MA/200);
    YHDNS:EMA(有效动能慢,5), COLORYELLOW, LINETHICK1;

口径换算（别踩 100 倍坑）：

* `WINNER(CLOSE)` 在通达信里返回 **0~1 小数**，乘 100 后为百分数；
  本项目筹码矩阵每行合计 100，`formulas.winner.winner_series` 直接返回
  **百分数 0~100**，正好对应原式里的 `WINNER(CLOSE)*100`，不用再乘 100。
* `HSL` 用 `data.get_turnover` 的既有口径（成交量(手)×100 ÷ 流通股本(股)，
  截断 [0,1] 后 ×100 转为百分数），与指标 `VOL` 同源，不在本文件重算 VOL/CAPITAL。
* 计算层已下沉到 `formulas/yhdns.py`（与策略 `yhdns_cross` **同一份代码**）：
  `REF(...,1)` / `MA` / `EMA` / `MA系数` 都在那里；本文件只做取数与展示包装。
  这样副图看到的线与策略选股用的数是同一条，不会各写一遍而悄悄漂移。
* 换手率取不到（缺流通股本）时整条输出 NaN，不静默补 0 ——
  否则「没有换手调节」会被误读成「换手率为 0」。

⚠️ 本指标不含未来信息：`WINS` 用**前一日**按当日收盘切出的获利盘比例，
`HSL_MA` 用截至当日的历史换手率，分界口径与 `WIN` / `KL` 共用同一份内核。
"""
from __future__ import annotations

import pandas as pd

from .base import ParamSpec, indicator, series_line
from .data import code_of, chip_rows_of, get_turnover, period_of
from formulas.winner import winner_series
from formulas.yhdns import yhdns_series


@indicator(
    id="YHDNS",
    name="有效动能慢",
    category="chip",
    panel="lower",                   # 百分数量纲（0~100 附近），独立纵轴
    params=[
        ParamSpec("formula", "choice", "tri_decay", label="筹码公式"),
        ParamSpec("hsl_ma_period", "int", 5, min=2, max=60, label="HSL均线周期"),
        ParamSpec("ema_period", "int", 5, min=2, max=60, label="EMA周期"),
        ParamSpec("hsl_divisor", "float", 200.0, min=1.0, max=1000.0,
                  label="换手率调节分母"),
    ],
    styles={"YHDNS": {"color": "#FFD700", "width": 1.0}},  # COLORYELLOW / LINETHICK1
)
def yhdns(df: pd.DataFrame, *, ctx=None, formula: str = "tri_decay",
          hsl_ma_period: int = 5, ema_period: int = 5,
          hsl_divisor: float = 200.0) -> dict:
    code = code_of(ctx)              # 显式依赖 code（扫描自检会按「需外部数据」跳过）
    period = period_of(ctx)

    # HSL（%）：与指标 VOL 同源；compute() 用 qfq 取 K 线，这里同口径。
    try:
        hsl = get_turnover(
            code,
            start=str(df.index[0])[:10],
            end=str(df.index[-1])[:10],
            adjust="qfq",
            period=period,
        ).reindex(df.index) * 100.0
    except RuntimeError:             # 缺流通股本：整条留空，不静默补 0
        hsl = pd.Series(float("nan"), index=df.index)

    # WINS：前一日获利盘比例（百分数）。分界用当日 close，与 WIN / KL 同一内核。
    rows, frames = chip_rows_of(df, formula_id=formula, code=code)
    close = df["close"].astype(float).to_numpy()
    winner_pct = pd.Series(winner_series(rows, frames.centers, close), index=df.index)

    # REF / MA / EMA / MA系数 的唯一实现：formulas/yhdns.py（策略侧复用同一份）。
    yhdns_line = yhdns_series(
        winner_pct, hsl,
        hsl_ma_period=hsl_ma_period, ema_period=ema_period, ma_coef=hsl_divisor,
    )
    return {"series": [series_line("YHDNS", yhdns_line)]}
