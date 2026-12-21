# -*- coding: utf-8 -*-
"""MACD 底背离纯计算内核（指标 / 策略共用，策略侧消费者为 `macd_divergence`）。

## 口径（来自百度百科「底背离」条目，翻译成可编码条件）

底背离 = **股价逐波下行、一谷比一谷低，而 DIF 不创新低、逐波抬升**。
百科同时强调三点，全部做成可调参数：

1. 低位才可靠：DIF 谷需落在零轴下方（`require_dif_below_zero`，假背离过滤）；
2. 金叉确认：第二个谷之后 DIF 上穿 DEA 才算买点（`cross_lookback` 控制时效）；
3. 底背离准确性低于顶背离、常需反复出现 → 只作入场信号，另用死叉/止损退出，
   不作「必然上涨」的保证。

## 无前视（因果性）

摆动谷用因果 zigzag 识别：点 i 的谷性质只有在其后反弹 ≥ `pivot_pct` 才确认，
`Valley.confirm_i` 记录确认日。判定时**只用 `confirm_i <= i` 的谷**——
未确认的候选谷不参与，末段未确认谷绝不输出（与 `formulas.vcp.find_pivots` 同纪律）。

## 价格口径

`close` / `dif` / `dea` 必须同为 hfq（或同为 raw）——止损位 `stop` 取自谷底 close，
卖出判定 `exit_state_at` 内部用同一口径的 close 比较，避免 hfq 止损配 raw 成交的假异常
（VCP 曾踩过这个坑，见 `docs/vcp-strategy-proposal.md` §5.1.1 第 4 条）。
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class Valley:
    """因果确认的价格谷。"""

    i: int            # 谷的位置（下标）
    confirm_i: int    # 确认日（反弹达阈值那天），判定当日必须 >= 它
    price: float      # 谷底价格


@dataclass(frozen=True)
class Divergence:
    """底背离判定结果。"""

    valid: bool
    reason: str = ""
    stop: float = float("nan")       # 建仓止损位 = 第二个谷底价
    score: float = 0.0               # 背离质量（供横截面排序）
    price1: float = float("nan")
    price2: float = float("nan")
    dif1: float = float("nan")
    dif2: float = float("nan")
    cross_i: int = -1


@dataclass(frozen=True)
class DivExitState:
    """持有期卖出判定结果（纯计算、无前视、收盘判定）。"""

    should_exit: bool
    reason: str = ""
    close: float = float("nan")
    dif: float = float("nan")
    dea: float = float("nan")
    ma: float = float("nan")


def find_valleys(close: np.ndarray, pivot_pct: float = 0.03) -> list[Valley]:
    """**因果** zigzag 谷识别：谷只有在其后反弹 ≥ `pivot_pct` 才确认。

    从左到右维护「当前候选极值 + 方向」：
      - 方向 down（找谷）：新低则更新候选；从候选反弹达阈值 → 确认谷、转 up；
      - 方向 up（找峰）：新高则更新候选；从候选回撤达阈值 → 转 down。
    末段未确认的候选不输出。`confirm_i` = 确认发生那天的下标，
    判定时只用 `confirm_i <= i` 的谷，杜绝未来数据回填。
    """
    arr = np.asarray(close, dtype=np.float64)
    n = len(arr)
    if n < 3 or not np.isfinite(pivot_pct) or pivot_pct <= 0:
        return []
    out: list[Valley] = []
    direction = "down"
    cand_i, cand = 0, float(arr[0])
    if not np.isfinite(cand):
        # 预热段 NaN：向后找第一个有效值作起点
        for i in range(1, n):
            if np.isfinite(arr[i]):
                cand_i, cand, direction = i, float(arr[i]), "down"
                break
        else:
            return []
    for i in range(max(1, cand_i + 1), n):
        c = float(arr[i])
        if not np.isfinite(c):
            continue
        if direction == "down":
            if c <= cand:
                cand, cand_i = c, i
            elif (c - cand) / max(abs(cand), 1e-12) >= pivot_pct:
                out.append(Valley(i=cand_i, confirm_i=i, price=cand))
                direction, cand, cand_i = "up", c, i
        else:
            if c >= cand:
                cand, cand_i = c, i
            elif (cand - c) / max(abs(cand), 1e-12) >= pivot_pct:
                direction, cand, cand_i = "down", c, i
    return out


def _cross_up(dif: np.ndarray, dea: np.ndarray, j: int) -> bool:
    """j 日是否 DIF 上穿 DEA（金叉）；预热段不认。"""
    if j < 1 or not np.isfinite(dif[j]) or not np.isfinite(dea[j]) \
            or not np.isfinite(dif[j - 1]) or not np.isfinite(dea[j - 1]):
        return False
    return dif[j] > dea[j] and dif[j - 1] <= dea[j - 1]


def _eval_at(close: np.ndarray, dif: np.ndarray, dea: np.ndarray, i: int,
             valleys: list[Valley], *, price_drop_min: float,
             dif_rise_min: float, require_dif_below_zero: bool,
             cross_lookback: int) -> Divergence:
    """单日判定（内部函数；公开入口见 divergence_state_at / divergence_signals）。"""
    usable = [v for v in valleys if v.confirm_i <= i]
    if len(usable) < 2:
        return Divergence(False, "few_confirmed_valleys")
    p1, p2 = usable[-2], usable[-1]
    if not (np.isfinite(p1.price) and np.isfinite(p2.price)):
        return Divergence(False, "nan_price")
    # ① 价格逐波下行：后谷更低（可选要求最小跌幅）
    if p2.price >= p1.price * (1.0 - price_drop_min):
        return Divergence(False, "no_lower_low")
    d1, d2 = float(dif[p1.i]), float(dif[p2.i])
    if not (np.isfinite(d1) and np.isfinite(d2)):
        return Divergence(False, "nan_dif")
    # ② DIF 不创新低、逐波抬升
    if d2 - d1 < dif_rise_min:
        return Divergence(False, "dif_not_rising")
    # ③ 假背离过滤：DIF 谷需在零轴下方（低位钝化后的背离才可靠）
    if require_dif_below_zero and d2 > 0.0:
        return Divergence(False, "dif_not_low")
    # ④ 金叉确认：判定日 i 时谷已确认（usable 保证了 confirm_i <= i），
    #    金叉允许发生在「谷位之后、判定日之前」——真实金叉常在谷底次日就出现，
    #    而谷要等反弹 pivot_pct 才确认（confirm_i > p2.i），若从 confirm_i 起算会漏掉。
    #    买入信号在确认日 i 发出、引擎 T+1 执行，金叉是既成历史 → 无前视。
    lo = max(p2.i, i - max(0, int(cross_lookback)))
    cross_i = -1
    for j in range(i, lo - 1, -1):
        if _cross_up(dif, dea, j):
            cross_i = j
            break
    if cross_i < 0:
        return Divergence(False, "no_golden_cross")
    # 质量分：DIF 抬升幅度 + 价格新低幅度（都归一到百分比），越高越像「强背离」
    rise = (d2 - d1) / max(abs(d1), 1e-12)
    drop = (p1.price - p2.price) / max(abs(p1.price), 1e-12)
    score = 50.0 + 25.0 * min(1.0, max(0.0, rise)) + 25.0 * min(1.0, max(0.0, drop * 10.0))
    return Divergence(True, "macd_bullish_divergence", stop=p2.price, score=score,
                      price1=p1.price, price2=p2.price, dif1=d1, dif2=d2, cross_i=cross_i)


def divergence_state_at(close, dif, dea, i: int, *, pivot_pct: float = 0.03,
                        price_drop_min: float = 0.0, dif_rise_min: float = 0.0,
                        require_dif_below_zero: bool = True,
                        cross_lookback: int = 5) -> Divergence:
    """在 i 日判定底背离（单票单日；批量请用 `divergence_signals` 避免重复扫描）。

    `close` / `dif` / `dea` 等长、口径一致（同为 hfq 或同为 raw）。
    """
    c, d, e = (np.asarray(x, dtype=np.float64) for x in (close, dif, dea))
    if i < 0 or i >= len(c):
        return Divergence(False, "no_data")
    valleys = find_valleys(c[:i + 1], pivot_pct)
    return _eval_at(c, d, e, i, valleys, price_drop_min=float(price_drop_min),
                    dif_rise_min=float(dif_rise_min),
                    require_dif_below_zero=bool(require_dif_below_zero),
                    cross_lookback=int(cross_lookback))


def divergence_signals(close, dif, dea, *, pivot_pct: float = 0.03,
                       price_drop_min: float = 0.0, dif_rise_min: float = 0.0,
                       require_dif_below_zero: bool = True,
                       cross_lookback: int = 5) -> dict[int, Divergence]:
    """一次扫描返回全序列所有触发日 `{i: Divergence}`（策略侧批量入口）。

    谷列表只算一次；每个 i 只用 `confirm_i <= i` 的谷，保持因果。
    """
    c, d, e = (np.asarray(x, dtype=np.float64) for x in (close, dif, dea))
    n = min(len(c), len(d), len(e))
    valleys = find_valleys(c[:n], pivot_pct)
    out: dict[int, Divergence] = {}
    for i in range(1, n):
        st = _eval_at(c, d, e, i, valleys, price_drop_min=float(price_drop_min),
                      dif_rise_min=float(dif_rise_min),
                      require_dif_below_zero=bool(require_dif_below_zero),
                      cross_lookback=int(cross_lookback))
        if st.valid:
            out[i] = st
    return out


def exit_state_at(close, dif, dea, i: int, *, stop: float,
                  exit_ma: int = 20, use_ma: bool = True) -> DivExitState:
    """持有期卖出判定：**止损 → 死叉 → 跌破均线**（顺序固定、收盘判定）。

    - 止损：收盘 ≤ 建仓日谷底 `stop`；
    - 死叉：DIF 下穿 DEA（背离策略的主退出信号）；
    - 均线：收盘跌破 `exit_ma` 日均线（可选，`use_ma=False` 关闭）。
    同一口径的 close/dif/dea 传入；不模拟盘中触发价（只按收盘判定）。
    """
    c, d, e = (np.asarray(x, dtype=np.float64) for x in (close, dif, dea))
    if i < 0 or i >= len(c) or not np.isfinite(c[i]):
        return DivExitState(False, "no_data")
    close_i, dif_i, dea_i = float(c[i]), float(d[i]), float(e[i])
    if np.isfinite(stop) and close_i <= stop:
        return DivExitState(True, "stop_loss", close=close_i, dif=dif_i, dea=dea_i)
    if i >= 1 and np.isfinite(d[i - 1]) and np.isfinite(e[i - 1]) \
            and dif_i < dea_i and d[i - 1] >= e[i - 1]:
        return DivExitState(True, "death_cross", close=close_i, dif=dif_i, dea=dea_i)
    if use_ma and i >= exit_ma - 1:
        ma = float(np.mean(c[i - exit_ma + 1:i + 1]))
        if np.isfinite(ma) and close_i < ma:
            return DivExitState(True, "below_ma", close=close_i, dif=dif_i, dea=dea_i, ma=ma)
    return DivExitState(False, "hold", close=close_i, dif=dif_i, dea=dea_i)
