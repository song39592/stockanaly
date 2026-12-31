# -*- coding: utf-8 -*-
"""财报数据的 **point-in-time 对齐**（唯一口径，纯计算、无 IO）。

## 为什么单独放 core/

「某只票在交易日 t 能看到哪一期财报」是一条**防前视口径**，future 的财报策略
（净利润断层 / 业绩超预期 / 基本面多因子）都要用它。若各策略各写一份
`report_period <= t` 的过滤，就会在公告前偷看 1~3 个月的未来数据，且
**回测照常跑出好看的收益、不报任何错**——与 `core/st_intervals.py` 同一性质：
收在 `core/` 做纯函数单一来源，IO 与联网分别归 `core/financial_store.py`
与 `features/system/financial.py`。

## 口径

- 数据行来自东财利润表 `stock_profit_sheet_by_report_em`，关键日期：
  `report_period`（报告期末 `REPORT_DATE`）与 `announce_date`（首次公告日 `NOTICE_DATE`）。
  ⚠️ 报告期 ≠ 公告日：实测三季报约滞后 25~29 天、中报 57~59 天、年报 86~87 天；
  绝不能用报告期末当可用日。
- **可用条件：`announce_date < day`**（严格早于信号日）。公告日期只有日粒度，
  盘后公告保守按次日可用，因此要求严格小于，宁可晚一天、不可早一天。
- `0 <= announce_date - report_period <= MAX_ANNOUNCE_LAG_DAYS`：负滞后是脏数据，
  早期年份个别 `NOTICE_DATE` 滞后 900+ 天（补录 / 更正），一并过滤。
- 同一 `report_period` 若有多行，取 `announce_date` 最晚的一行。
- 缺 `parent_netprofit` 的行不可用作 PIT 快照（宁可返回 None，不静默填 0）。

## 已知边界（诚实声明）

东财该接口只给每期**当前最新值**，不给「首次公告时的原始数值」：
若公司事后重述财报，重述后的数值会被贴上原 `NOTICE_DATE` 使用
→ 存在**重述前视**偏差，本口径只能消除「公告前可见」这一类前视。
严格消除重述前视需要逐期公告原文快照，当前数据源不具备。
"""
from __future__ import annotations

import bisect
import datetime as dt

#: 落盘并参与 PIT 对齐的利润表数值字段（与 core/financial_store.py 表列一致）
FIELDS = (
    "total_operate_income",
    "operate_income",
    "parent_netprofit",
    "deduct_parent_netprofit",
    "basic_eps",
)

#: 允许的「公告日 − 报告期末」最大天数；过滤早期年份异常滞后行
MAX_ANNOUNCE_LAG_DAYS = 180

#: PIT 快照必须有的核心字段（缺失则该日无可用财报）
_REQUIRED_FIELD = "parent_netprofit"


def _norm_day(value) -> str:
    """日期规范成 `YYYY-MM-DD`（认 date / datetime / ISO 字符串）。"""
    if value is None:
        return ""
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d")
    s = str(value).strip()
    return s[:10] if len(s) >= 10 else s


def _to_float(value):
    """数值规范成 float 或 None（拒绝 NaN / inf / 非数字）。"""
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num or num in (float("inf"), float("-inf")):
        return None
    return num


def _lag_days(announce: str, period: str) -> int | None:
    try:
        return (dt.date.fromisoformat(announce) - dt.date.fromisoformat(period)).days
    except ValueError:
        return None


def usable_reports(rows, *, max_lag_days: int = MAX_ANNOUNCE_LAG_DAYS) -> list[dict]:
    """清洗 + 同期去重 + 按 announce_date 升序，返回可参与 PIT 对齐的报告行。"""
    best: dict[tuple[str, str], dict] = {}
    for row in rows or []:
        period = _norm_day(row.get("report_period"))
        announce = _norm_day(row.get("announce_date"))
        if not period or not announce:
            continue
        lag = _lag_days(announce, period)
        if lag is None or lag < 0 or lag > max_lag_days:
            continue
        clean = {
            "report_period": period,
            "announce_date": announce,
            "report_type": str(row.get("report_type") or ""),
        }
        for field in FIELDS:
            clean[field] = _to_float(row.get(field))
        key = (str(row.get("code") or ""), period)
        prev = best.get(key)
        if prev is None or announce >= prev["announce_date"]:
            best[key] = clean
    return sorted(best.values(), key=lambda r: (r["announce_date"], r["report_period"]))


def pit_at(rows, day, *, max_lag_days: int = MAX_ANNOUNCE_LAG_DAYS) -> dict | None:
    """交易日 `day` 可见的最新一期财报快照；无可用报告返回 None。"""
    d = _norm_day(day)
    if not d:
        return None
    usable = [r for r in usable_reports(rows, max_lag_days=max_lag_days)
              if r["announce_date"] < d and r.get(_REQUIRED_FIELD) is not None]
    return dict(usable[-1]) if usable else None


def pit_series(rows, days, *, max_lag_days: int = MAX_ANNOUNCE_LAG_DAYS) -> list[dict | None]:
    """按交易日序列逐日给出可见财报快照（`days` 可乱序，返回值一一对应）。"""
    days = [_norm_day(d) for d in (days or [])]
    clean = usable_reports(rows, max_lag_days=max_lag_days)
    ann = [r["announce_date"] for r in clean]
    out: list[dict | None] = [None] * len(days)
    for pos in sorted(range(len(days)), key=lambda i: days[i]):
        d = days[pos]
        if not d:
            continue
        k = bisect.bisect_left(ann, d) - 1        # 严格小于 d 的最后一行
        while k >= 0 and clean[k].get(_REQUIRED_FIELD) is None:
            k -= 1                                # 核心字段缺失 → 回退到上一可用期
        if k >= 0:
            out[pos] = dict(clean[k])
    return out


def pit_field_series(rows, days, field: str, *,
                     max_lag_days: int = MAX_ANNOUNCE_LAG_DAYS) -> list[float | None]:
    """`pit_series` 的字段切片：给因子计算直接取一列数值。"""
    if field not in FIELDS:
        raise ValueError(f"未知财报字段：{field}")
    return [None if snap is None else snap.get(field)
            for snap in pit_series(rows, days, max_lag_days=max_lag_days)]


__all__ = ["FIELDS", "MAX_ANNOUNCE_LAG_DAYS", "usable_reports",
           "pit_at", "pit_series", "pit_field_series"]
