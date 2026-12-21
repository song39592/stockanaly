# -*- coding: utf-8 -*-
"""ST/*ST 买入候选的**前置过滤** helper（策略层唯一实现）。

语义：

* ST 剔除属于**选股口径**：在策略生成信号、排名/截断之前就把当日风险警示股
  从买入候选里去掉；因此它们不会进入成交表，也不会影响 top_n 名额。
* 只拦买入候选，不拦卖出：已持有票戴帽后仍按策略卖信号退出，且涨跌停幅度
  继续走 `core/st_intervals` 的 point-in-time 口径。
* 判定日 = **执行日**（信号日 t 的下一交易日 t+1），与旧成交层动态拦截同口径；
  最后一根没有下一交易日时退回当日，避免信号在无执行日处丢掉。
* 只有 `st_build_mode == "block"` 且范围勾选 st/star_st 时启用；`half` 是
  戴帽票半仓实验档，不应前置剔除。
"""
from __future__ import annotations

import numpy as np

from core.st_intervals import is_risk_warning, st_day_types


def st_buy_mask(ctx, days: list[str], codes: list[str]) -> np.ndarray:
    """返回 `T × C` 的布尔矩阵：True = 该信号日候选在执行日可买。

    `days` 是策略信号日轴（JWZZ/面板的日期），`codes` 与矩阵列一一对应。
    """
    T, C = len(days), len(codes)
    mask = np.ones((T, C), dtype=bool)
    if T == 0 or C == 0:
        return mask
    if not getattr(ctx, "st_exclude", False):
        return mask
    if str(getattr(ctx, "st_build_mode", "block") or "block") != "block":
        return mask

    intervals = getattr(ctx, "st_intervals", None) or {}
    # 信号日 → 执行日：next(t)，最后一根退回当日。
    exec_days = [str(days[i + 1])[:10] if i + 1 < T else str(days[i])[:10]
                 for i in range(T)]
    stats = getattr(ctx, "st_prefilter", None)
    if stats is not None:
        stats["enabled"] = True
        stats.setdefault("candidates_filtered", 0)
        stats.setdefault("codes", set())

    for j, code in enumerate(codes):
        types = st_day_types(intervals.get(str(code)), exec_days)
        blocked = np.asarray([is_risk_warning(x) for x in types], dtype=bool)
        mask[blocked, j] = False
    return mask


def filter_buy_rows(ctx, rows, mask: np.ndarray | None, t: int,
                    codes: list[str] | None = None,
                    held: set[str] | None = None) -> np.ndarray:
    """按掩码过滤第 t 日的**新买入候选**行号；已持有票不受前置过滤影响。

    返回 `np.ndarray[int]`，保留原行号顺序与 ndarray 接口（`.size` 等），
    供排名/截断前使用。
    """
    raw_rows = [] if rows is None else list(rows)
    rows = raw_rows
    if mask is None:
        return rows
    held = held or set()
    keep: list[int] = []
    for raw in rows:
        i = int(raw)
        if not (0 <= i < mask.shape[1]):
            continue
        code = str(codes[i]) if codes is not None and i < len(codes) else ""
        # mask 形状 = (信号日 T, 代码列 C)：t 是日下标，i 是代码列下标。
        if mask[t, i] or code in held:
            keep.append(i)
    n_drop = len(raw_rows) - len(keep)
    if n_drop:
        stats = getattr(ctx, "st_prefilter", None)
        if stats is not None:
            stats["candidates_filtered"] = int(stats.get("candidates_filtered") or 0) + n_drop
            if codes is not None:
                seen = stats.setdefault("codes", set())
                for raw in raw_rows:
                    i = int(raw)
                    if (0 <= i < mask.shape[1] and not mask[t, i]
                            and i < len(codes) and str(codes[i]) not in held):
                        seen.add(str(codes[i]))
    return np.asarray(keep, dtype=int)


def filter_buy_codes(ctx, codes_iter, mask: np.ndarray | None, t: int,
                     code_index: dict[str, int], held: set[str] | None = None) -> list[str]:
    """按代码过滤新买入候选（pandas 横截面策略用），返回保留的代码列表。"""
    rows = [code_index[c] for c in (codes_iter or []) if c in code_index]
    keep = filter_buy_rows(ctx, rows, mask, t,
                           codes=list(code_index.keys()), held=held)
    inverse = {v: k for k, v in code_index.items()}
    return [inverse[i] for i in keep]
