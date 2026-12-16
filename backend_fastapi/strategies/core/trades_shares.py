# -*- coding: utf-8 -*-
"""显式股数口径的逐笔明细构建（替代旧 `_build_trades` 的权重口径版本）。

与旧版的差异
------------
- **数据来源**：旧版从 `W`/`dw_all`/`amt_all`（目标权重与目标金额）反推；
  新版**直接用净值递推时产生的成交事件**（`buy_events` / `sell_events`）
  → 逐笔与净值**同源**，不可能漂移。
- **金额是真实的**：`buy_notional = 股数 × 成交价`（旧版是目标金额，
  与 `shares × price` 对不上 —— 实测中位差 629 元/笔，就是「不足一手的余款」）。
- **股数是真实的**：整手约束在成交时就生效；不足一手的钱**留在现金里**。

字段结构与旧版**保持一致**（前端 / 报告 / 前端表格都依赖它）：
`per_stock` 必须带 `total_return`（`stats.truncate_per_stock` 按它排序）、
`buy_date` / `sell_date` / `ret` / `grayp`（首笔交易摘要）。
"""
from __future__ import annotations

import warnings
from collections import defaultdict

import pandas as pd

from strategies.core.stats import _SELL_BY_ABSENCE, _feasibility   # 复用唯一实现

#: 事件在同一天内的顺序 —— **必须与引擎的日内时序一致**：
#: 除权（开盘前）→ 卖出（开盘）→ 买入（开盘）。
#: ⚠️ 顺序错了会让「送股加的股数」落到买入之后 → 明细股数与账本对不上。
_ORDER = {"ex": 0, "sell": 1, "buy": 2}


