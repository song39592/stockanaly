# -*- coding: utf-8 -*-
"""买入信号日的筹码诊断 meta —— 策略侧唯一实现。

用途：把 PEAKDEV / WIN / SCR 作为**机器读因子值**挂到 JWZZ 买入信号的
`Signal.meta`，随后由 `signal_meta_index → trades_shares` 自动落到逐笔
`buy_meta`。这些值只用于归因 / IC 分析，**不参与目标权重计算**。

口径：

* 只用信号日 **t** 及以前的行情：`compute_matrix(..., end=day)`；
  注意 price axis 的 bins 会随截止日变化，这是为了避免把未来价格区间带进
  信号日指标，不能与 K 线图当前重算值逐位等同。
* 与指标层共用公式内核：
  - PEAKDEV：`formulas.peak.peak_price_series`
  - WIN：`formulas.winner.winner_series`
  - SCR：`formulas.scr.scr_series`（SCR90，与指标 `SCR` 的第一条线同口径）
* 单票 / 单日失败不抛错：该 meta 字段保持缺失，不污染交易信号本身。
"""
from __future__ import annotations

import math
from collections import defaultdict

import chipformulas as chip_formulas
import numpy as np

from formulas.peak import peak_price_series
from formulas.scr import scr_series
from formulas.winner import winner_series

from .base import Cancelled, checkpoint
from .jwzz_full import BUY_REASON

FORMULA_ID = "tri_decay"
BINS = 80
Q_LO, Q_HI = 5, 95


def _finite(value, digits: int = 3):
    """NaN/inf 不进 meta（base._clean_meta 也会丢，这里先挡一道）。"""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return round(f, digits)


def attach_buy_chip_meta(signals: list, *, adjust: str = "qfq",
                         offline: bool = True) -> dict:
    """给新买入信号补 `signal_date / PEAKDEV / WIN / SCR`。

    `signals` 会被原地修改（只改 `meta`），返回统计 dict 便于测试。
    `end=信号日`：严格不使用该日之后的行情。
    """
    by_code: dict[str, list[str]] = defaultdict(list)
    for s in signals or []:
        code = str(getattr(s, "code", "") or "").strip()
        # 只处理真实 6 位代码：注册冒烟测试会喂 TEST/TEST2 这类假代码，
        # 不能让诊断层把筹码矩阵取数拖进 LOAD 期扫描。
        if (getattr(s, "reason", "") == BUY_REASON
                and len(code) == 6 and code.isdigit()):
            by_code[code].append(str(s.time)[:10])

    added = 0
    failed = 0
    for code, days in by_code.items():
        checkpoint()
        try:
            # 每个信号日都按当日截止重算，避免未来行情进入价格轴。
            # 同一票多个信号日时逐个缓存命中开销可接受（信号日远少于交易日）。
            for day in sorted(set(days)):
                try:
                    res = chip_formulas.compute_matrix(
                        code, formula_id=FORMULA_ID, start=None, end=day,
                        adjust=adjust, bins=BINS, period="day", offline=offline)
                except Exception:                   # noqa: BLE001 - 单日失败只丢 meta
                    failed += 1
                    continue
                if res is None or not len(getattr(res, "dates", [])):
                    failed += 1
                    continue
                lookup = {str(d)[:10]: i for i, d in enumerate(res.dates)}
                idx = lookup.get(day)
                if idx is None:
                    failed += 1
                    continue

                rows = np.asarray(res.pct, dtype=float)
                centers = np.asarray(res.centers, dtype=float)
                close = np.asarray(res.close, dtype=float)
                if idx >= len(close):
                    failed += 1
                    continue

                peak = peak_price_series(rows, centers)
                peakdev = ((peak[idx] - close[idx]) / close[idx] * 100.0
                           if close[idx] > 0 else float("nan"))
                win = winner_series(rows, centers, close)
                scr90 = scr_series(rows, centers, Q_LO, Q_HI)

                values = {
                    "signal_date": day,
                    "PEAKDEV": _finite(peakdev),
                    "WIN": _finite(win[idx]),
                    "SCR": _finite(scr90[idx], digits=4),
                }
                for s in signals:
                    if (getattr(s, "reason", "") == BUY_REASON
                            and str(getattr(s, "code", "")) == code
                            and str(getattr(s, "time", ""))[:10] == day):
                        s.meta.update(values)
                        added += 1
        except Cancelled:
            raise                                    # 用户取消回测必须向上传播
        except Exception:                           # noqa: BLE001 - 单票失败不影响策略
            failed += 1
            continue
    return {"codes": len(by_code), "signals": added, "failed": failed}
