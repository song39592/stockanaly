# -*- coding: utf-8 -*-
"""ST/*ST 状态的 **point-in-time 判定**（涨跌停幅度要用它）。

## 为什么放 core/

「某只票在某天是不是风险警示股」这条**市场规则**被两处用：

  * **股票池层**（`strategies/core/universe.py`）：剔除 ST/*ST；
  * **成交模型层**（`core/limit_price.py`）：主板风险警示股在 **2026-07-06**
    之前日涨跌幅是 **±5%**（之后与主板普通股一样 ±10%）→ 涨跌停价必须按
    **当日**的幅度算。否则「一字跌停卖不出」判不出来 → 卖出按开盘价成交
    → 收益偏乐观（本项目的老缺口）。

两边各写一份区间匹配 = 同一口径两个数、两边都不报错 → 收在 `core/`
（纯函数、无 IO），与 `core/limit_price.py` 同一性质（市场规则）。

## 区间口径

`start_date <= day < end_date`；`end_date` 为空 = 至今仍生效。
返回 `""` / `"st"` / `"star_st"`（区间表里的 `st_type` 原样）。

⚠️ **数据来源在 `strategies/core/data.py::load_st_intervals`**（数据目录
`state/st_intervals.json`，联网拉取 + 落盘 + 季度刷新）—— **core/ 不碰 IO**，
只提供「给定区间表 + 日期 → 状态」的纯函数。
"""

from __future__ import annotations

import numpy as np

#: 区间没有 end_date 时的「至今」上界（ISO 字符串，字典序 = 时间序）。
_FOREVER = "9999-12-31"

#: 属于「风险警示」的状态（ST / *ST）→ 主板旧规 ±5%。
RISK_WARNING_TYPES = ("st", "star_st")


def _norm_date(value) -> str:
    """把日期规范成 `YYYY-MM-DD` 字符串（认 date / datetime / 字符串）。"""
    if value is None:
        return ""
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d")
    s = str(value).strip()
    return s[:10] if len(s) >= 10 else s


def st_day_types(intervals, days) -> list[str]:
    """逐日给出该票的 ST 状态（`""` / `"st"` / `"star_st"`）—— **唯一实现**。

    `intervals` = 该票的区间记录列表（`start_date` / `end_date` / `st_type`）；
    `days` = 交易日（`YYYY-MM-DD` 字符串列表，顺序即返回顺序）。

    区间口径：`start_date <= day < end_date`；`end_date` 为空 = 至今仍生效。
    同一只票若有多个区间，按区间列表顺序取**第一个命中**的（区间表本身不重叠）。

    ⚠️ 用 numpy 做区间比对（不是逐日 Python 循环）：全市场 5000 只 × 700 天
    的逐日判定在回测里是热路径 —— 纯 Python 双循环会慢一个量级。
    """
    days = [str(d)[:10] for d in (days or [])]
    out = [""] * len(days)
    if not intervals or not days:
        return out
    arr = np.asarray(days, dtype="datetime64[D]")
    for iv in intervals:
        start = _norm_date(iv.get("start_date"))
        if not start:
            continue
        end = _norm_date(iv.get("end_date")) or _FOREVER
        st_type = str(iv.get("st_type") or "")
        try:
            lo = np.datetime64(start, "D")
            hi = np.datetime64(end, "D")
        except Exception:      # noqa: BLE001 —— 脏区间直接跳过，不让整轮回测崩
            continue
        mask = (arr >= lo) & (arr < hi)
        if not mask.any():
            continue
        # 只填还没被命中的日子（区间按时间序，先命中先占）
        idx = np.flatnonzero(mask)
        for i in idx:
            if not out[int(i)]:
                out[int(i)] = st_type
    return out


def st_type_at(intervals, day) -> str:
    """某日该票的 ST 状态（标量版，与 `st_day_types` **同一份实现**）。"""
    d = _norm_date(day)
    if not d:
        return ""
    return st_day_types(intervals, [d])[0]


def is_risk_warning(st_type: str) -> bool:
    """该状态是否属于「风险警示」（ST 或 *ST）→ 主板旧规的 ±5%。"""
    return str(st_type or "") in RISK_WARNING_TYPES


__all__ = [
    "RISK_WARNING_TYPES", "st_day_types", "st_type_at", "is_risk_warning",
]