def _build_trades_shares(codes, common, raw_by_code, buy_events, sell_events,
                         ex_events, ledger_positions, reasons_index,
                         st_intervals=None):
    """逐笔「一买一卖」明细 + 逐票汇总（股数口径）。

    参数：
      buy_events / sell_events  {列下标: [(t, code, shares, price, cost, amount), ...]}
                                —— 净值递推时产生的**真实成交**（逐日，t = 执行日下标）
      ex_events                 {列下标: [(t, code, added_shares, dividend), ...]}
                                —— 除权（送转股 + 现金分红）→ 明细的股数与账本保持一致
      ledger_positions          最终持仓 {code: Position}，用于核对重建的股数
                                （破产截断的强制清仓不产生成交事件 → 那类运行跳过核对）
      reasons_index             {(code, date): (reason, meta)} 归因索引（信号日键）

    一条 trade = 一段持仓（从建仓到清仓）。同一段里可能有多次买入/卖出
    （加仓/减仓）→ 金额与股数累加，`buy_price`/`sell_price` 取**首笔买入价**/
    **末笔卖出价**（与旧版一致）。
    """
    trades: list[dict] = []
    per_stock: list[dict] = []
    closed_all = 0
    mismatched: set[str] = set()

    # 按 code 归集成交事件（保持时间顺序）
    by_code: dict[str, list[tuple]] = defaultdict(list)
    for _j, evs in (buy_events or {}).items():
        for t, code, sh, px, cost, amt in evs:
            by_code[code].append((t, "buy", sh, px, cost, amt))
    for _j, evs in (sell_events or {}).items():
        for t, code, sh, px, cost, amt in evs:
            by_code[code].append((t, "sell", sh, px, cost, amt))
    # 除权事件单独归集（不是成交，但要计入持仓段的股数与金额）
    for _j, evs in (ex_events or {}).items():
        for t, code, added, dividend in evs:
            # (t, side, shares, px, cost, amount)：
            #   除权的「金额」= 现金分红（到账的真实现金）→ 计入持仓段的收回金额；
            #   送股部分没有现金，只加股数（金额位放 0，避免与分红混淆）。
            by_code[code].append((t, "ex", added, 0.0, 0.0, float(dividend or 0.0)))
    for code in by_code:
        by_code[code].sort(key=lambda e: (e[0], _ORDER[e[1]]))

    for code, evs in by_code.items():
        raw = raw_by_code.get(code)
        cur: dict | None = None
        stock_pnl = 0.0
        stock_buy_amt = 0.0
        n_periods = 0
        n_closed = 0
        final_shares = 0

        def _close(t_close: int | None):
            """结束当前持仓段，落一条 trade。"""
            nonlocal cur, stock_pnl, stock_buy_amt, n_periods, n_closed
            if cur is None:
                return
            is_open = t_close is None
            # 未平仓段：按最后一天收盘价估值（真实市值 = 股数 × 收盘价）
            if is_open:
                last = len(common) - 1
                px = _raw_close_at(raw, common[last])
                value = cur["shares"] * px if px else 0.0
            else:
                value = 0.0
            pnl = float(value + cur["sell_amt"] - cur["buy_amt"] - cur["cost"])
            hold = (len(common) - 1 - cur["open_i"]) if is_open else (t_close - cur["open_i"])
            rec = {
                "code": code,
                "buy_date": common[cur["open_i"]],
                "buy_notional": round(cur["buy_amt"], 2),
                "buy_reason": cur["buy_reason"],
                "buy_meta": cur["buy_meta"],
                "sell_date": None if is_open else common[t_close],
                "sell_notional": round(cur["sell_amt"], 2) if not is_open else None,
                "sell_reason": cur["sell_reason"] if not is_open else None,
                "sell_meta": cur["sell_meta"] if not is_open else None,
                "pnl": round(pnl, 2),
                "ret": (round(pnl / cur["buy_amt"], 4) if cur["buy_amt"] > 0 else None),
                "cost": round(float(cur["cost"]), 2),
                "holding_days": int(hold),
                "open": bool(is_open),
                "shares": cur["shares"],
                "buy_price": cur["buy_price"],
                "sell_price": None if is_open else cur["sell_price"],
                "feasible": cur["feasible_all"],
                "blocked_by": cur["blocked_by"],
            }
            feas = _feasibility(code, raw, common, cur["buy_days"], cur["sell_days"],
                                st_intervals=(st_intervals or {}).get(code))
            rec["feasible"] = feas["feasible"]
            rec["blocked_by"] = feas["blocked_by"]
            rec["blocked_counts"] = feas["blocked_counts"]
            trades.append(rec)
            n_periods += 1
            if not is_open:
                n_closed += 1
            stock_pnl += pnl
            stock_buy_amt += cur["buy_amt"]
            cur = None

        for t, side, sh, px, cost, amt in evs:
            if side == "ex":
                # 除权：送股 → 股数增加；派现 → 现金到账（计入持仓段金额 → 体现在 pnl）
                if cur is not None:
                    cur["shares"] += sh
                    cur["sell_amt"] += amt
                final_shares += sh
                continue
            if side == "buy":
                if cur is None:
                    cur = {"open_i": t, "buy_amt": 0.0, "sell_amt": 0.0, "cost": 0.0,
                           "shares": 0, "buy_price": px, "sell_price": None,
                           "feasible_all": True, "blocked_by": None,
                           "buy_reason": "", "buy_meta": {}, "sell_reason": "", "sell_meta": {},
                           "buy_days": [], "sell_days": []}
                cur["buy_amt"] += amt
                cur["cost"] += cost
                cur["shares"] += sh
                cur["buy_days"].append(t)
                if cur["buy_price"] is None:
                    cur["buy_price"] = px
                if not cur["buy_reason"]:
                    # 理由索引的键是**信号日**（common[t-1]）→ 与引擎口径一致
                    r, m = reasons_index.get((code, common[t - 1]), ("", {}))
                    cur["buy_reason"], cur["buy_meta"] = r, m
            else:
                if cur is None:
                    continue                     # 无持仓段可卖（理论上不会发生）
                cur["sell_amt"] += amt
                cur["cost"] += cost
                cur["shares"] -= sh
                cur["sell_days"].append(t)
                cur["sell_price"] = px
                r, m = reasons_index.get((code, common[t - 1]), ("", {}))
                # ⚠️ 卖出查不到信号（调仓日未输出该票）→ 用引擎合成的兜底文案，
                #    说明是「不在目标组合里」而非「策略明确卖出」。
                cur["sell_reason"], cur["sell_meta"] = r or _SELL_BY_ABSENCE, m
                if cur["shares"] <= 0:
                    _close(t)
            final_shares += sh if side == "buy" else -sh
        if cur is not None:
            _close(None)

        # ---- 与账本对账：重建的股数必须等于引擎的最终持仓 ----
        # ⚠️ 不一致 = 明细与净值脱节（各说各话）→ 必须**喊出来**，
        #    不能悄悄用其中一个覆盖另一个。
        pos = (ledger_positions or {}).get(code)
        if pos is not None and int(pos.shares) != int(final_shares) and code not in mismatched:
            mismatched.add(code)
            warnings.warn(
                f"{code} 逐笔重建的持仓股数（{int(final_shares)}）与账本（{int(pos.shares)}）"
                f"不一致 → 逐笔明细与净值已脱节。",
                RuntimeWarning, stacklevel=2)

        if n_periods:
            # 首笔交易摘要：供前端「按股票平铺」表格直接用，避免再异步拉逐笔明细。
            # 取该 code 买入日最早的一笔；未平仓的笔 sell_date 为空、ret 可能为 None。
            code_trades = [t for t in trades if t.get("code") == code]
            first = min(code_trades, key=lambda t: t.get("buy_date") or "") if code_trades else None
            first_ret = None
            if first is not None and first.get("ret") is not None:
                try:
                    first_ret = round(float(first["ret"]), 4)
                except (TypeError, ValueError):
                    first_ret = None
            per_stock.append({
                "code": code,
                "pnl": round(float(stock_pnl), 2),
                # ⚠️ `total_return` 是**必填字段**：`stats.truncate_per_stock` 按它排序，
                #    `stats.compute` 的单票破产标记也读它 → 缺了就静默失效。
                "total_return": (round(float(stock_pnl) / float(stock_buy_amt), 4)
                                 if stock_buy_amt > 0 else 0.0),
                "trades": n_periods,
                "closed": n_closed,
                "buy_date": first.get("buy_date") if first else "",
                "sell_date": first.get("sell_date") if first else "",
                "ret": first_ret,
                # 首笔买入时的策略因子（如 GRAYP），供前端结果表直接展示
                "grayp": ((first.get("buy_meta") or {}).get("grayp")
                          if first else None),
            })
        closed_all += n_closed

    # ⚠️ 排序口径与旧版一致：per_stock 按 total_return **降序**
    #    （`stats.truncate_per_stock` 的头尾截断依赖这个前置条件）。
    per_stock.sort(key=lambda x: x["total_return"], reverse=True)
    trades.sort(key=lambda x: (x["code"], x["buy_date"]))
    return trades, per_stock, closed_all


def _raw_close_at(raw: pd.DataFrame | None, day: str):
    """raw 行情某日的未复权收盘价（取不到 → None）。"""
    if raw is None or "close" not in getattr(raw, "columns", []):
        return None
    try:
        idx = raw.index.get_indexer([day], method="pad")[0]
    except (AttributeError, KeyError, TypeError):
        return None
    if idx < 0 or idx >= len(raw.index):
        return None
    try:
        v = float(raw["close"].iloc[idx])
    except (IndexError, TypeError, ValueError):
        return None
    return v if (v == v and v > 0) else None
